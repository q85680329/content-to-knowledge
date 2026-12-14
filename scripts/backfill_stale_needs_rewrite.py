#!/usr/bin/env python
"""R74（2026-12-12）：清掉「不进卷」条目的残留重写标记。

病根
----
needs_rewrite 打标时不看归卷，之后条目失效（gone_at）或被排除（excluded）
后标记残留：claim_rewrites / count_rewrites 按进卷口径永不认领它们，但质量
页「待重写」是全库口径——于是已取消收藏的条目永远挂在待办列表上，点重写
也是白做（实测 2 条，gone_at 2026-12-10）。

安全边界
--------
- 只清标记（needs_rewrite=0, rewrite_attempts=0），不动摘要本身与忠实度状态；
- 条目若重新进卷、忠实度抽检再判 suspect 时 mark_needs_rewrite 会重新打标；
- daemon 每轮已自动跑同一逻辑（pipeline_daemon R74 段），本脚本用于存量
  一次性清偿与留痕，之后日常不需要再手动跑。
- dry-run 默认；写库需 --apply --confirm。

用法
----
    python scripts/backfill_stale_needs_rewrite.py                    # 预览
    python scripts/backfill_stale_needs_rewrite.py --apply --confirm  # 执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT = ROOT / "output" / "r74-backfill-stale-needs-rewrite.md"


def main() -> int:
    ap = argparse.ArgumentParser(description="清不进卷条目的残留重写标记")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args()
    if args.apply and not args.confirm:
        print("写库需同时给 --apply --confirm（防误触发）")
        return 2

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select s.uid, i.native_id, i.gone_at, i.decision_layer, "
        "i.decision_status, s.rewrite_attempts "
        f"from summaries s join items i on i.uid=s.uid "
        f"where s.needs_rewrite=1 and i.uid not in "
        f"(select i2.uid from items i2 where {store.in_volume_where('i2')})"
    ).fetchall()
    print(f"命中 {len(rows)} 条：")
    for r in rows:
        print(f"  {r['native_id']}  layer={r['decision_layer']}/{r['decision_status']}"
              f"  gone={r['gone_at'] or '-'}  attempts={r['rewrite_attempts']}")

    if not rows:
        print("没有残留，无事可做。")
        conn.close()
        return 0
    if not args.apply:
        print("dry-run，未写库。确认后加 --apply --confirm。")
        conn.close()
        return 0

    n = store.prune_stale_needs_rewrite(conn)
    conn.commit()
    left = conn.execute("select count(*) from summaries where needs_rewrite=1").fetchone()[0]
    conn.close()
    print(f"已清 {n} 条；库内剩余 needs_rewrite=1 共 {left} 条（应全部进卷）。")

    REPORT.write_text(
        "# R74 回填：清不进卷条目的残留重写标记\n\n"
        f"- 时间：{__import__('datetime').datetime.now():%Y-%m-%d %H:%M}\n"
        f"- 清掉 {n} 条，明细：\n\n"
        + "".join(
            f"  - {r['native_id']}（layer={r['decision_layer']}/{r['decision_status']}, "
            f"gone={r['gone_at'] or '-'}）\n" for r in rows)
        + f"- 回滚：备份 catalog-*.sqlite3（改前快照），或对上述 uid 重新 "
          f"mark_needs_rewrite。\n",
        encoding="utf-8",
    )
    print(f"留痕：{REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
