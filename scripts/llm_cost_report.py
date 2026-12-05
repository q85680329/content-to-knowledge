#!/usr/bin/env python
"""LLM 成本与用量报告（Q73）。

回答三个问题：
1. 今天/本周跑了多少次模型调用？
2. 每个任务（质检/摘要/忠实度/采样一致性）各花了多少 token、多少时间？
3. 失败率多少？失败的那部分是不是在反复重试（浪费）？

数据源：llm_calls 表（core/schema_llm.py 每次调用都记一条）。

用法：
    python scripts/llm_cost_report.py                # 近 7 天
    python scripts/llm_cost_report.py --days 30
    python scripts/llm_cost_report.py --since 2026-12-01
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def main() -> int:
    ap = argparse.ArgumentParser(description="LLM 成本与用量报告")
    ap.add_argument("--days", type=int, default=7, help="统计最近几天（默认 7）")
    ap.add_argument("--since", default="", help="起始日期 YYYY-MM-DD（覆盖 --days）")
    args = ap.parse_args()

    if args.since:
        since = args.since
    else:
        since = (datetime.now(timezone.utc)
                  - timedelta(days=args.days)).isoformat(timespec="seconds")

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "select count(*) from sqlite_master where type='table' and name='llm_calls'"
    ).fetchone()[0]
    if not has_table:
        print("llm_calls 表还没有（schema v8 之后才有）")
        conn.close()
        return 1

    total = conn.execute(
        "select count(*) c, coalesce(sum(prompt_tokens),0) p, "
        "coalesce(sum(eval_tokens),0) e, coalesce(sum(duration_ms),0) d, "
        "coalesce(sum(1-ok),0) f from llm_calls where at>=?", (since,)
    ).fetchone()

    print(f"LLM 用量（自 {since}）")
    print(f"  调用 {total['c']} 次　失败 {total['f']} 次"
          f"　提示 {total['p']} tok　生成 {total['e']} tok"
          f"　耗时 {total['d'] / 3600000:.1f} 小时")
    if total["c"]:
        print(f"  平均每次：{total['d'] / total['c'] / 1000:.1f} 秒"
              f"，失败率 {total['f'] / total['c'] * 100:.1f}%")

    print("\n按任务分：")
    rows = conn.execute(
        "select task, count(*) c, sum(prompt_tokens) p, sum(eval_tokens) e, "
        "sum(duration_ms) d, sum(1-ok) f "
        "from llm_calls where at>=? group by task order by d desc",
        (since,),
    ).fetchall()
    if not rows:
        print("  （无记录）")
    for r in rows:
        fail = f"，失败 {r['f']}" if r["f"] else ""
        print(f"  {r['task'] or '(未标)':<16} {r['c']:>6} 次"
              f"　{r['d'] / 3600000:>6.2f} h"
              f"　提示 {r['p']:>9} tok　生成 {r['e']:>9} tok{fail}")

    print("\n按模型分：")
    for r in conn.execute(
        "select model, count(*) c, sum(duration_ms) d from llm_calls "
        "where at>=? group by model order by d desc", (since,)
    ):
        print(f"  {r['model'] or '(未标)':<20} {r['c']:>6} 次　{r['d'] / 3600000:>6.2f} h")

    print("\n按天分：")
    for r in conn.execute(
        "select substr(at,1,10) day, count(*) c, sum(duration_ms) d "
        "from llm_calls where at>=? group by day order by day desc limit 14",
        (since,),
    ):
        print(f"  {r['day']}　{r['c']:>5} 次　{r['d'] / 3600000:>5.2f} h")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
