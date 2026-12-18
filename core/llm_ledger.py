"""E5（2026-12-16）：LLM 成本记账专用小库 + 历史合并读取。

为什么拆库
----------
原来 ``_log_call()`` 把每一条 LLM 调用写进 ``config/state/catalog.sqlite3``。
那是 4.1GB 的主库，守护 / 摘要 / 重建都在里面跑长事务。记账只是一个
辅助动作，却必须抢同一把写锁：实测 ``[llm_cost] 记账失败：database is
locked`` 反复出现，成本记录静默丢失。

单纯加大退避不可行（G26 明确要求短退避，辅助记账不能拖住主流程），
所以把**新增记账**挪到独立小库 ``config/state/llm_calls.sqlite3``。
小库只有记账这一路写者，不再和主库竞争。

历史不能丢
----------
``catalog.sqlite3`` 里已有的 ``llm_calls``（1.2 万+ 条）原地保留，
不搬、不删。读者用只读 ``ATTACH`` 挂上旧库，再建一个 temp view：

    main.llm_calls  UNION ALL  legacy.llm_calls

于是 ``scripts/llm_cost_report.py`` 和控制台 ``llm_stats()`` 的 SQL
一个字都不用改，看到的是「旧历史 + 新记录」全集。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = ROOT / "config" / "state"
LEDGER_DB = STATE_DIR / "llm_calls.sqlite3"
LEGACY_DB = STATE_DIR / "catalog.sqlite3"

_COLS = (
    "task text", "model text", "ok int", "prompt_tokens int",
    "eval_tokens int", "duration_ms int", "at text",
)
_CREATE = "create table if not exists llm_calls (" + ", ".join(_COLS) + ")"
_INDEXES = (
    "create index if not exists idx_llm_calls_at on llm_calls(at)",
    "create index if not exists idx_llm_calls_task_at on llm_calls(task, at)",
)
_UNION_VIEW = (
    "create temp view llm_calls as "
    "select task, model, ok, prompt_tokens, eval_tokens, duration_ms, at "
    "from main.llm_calls union all "
    "select task, model, ok, prompt_tokens, eval_tokens, duration_ms, at "
    "from legacy.llm_calls"
)


def ensure_ledger(db: Path | str | None = None) -> None:
    """幂等建表 + 索引。已存在时只做 no-op，不迁移、不覆盖历史。"""
    target = Path(db) if db else LEDGER_DB
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=5)
    try:
        conn.execute(_CREATE)
        for ddl in _INDEXES:
            conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def ledger_reader(
    db: Path | str | None = None, legacy: Path | str | None = None,
) -> Iterator[sqlite3.Connection]:
    """只读连接：新账本作 main，旧 catalog 作 legacy，合成一张 llm_calls。

    用 ``with ledger_reader() as conn:``；退出时真正 close（不像
    ``with sqlite3.connect()`` 只提交事务、不关连接）。
    """
    target = Path(db) if db else LEDGER_DB
    old = Path(legacy) if legacy else LEGACY_DB
    ensure_ledger(target)

    conn = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    attached = False
    try:
        if old.exists():
            try:
                conn.execute(
                    "attach database ? as legacy",
                    (f"file:{old.as_posix()}?mode=ro",),
                )
                attached = bool(conn.execute(
                    "select count(*) from legacy.sqlite_master "
                    "where type='table' and name='llm_calls'"
                ).fetchone()[0])
            except sqlite3.OperationalError:
                attached = False
        if attached:
            conn.execute(_UNION_VIEW)
        yield conn
    finally:
        conn.close()
