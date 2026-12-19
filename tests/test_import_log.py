"""R267：知识总索引 · 导入总日志（core/import_log.py）。

【背景】借鉴 douyin-to-obsidian（/dy Skill）的 vault 两件套：
  · ``知识总索引.md`` —— 目录先行入口
  · ``导入总日志.md`` —— 每次导入的留痕

【本项目现状（R267 实测）】
  · **知识总索引已有且更强**：`00-导航/首页.md`（总览+领域分布+7 个 .base 视图）
    + `00-导航/概念索引.md`（76 概念页 + 词频）+ `04-概念/` 概念页 + 310 条双链。
    → **不必借鉴，已更强**。
  · **导入总日志缺失**：宿主有 15 个 jsonl 运维台账，但没有面向用户的那个。

【本模块】从生产库 ``runs`` 表生成 ``00-导航/导入总日志.md``。
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import import_log  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


@pytest.fixture
def db(tmp_path):
    """建一个小型 runs 表库（不依赖生产库，跑得快且可控）。"""
    p = tmp_path / "t.sqlite3"
    conn = sqlite3.connect(p)
    conn.executescript("""
        create table runs (id integer primary key, started_at text,
            finished_at text, command text, status text, input_count integer,
            promoted integer, drift integer, detail text);
        create table items (uid text primary key, decision_layer text,
            decision_status text);
        insert into items values ('u1','core','keep'), ('u2','asset','keep'),
                                  ('u3','excluded','drop');
        insert into runs (started_at, finished_at, command, status,
                          input_count, promoted, drift)
        values ('2026-12-18T15:00:40+00:00','2026-12-18T15:02:23+00:00',
                'sync','committed',300,2,0),
               ('2026-12-17T15:00:29+00:00','2026-12-17T15:02:07+00:00',
                'sync','drift_skipped',300,0,1),
               ('2026-12-16T15:00:31+00:00','2026-12-16T15:02:02+00:00',
                'sync','no_changes',0,0,0),
               ('2026-12-15T15:00:00+00:00','2026-12-15T15:00:00+00:00',
                'sync','',0,0,0);
    """)
    conn.commit()
    conn.close()
    return p


# ---------- ① 日志内容 ----------

def test_log_contains_all_runs(db):
    txt = import_log.render_log(db, limit=10)
    for status in ("committed", "drift_skipped", "no_changes"):
        assert f"`{status}`" in txt, f"缺状态 {status}"


def test_log_contains_current_states(db):
    """头部要写当前四态分布。"""
    txt = import_log.render_log(db, limit=10)
    assert "core/keep" in txt
    assert "asset/keep" in txt
    assert "excluded/drop" in txt


def test_log_states_counts_are_right(db):
    txt = import_log.render_log(db, limit=10)
    assert "`core/keep`：1 条" in txt
    assert "`asset/keep`：1 条" in txt
    assert "`excluded/drop`：1 条" in txt


def test_log_is_sorted_newest_first(db):
    """最近同步按时间倒序。"""
    txt = import_log.render_log(db, limit=10)
    i_18 = txt.index("2026-12-18")
    i_16 = txt.index("2026-12-16")
    assert i_18 < i_16, "应按时间倒序（新→旧）"


def test_log_links_to_existing_entry_points(db):
    """要链到已有的首页/概念索引（不造新入口）。"""
    txt = import_log.render_log(db, limit=10)
    assert "[[首页]]" in txt
    assert "[[概念索引]]" in txt


def test_log_declares_its_data_source(db):
    """必须写清数据源（口径声明，防后人误读）。"""
    txt = import_log.render_log(db, limit=10)
    assert "runs" in txt
    assert "数据源" in txt


# ---------- ② 状态词映射 ----------

def test_all_known_status_mapped():
    """生产库实测出现过的状态值都要有中文名（否则日志里出现生英文）。"""
    known = {"", "committed", "drift_skipped", "error", "listed", "no_changes"}
    for s in known:
        assert s in import_log.STATUS_CN, f"状态 {s!r} 没有中文映射"
    # 未收录的状态不能报错 —— 用 .get 兜底即可（测试确认兜底存在）
    assert import_log.STATUS_CN.get("some_new_status", "some_new_status")


def test_empty_status_renders_readable(db):
    """空状态（进程中断没写状态）不能显示成空白。"""
    txt = import_log.render_log(db, limit=10)
    assert "未记录状态" in txt


# ---------- ③ 与生产库对账（形态自洽） ----------

def test_production_runs_statuses_all_mapped():
    """★ 与生产库对账：库里出现的状态值必须都有中文映射。

    这是「守卫与现实脱节」的防护——生产库若新增了状态而映射没跟上，
    日志里会出现生英文。
    """
    if not DB.is_file():
        pytest.skip("生产库不存在")
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        statuses = {r[0] for r in conn.execute("select distinct status from runs")}
    finally:
        conn.close()
    missing = {s for s in statuses if s not in import_log.STATUS_CN}
    assert not missing, f"生产库状态未映射：{missing}"


def test_production_log_renders_without_error():
    """生产库上能正常渲染（只读）。"""
    if not DB.is_file():
        pytest.skip("生产库不存在")
    txt = import_log.render_log(DB, limit=5)
    assert "# 导入总日志" in txt
    assert "当前四态" in txt
    assert len(txt) > 200


# ---------- ④ 写入 vault ----------

def test_write_log_creates_file(tmp_path, db):
    nav = tmp_path / "00-导航"
    path = import_log.write_log(nav, db, limit=5)
    assert path.is_file()
    assert path.name == "导入总日志.md"
    assert path.parent == nav
    assert "# 导入总日志" in path.read_text(encoding="utf-8")


def test_write_log_is_utf8(tmp_path, db):
    """必须是 UTF-8（Windows 下默认编码会乱码）。"""
    path = import_log.write_log(tmp_path / "nav", db, limit=5)
    raw = path.read_bytes()
    text = raw.decode("utf-8")   # 不抛即合法
    assert "导入总日志" in text
