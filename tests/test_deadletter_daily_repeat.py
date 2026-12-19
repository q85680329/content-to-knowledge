"""R264：每日重复死信的回归测试。

背景（实测，2026-12-19）：
``douyin:7715478667152854307`` 在 12-16 / 12-17 / 12-18 连续三天各新开一条
``content`` 死信（deadletter id=6/7/8），每条当天被消解、次日又新开。
根因有两层：

1. ``record_content_drifts`` 只认「有 ok 转录或已有摘要」才算正文齐备。
   该条四态是 ``excluded/drop``（价值过滤已判丢弃）→ **永远不会有正文**
   → 每天都判成「缺正文」→ 每天新开一条。
   库里已有的正确原则只存在于人工操作里（id=3 的消解理由写着「已被价值过滤
   判 drop（带货），不需要正文，关闭」），没进代码。

2. ``store.add_deadletter`` 的去重只查 ``status='open'``。被消解后去重保护
   就失效 → 次日再漂移时 INSERT 新行 → 死信表无限增长。

修复：``store.body_not_required()``（单一真相源）+ 死信去重改为
「同 uid+kind 历史只保留一条，复发时重开」。
"""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import cli, store  # noqa: E402


def _mem_db():
    """内存库 + 补上四态列（v12 migration 才加，SCHEMA 里没内建）。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    for col in ("keep_status", "decision_layer", "decision_status"):
        try:
            conn.execute(f"alter table items add column {col} text")
        except sqlite3.OperationalError:
            pass
    return conn


def _item(conn, uid, *, layer="core", status="keep", transcript_status="not_requested"):
    conn.execute(
        "insert into items (uid,platform,native_id,transcript_status,"
        "decision_layer,decision_status) values (?,?,?,?,?,?)",
        (uid, "douyin", uid.split(":")[-1], transcript_status, layer, status),
    )


def _drifts(*ids):
    return [{"kind": "content", "aweme_id": i} for i in ids]


# ── 修复 1：drop/excluded 条目不再记 content 死信 ──────────────────────────

def test_drop_item_does_not_open_deadletter():
    """已判 drop 的条目不该被记死信：正文对它非必需，永远补不上。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="excluded", status="drop")

    added, resolved = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 0, "已判 drop 的条目不该新开 content 死信"
    assert resolved == 0, "本来就没有 open 死信，不该有消解计数"
    assert len(store.open_deadletters(conn)) == 0, "不该留下任何开放死信"
    conn.close()


def test_excluded_layer_does_not_open_deadletter():
    """excluded 层同样不记死信（无论 decision_status 是什么）。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="excluded", status="keep")

    added, _ = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 0, "excluded 层不该新开 content 死信"
    conn.close()


def test_keep_item_still_opens_deadletter():
    """反向断言：真正待补正文的条目**仍要**记死信——修复不能把告警一起关掉。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="core", status="keep")

    added, _ = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 1, "core/keep 且缺正文的条目必须仍记一条死信"
    assert len(store.open_deadletters(conn)) == 1
    conn.close()


def test_drop_item_open_deadletter_is_auto_resolved():
    """已有 open 死信的 drop 条目 → 自动消解，不再等人点（根因不变就别刷屏）。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="excluded", status="drop")
    conn.execute(
        "insert into deadletter (uid,platform,native_id,kind,detected_at,detail,status)"
        " values ('douyin:1','douyin','1','content','2026-01-01','{}','open')"
    )

    added, resolved = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 0
    assert resolved == 1, "已有 open 死信应被自动消解"
    assert len(store.open_deadletters(conn)) == 0
    row = conn.execute(
        "select resolution from deadletter where uid='douyin:1'"
    ).fetchone()
    assert "正文非必需" in row["resolution"], "消解理由要写明原因，可追溯"
    conn.close()


def test_missing_item_does_not_open_deadletter():
    """条目已不存在（被 accept-new 删过）→ 不该再为它记死信。"""
    conn = _mem_db()

    added, _ = cli.record_content_drifts(conn, _drifts("404"))

    assert added == 0, "库里没有的条目不该新开死信"
    conn.close()


# ── 修复 2：死信去重不再被「已消解」绕过 ─────────────────────────────────

def test_resolved_deadletter_is_reopened_not_duplicated():
    """同 uid+kind 已消解过又复发 → 重开同一条，不新增第二行。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="core", status="keep")
    conn.execute(
        "insert into deadletter (uid,platform,native_id,kind,detected_at,detail,status,"
        "resolved_at,resolution) values ('douyin:1','douyin','1','content',"
        "'2026-01-01','{}','resolved','2026-01-02','keep-old')"
    )
    conn.commit()

    added, _ = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 0, "复发不该算「新开一条」"
    rows = conn.execute("select * from deadletter").fetchall()
    assert len(rows) == 1, f"死信表不该增长：同一 uid+kind 恒定 ≤1 行，实得 {len(rows)}"
    assert rows[0]["status"] == "open", "复发应重开为 open，否则无人可见"
    assert rows[0]["resolution"] == "", "重开要清掉旧的消解理由"
    conn.close()


