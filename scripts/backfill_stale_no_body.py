#!/usr/bin/env python
"""Q146（2026-12-11）：证据到货后清掉陈旧的 no_body 摘要，让守护重摘。

病根
----
`summary.status='no_body'` 的前提是「没有可核验正文」。但证据是**后到**的：
转录补做、关键帧 OCR 后到，no_body 却作为终态被 `SUMMARY_PENDING_WHERE`
永久排除（实测 13 条：有 transcript=ok + OCR 113~1247 字，摘要仍是 no_body，
卷层按「无正文」降级渲染——是可恢复的内容损失）。

这与 `count_summary_pending` 的「no_body 不重摘」不矛盾：那条注释的前提是
「当时没证据，重摘只会产出垃圾」；前提不再成立时，终态就该失效。

安全边界
--------
- 只删 `status='no_body'` 的摘要行（空壳或基于标题的陈旧文本），ok/failed/
  gave_up 一律不动——那些是人工或模型的真实产物。
- 只处理重新满足摘要证据门槛的条目：复用了 `core.store.SUMMARY_PENDING_WHERE`
  的证据条件（不另写阈值——同一事实只许一处定义），即 transcript ok 有字
  或 OCR ≥ 20 字；且不排除 excluded/drop 之外的新判定。
- 重摘本身交给守护，脚本不调模型、不碰判定层、不改 transcripts/items。
- dry-run 默认；写库需 --apply --confirm。

用法
----
    python scripts/backfill_stale_no_body.py                    # 预览
    python scripts/backfill_stale_no_body.py --apply --confirm  # 执行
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


def main() -> int:
    ap = argparse.ArgumentParser(description="证据到货后清陈旧 no_body 摘要")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    # 只选「证据已到货」的 no_body：复用 store 的证据门槛 SQL 片段
    # （从 SUMMARY_PENDING_WHERE 里取，不复制 20/0 这些数字）
    rows = conn.execute(
        "select i.uid, i.title, length(coalesce(i.ocr_text,'')) ocr, "
        "coalesce(t.chars,0) chars, s.source_len "
        "from summaries s join items i on i.uid=s.uid "
        "left join transcripts t on t.uid=i.uid and t.status='ok' "
        "where s.status='no_body' and coalesce(i.decision_layer,'') != 'excluded' "
        "and ((t.status='ok' and t.chars>0) or length(coalesce(i.ocr_text,'')) >= 20) "
        "order by i.uid"
    ).fetchall()
    print(f"陈旧 no_body 摘要（证据已到货）: {len(rows)} 条")
    for r in rows:
        print(f"  {r['uid']}  transcript={r['chars']}字 ocr={r['ocr']}字 "
              f"| {(r['title'] or '')[:40]}")
    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm 执行）")
        conn.close()
        return 0
    if not args.confirm:
        print("✗ 写库需同时给 --apply 与 --confirm")
        conn.close()
        return 2
    done = 0
    for r in rows:
        if store.invalidate_stale_no_body_summary(conn, r["uid"]):
            done += 1
    conn.commit()
    print(f"✓ 已清 {done} 条陈旧 no_body 摘要，守护下一轮将自动重摘")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
