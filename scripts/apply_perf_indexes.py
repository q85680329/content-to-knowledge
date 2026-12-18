#!/usr/bin/env python
"""E5：给生产库补建热路径覆盖索引（幂等、带锁重试、逐条核验）。

背景（2026-12-16）：items 5231 条后 selfcheck 慢到 25~35 分钟、守护每轮
自检 180s 超时被跳过。根因是三个 pending-count 查询走非覆盖索引，回表读
WPS 巨型文本 blob。加覆盖索引后实测 25.5s→0.11s / 16.7s→0.00s / 8.2s→0.11s。

本脚本只做一件事：把 core.store.PERF_INDEXES 的全部 CREATE INDEX 落到库里
（2026-12-18 起 6 条：4 条 pending-count 热路径 + 2 条控制台聚合扫描）。
- 已存在 → 秒级跳过（create index if not exists）；
- 撞上守护写锁 → 退避重试（最多 20 次 × 5s），不暴力抢锁；
- 每条建完核验 sqlite_master 确有该索引，缺失即报错退出（不静默）；
- 不改数据、不改 SCHEMA_VERSION。

用法：python scripts/apply_perf_indexes.py [--db PATH] [--dry-run]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.store import PERF_INDEXES  # noqa: E402

DEFAULT_DB = ROOT / "config" / "state" / "catalog.sqlite3"
MAX_RETRY = 20
RETRY_SEC = 5


def _index_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "select name from sqlite_master where type='index'")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    print(f"目标库：{args.db}")
    if not args.db.exists():
        print("数据库不存在", file=sys.stderr)
        return 1
    if args.dry_run:
        for name, tbl, ddl, need in PERF_INDEXES:
            print(f"  [dry-run] {name} on {tbl} (需要列 {sorted(need)})")
        return 0

    conn = sqlite3.connect(str(args.db), timeout=60)
    conn.execute("pragma busy_timeout=60000")
    try:
        cols = {t: {r[1] for r in conn.execute(f"pragma table_info({t})")}
                for t in ("transcripts", "summaries")}
        for name, tbl, ddl, need in PERF_INDEXES:
            if name in _index_names(conn):
                print(f"  ✓ {name} 已存在，跳过")
                continue
            if not need <= cols.get(tbl, set()):
                print(f"  ! {name} 缺列 {sorted(need - cols.get(tbl, set()))}，跳过",
                      file=sys.stderr)
                continue
            print(f"  + 建索引 {name} …", flush=True)
            started = time.time()
            for attempt in range(1, MAX_RETRY + 1):
                try:
                    conn.execute(ddl)
                    conn.commit()
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or attempt == MAX_RETRY:
                        raise
                    print(f"    写锁争用，第 {attempt}/{MAX_RETRY} 次退避 {RETRY_SEC}s …",
                          file=sys.stderr, flush=True)
                    time.sleep(RETRY_SEC)
            if name not in _index_names(conn):
                print(f"  ✗ {name} 建完核验失败（sqlite_master 无此索引）", file=sys.stderr)
                return 2
            print(f"  ✓ {name} 就绪（{time.time() - started:.1f}s）")

        missing = [n for n, *_ in PERF_INDEXES if n not in _index_names(conn)]
        if missing:
            print(f"仍有缺失索引：{missing}", file=sys.stderr)
            return 2
    finally:
        conn.close()
    print("全部覆盖索引就绪。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