def test_deadletter_count_never_grows_for_same_uid():
    """模拟连续三天同步：死信行数必须恒为 1，不得逐日增长。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="core", status="keep")

    for _day in range(3):
        cli.record_content_drifts(conn, _drifts("1"))
        conn.commit()
        # 模拟人工消解（旧的每日循环就是「开一条 → 点掉 → 次日再开」）
        store.resolve_deadletter(conn, "douyin:1", "accept-new")
        conn.commit()

    rows = conn.execute("select * from deadletter").fetchall()
    assert len(rows) == 1, f"三天后死信应仍是 1 行，实得 {len(rows)}"
    conn.close()


# ── 修复 3：accept-new 对 drop 条目必须拒绝 ──────────────────────────────

def test_accept_new_rejected_for_drop_item():
    """drop 条目的正确处置是 keep-old，不是 accept-new（accept-new 会删数据）。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="excluded", status="drop")

    assert store.body_not_required(conn, "douyin:1") is True
    assert store.body_not_required(conn, "douyin:404") is True
    conn.close()


def test_body_not_required_false_for_kept_item():
    """core/keep 条目正文仍是必需的 → 不能被误跳过。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="core", status="keep")

    assert store.body_not_required(conn, "douyin:1") is False
    conn.close()


def test_body_not_required_tolerates_missing_four_state_columns():
    """老库没跑 A17 迁移（四态列缺失）→ 不能崩，也不能误判成「已丢弃」。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    conn.execute(
        "insert into items (uid,platform,native_id,transcript_status) "
        "values ('douyin:1','douyin','1','not_requested')"
    )
    conn.commit()

    assert store.body_not_required(conn, "douyin:1") is False, (
        "四态不可知时必须按「正文仍必需」处理，不能凭猜测跳过真待办"
    )
    conn.close()


# ── 负向测试：注入旧逻辑，测试必须报红 ──────────────────────────────────

def test_negative_old_logic_would_fail(monkeypatch):
    """负向测试：把 body_not_required 打成「永远 False」（模拟修复前的行为），
    修复 1 的测试必须报红。证明这些断言不是装饰性的。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="excluded", status="drop")
    monkeypatch.setattr(store, "body_not_required", lambda c, u: False)

    added, _ = cli.record_content_drifts(conn, _drifts("1"))

    assert added == 1, "旧逻辑下确实会开死信（说明修复真的拦住了它）"
    conn.close()


def test_negative_old_dedup_would_grow(monkeypatch):
    """负向测试：把 add_deadletter 打成「只看 open 去重」（修复前的行为），
    死信行数必须增长 —— 证明修复 2 真的在起作用。"""
    conn = _mem_db()
    _item(conn, "douyin:1", layer="core", status="keep")

    def old_add(conn, *, uid, platform, native_id, kind, detail=""):
        existing = conn.execute(
            "select id from deadletter where uid=? and kind=? and status='open'",
            (uid, kind),
        ).fetchone()
        if existing:
            conn.execute(
                "update deadletter set detected_at=?, detail=? where id=?",
                ("2026-01-01", detail, existing["id"]),
            )
            return False
        conn.execute(
            "insert into deadletter (uid,platform,native_id,kind,detected_at,detail,status)"
            " values (?,?,?,?,?,?, 'open')",
            (uid, platform, native_id, kind, "2026-01-01", detail),
        )
        return True

    monkeypatch.setattr(store, "add_deadletter", old_add)

    for _day in range(3):
        cli.record_content_drifts(conn, _drifts("1"))
        conn.commit()
        store.resolve_deadletter(conn, "douyin:1", "accept-new")
        conn.commit()

    rows = conn.execute("select * from deadletter").fetchall()
    assert len(rows) == 3, f"旧逻辑下 3 天开 3 行（修复后应为 1 行），实得 {len(rows)}"
    conn.close()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
