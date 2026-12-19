"""R264 补充：add_deadletter 去重逻辑的边界测试。

去重口径从「只看 status='open'」改为「同 uid+kind 历史只留一行，复发时重开」
（core/store.py）。这里钉住各边界情形，防止将来改回去或改出漏洞。
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import store  # noqa: E402


def _mem():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    return conn


def _rows(conn, uid):
    return conn.execute(
        "select * from deadletter where uid=? order by id", (uid,)
    ).fetchall()


def test_first_time_creates_one_row():
    """首次记录 → 新开一行，返回 True。"""
    conn = _mem()
    r = store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                             native_id="1", kind="content", detail="{}")
    assert r is True, "首次应算「新开了一条」"
    assert len(_rows(conn, "douyin:1")) == 1
    conn.close()


def test_resolved_then_repeats_reopens_same_row():
    """已消解过又复发 → 重开同一条（不新增行），且清掉旧的消解痕迹。"""
    conn = _mem()
    conn.execute(
        "insert into deadletter (uid,platform,native_id,kind,detected_at,detail,"
        "status,resolved_at,resolution) values ('douyin:1','douyin','1','content',"
        "'2026-01-01','{}','resolved','2026-01-02','keep-old')"
    )
    r = store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                             native_id="1", kind="content", detail='{"x":1}')
    assert r is False, "复发应复用已有行，不算新开"
    rows = _rows(conn, "douyin:1")
    assert len(rows) == 1, f"行数不应增长，实得 {len(rows)}"
    row = rows[0]
    assert row["status"] == "open", "复发应重开为 open，否则无人可见"
    assert row["resolved_at"] == "", "重开要清掉旧的消解时间"
    assert row["resolution"] == "", "重开要清掉旧的消解理由"
    assert row["detail"] == '{"x":1}', "重开应更新 detail"
    conn.close()


def test_repeat_three_times_keeps_single_row():
    """连续记录三次 → 行数恒为 1（这是「每日重复死信」的核心不变量）。"""
    conn = _mem()
    for i in range(3):
        store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                             native_id="1", kind="content", detail='{"n":%d}' % i)
        store.resolve_deadletter(conn, "douyin:1", "accept-new")
    assert len(_rows(conn, "douyin:1")) == 1, "开一条→消解→再开，三轮后仍应只有 1 行"
    conn.close()


def test_same_uid_different_kind_kept_separately():
    """同 uid 不同 kind → 各留一行（content 与 metadata 是两件事）。"""
    conn = _mem()
    store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                         native_id="1", kind="content", detail="{}")
    store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                         native_id="1", kind="metadata", detail="{}")
    rows = _rows(conn, "douyin:1")
    assert len(rows) == 2, "不同 kind 不该被合并"
    assert {r["kind"] for r in rows} == {"content", "metadata"}
    conn.close()


def test_different_uid_same_kind_kept_separately():
    """不同 uid 同 kind → 各一行。"""
    conn = _mem()
    store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                         native_id="1", kind="content", detail="{}")
    store.add_deadletter(conn, uid="douyin:2", platform="douyin",
                         native_id="2", kind="content", detail="{}")
    assert len(_rows(conn, "douyin:1")) == 1
    assert len(_rows(conn, "douyin:2")) == 1
    conn.close()


def test_empty_detail_works():
    """空 detail 也应正常工作（不抛异常）。"""
    conn = _mem()
    r = store.add_deadletter(conn, uid="douyin:1", platform="douyin",
                             native_id="1", kind="content")
    assert r is True
    assert len(_rows(conn, "douyin:1")) == 1
    conn.close()


def test_body_not_required_true_for_drop_and_excluded():
    """已判 drop / excluded 的条目 → 正文非必需。"""
    conn = _mem()
    for col in ("decision_layer", "decision_status"):
        try:
            conn.execute(f"alter table items add column {col} text")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "insert into items (uid,platform,native_id,transcript_status,"
        "decision_layer,decision_status) values "
        "('douyin:drop','douyin','drop','not_requested','excluded','drop'),"
        "('douyin:exc','douyin','exc','not_requested','excluded','keep'),"
        "('douyin:keep','douyin','keep','not_requested','core','keep')"
    )
    assert store.body_not_required(conn, "douyin:drop") is True
    assert store.body_not_required(conn, "douyin:exc") is True
    assert store.body_not_required(conn, "douyin:keep") is False
    # 条目不存在 → 同样不需要正文（已被 accept-new 删掉）
    assert store.body_not_required(conn, "douyin:missing") is True
    conn.close()


def test_drift_resolve_apply_rejects_unknown_action():
    """函数级白名单：非法 action 必须被拒（纵深防御，防新增调用点踩坑）。

    此前只有调用方校验（argparse choices / 控制台的 resolution 守卫），
    函数本身不校验 → 传 'bogus' 会落进 accept-new 分支，而 accept-new
    是不可逆操作（删 items 行 + 删账本行 + 删笔记文件）。
    """
    from core import cli

    payload, rc = cli.drift_resolve_apply("douyin:1", "bogus")
    assert rc == 2, f"非法 action 应返回 rc=2，实得 {rc}"
    assert "action" in str(payload.get("error", "")), "错误信息应说明 action 非法"
    # 空串与 None 也要拒
    for bad in ("", None, "ACCEPT-NEW", "keep-old ", "accept_new"):
        p2, rc2 = cli.drift_resolve_apply("douyin:1", bad)
        assert rc2 == 2, f"action={bad!r} 应被拒，实得 rc={rc2}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
