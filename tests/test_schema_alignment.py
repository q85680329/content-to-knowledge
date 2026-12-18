"""SCHEMA 与生产库列对齐的回归测试（2026-12-14）。

背景：items 的 play_urls/keep_status 等 6 列、summaries 的 faith_status 等 3 列，
历史上由临时脚本直接 ALTER 进生产库，既不在 store.SCHEMA 的 create table 里，
也不在迁移队列中。全新按图纸建库时这些列缺失，但 user_version 都是 16 ——
一跑关键帧/复核/建卷就报 "no such column"。本测试锁住三种库形态必须一致。
"""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.store import PERF_INDEXES, SCHEMA_VERSION, connect  # noqa: E402

NEEDED = {
    "items": ("play_urls", "play_urls_at", "keyframe_status",
              "keep_status", "keep_score", "keep_reason"),
    "summaries": ("faith_status", "faith_note", "faith_note_history"),
}


def _cols(path: Path, table: str = "items") -> set[str]:
    c = sqlite3.connect(path)
    cols = {r[1] for r in c.execute(f"pragma table_info({table})")}
    c.close()
    return cols


def _version(path: Path) -> int:
    c = sqlite3.connect(path)
    v = c.execute("pragma user_version").fetchone()[0]
    c.close()
    return v


def test_fresh_db_has_all_aligned_columns(tmp_path: Path):
    """全新库按图纸建出来，9 列必须齐全，版本号仍是代码期望值。"""
    db = tmp_path / "fresh.sqlite3"
    with connect(db):
        pass
    for table, cols in NEEDED.items():
        assert set(cols) <= _cols(db, table), f"{table} 缺列"
    assert _version(db) == SCHEMA_VERSION


def test_legacy_28col_db_is_upgraded_without_losing_rows(tmp_path: Path):
    """按旧图纸建的 28 列库（已盖 v16 章）经 connect 自动补齐，且不丢数据。"""
    db = tmp_path / "old.sqlite3"
    c = sqlite3.connect(db)
    c.execute(
        "create table items (uid text primary key, platform text, native_id text, "
        "title text, author text, observed_at text, source_url text, bucket text, "
        "transcript_status text, transcript_len integer, note_path text, source text, "
        "first_seen text, last_seen text, media_kind text, image_urls text, ocr_text text)"
    )
    c.execute("insert into items (uid, platform, native_id, title) "
              "values ('x:1', 'x', '1', '保留我')")
    c.execute("pragma user_version=16")
    c.commit()
    c.close()

    assert not (set(NEEDED["items"]) <= _cols(db))  # 前置断言：确实是缺列库
    with connect(db):
        pass

    assert set(NEEDED["items"]) <= _cols(db)
    assert _version(db) == SCHEMA_VERSION
    c = sqlite3.connect(db)
    try:
        assert c.execute("select title from items where uid='x:1'").fetchone()[0] == "保留我"
    finally:
        c.close()


def test_fresh_db_accepts_upsert_without_manual_alter(tmp_path: Path):
    """新库直接写条目不需要任何手工 ALTER —— 这才是全新部署能跑通的标志。"""
    db = tmp_path / "write.sqlite3"
    with connect(db) as conn:
        from core.store import upsert_item
        upsert_item(conn, {
            "uid": "web:1", "platform": "web", "native_id": "1",
            "title": "新库可写", "source": "generic-web", "bucket": "AI与编程",
            "media_kind": "article", "transcript_status": "ok", "transcript_len": 200,
        })
    c = sqlite3.connect(db)
    try:
        assert c.execute("select title from items where uid='web:1'").fetchone()[0] == "新库可写"
    finally:
        c.close()

# ---------------------------------------------------------------------------
# E5（2026-12-16）：热路径覆盖索引。
# selfcheck 曾慢到 25~35 分钟、守护自检 180s 超时形同虚设——根因是三个
# count 查询走非覆盖索引、回表读 WPS 巨型 blob。锁住索引在三种库形态都在。
def _indexes(path: Path) -> set[str]:
    c = sqlite3.connect(path)
    names = {r[0] for r in c.execute(
        "select name from sqlite_master where type='index'")}
    c.close()
    return names


def test_fresh_db_gets_perf_indexes(tmp_path: Path):
    """全新库 connect() 后四条覆盖索引自动就位（幂等自愈路径）。"""
    db = tmp_path / "perf.sqlite3"
    with connect(db):
        pass
    names = _indexes(db)
    for name, *_ in PERF_INDEXES:
        assert name in names, f"新库缺覆盖索引 {name}"


def test_perf_indexes_are_idempotent(tmp_path: Path):
    """重复 connect() 不报错、不重复建（create index if not exists）。"""
    db = tmp_path / "idem.sqlite3"
    for _ in range(3):
        with connect(db):
            pass
    names = _indexes(db)
    assert all(name in names for name, *_ in PERF_INDEXES)


def test_perf_indexes_cover_hot_count_queries(tmp_path: Path):
    """覆盖索引确实改变查询计划：halluc/polish count 不再回表读正文 blob。

    用一张带大 text 列的表复现 WPS 病根——若索引不覆盖，SQLite 会
    SCAN 表并把巨型 text 读出来；覆盖索引下 EXPLAIN 应显示 USING COVERING INDEX。
    """
    db = tmp_path / "plan.sqlite3"
    with connect(db) as conn:
        conn.execute("insert into transcripts (uid, text, chars, status, "
                     "halluc_status, polish_status) values "
                     "('x:1', ?, 100, 'ok', '', 'not_requested')",
                     ("短语" * 5000,))
    c = sqlite3.connect(db)
    plan = [r[-1] for r in c.execute(
        "explain query plan select count(*) from transcripts "
        "where status='ok' and chars>0 "
        "and (halluc_status='' or halluc_status is null)")]
    c.close()
    assert any("idx_th_count_cover" in p and "COVERING" in p for p in plan), plan


def test_perf_indexes_skip_missing_columns(tmp_path: Path):
    """老库缺列时 ensure_perf_indexes 跳过而不抛错（自愈、不阻塞主流程）。"""
    db = tmp_path / "old.sqlite3"
    c = sqlite3.connect(db)
    c.execute("create table transcripts (uid text primary key, status text)")
    c.execute("create table summaries (uid text primary key, status text)")
    c.commit()
    c.close()
    # 缺 halluc_status/chars/needs_rewrite 等列 → 全部跳过，不抛异常
    with connect(db):
        pass
    names = _indexes(db)
    assert "idx_th_count_cover" not in names  # 缺列时不硬建
