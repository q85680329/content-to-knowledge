"""E5：LLM 成本记账专用小库 + 旧历史合并读取回归。"""

from __future__ import annotations

import sqlite3


_DDL = (
    "create table llm_calls (task text, model text, ok int, prompt_tokens int, "
    "eval_tokens int, duration_ms int, at text)"
)


def test_ensure_ledger_is_idempotent(tmp_path):
    from core.llm_ledger import ensure_ledger

    db = tmp_path / "cost.sqlite3"
    ensure_ledger(db)
    ensure_ledger(db)
    conn = sqlite3.connect(db)
    try:
        names = {r[0] for r in conn.execute(
            "select name from sqlite_master where type in ('table','index')")}
    finally:
        conn.close()
    assert "llm_calls" in names
    assert {"idx_llm_calls_at", "idx_llm_calls_task_at"} <= names


def test_reader_unions_new_and_legacy_history(tmp_path):
    from core.llm_ledger import ensure_ledger, ledger_reader

    new = tmp_path / "cost.sqlite3"
    old = tmp_path / "catalog.sqlite3"
    ensure_ledger(new)
    c = sqlite3.connect(old)
    c.execute(_DDL)
    c.execute("insert into llm_calls values ('old','m',1,1,2,3,'2026-12-01T00:00:00')")
    c.commit()
    c.close()
    c = sqlite3.connect(new)
    c.execute("insert into llm_calls values ('new','m',1,4,5,6,'2026-12-16T00:00:00')")
    c.commit()
    c.close()

    with ledger_reader(new, old) as conn:
        tasks = {r[0] for r in conn.execute("select task from llm_calls")}
        total = conn.execute("select count(*) from llm_calls").fetchone()[0]
    assert tasks == {"old", "new"}
    assert total == 2


def test_log_call_writes_ledger_not_legacy(tmp_path):
    """新调用不能落回 4.1GB 主库，否则锁冲突记录继续丢。"""
    from core import schema_llm
    from core.llm_ledger import ensure_ledger, ledger_reader

    new = tmp_path / "cost.sqlite3"
    old = tmp_path / "catalog.sqlite3"
    ensure_ledger(new)
    c = sqlite3.connect(old)
    c.execute(_DDL)
    c.commit()
    c.close()

    origin_db, origin_ready = schema_llm._CALL_DB, schema_llm._READY_DBS
    schema_llm._CALL_DB = new
    schema_llm._READY_DBS = set()
    try:
        schema_llm._log_call("m", "unit", 10, 20, 30, ok=True)
    finally:
        schema_llm._CALL_DB = origin_db
        schema_llm._READY_DBS = origin_ready

    with ledger_reader(new, old) as conn:
        rows = conn.execute("select task from llm_calls").fetchall()
    assert [r[0] for r in rows] == ["unit"]
