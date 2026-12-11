#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把「faith 标志」与「现判据」对齐——纯规则，不调 LLM。

解决两件事（都属存量遗留，不是新问题）：

1. **faith=ok 但正文已不可核验**。faith 当时是按旧证据口径判的（画面描述
   被算作画面文字）；`a17-form-3` 起证据只认画面上的字，`a17-form-4` 起
   判定也不再读摘要。这些条目的 ok 已无依据，卷里会给读者「已核验」错觉。
   改判 suspect 后卷层只加一句提示，**不搬卷**（搬 29 卷只由 suspect_reason
   触发，那是转录幻觉）。

2. **needs_rewrite 卡在「没有素材可重写」的条目上**。重写要有原文；正文
   不足 40 有效字的条目重写只会再从标题编，属永久假待办。清掉标志，
   保留 suspect 状态与 note（编造事实仍然可见）。

只改 `summaries` 的 `faith_status` / `faith_note` / `needs_rewrite`，
不动 `items` 的任何判定字段，因此不需要重判、不影响卷归属。

用法：
    python scripts/rejudge_faith_flags.py            # dry-run：只报会改什么
    python scripts/rejudge_faith_flags.py --apply    # 写库（单事务）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.evidence import MIN_OCR_EVIDENCE, has_verifiable_body, ocr_evidence_chars
from core.forms import speech_evidence_chars

DB = ROOT / "config" / "state" / "catalog.sqlite3"
NO_SPEECH_MIN = 40

SELECT = """
  select i.uid, i.title, i.ocr_text, i.decision_layer, i.decision_status,
         coalesce(t.text,'') tx, coalesce(t.polished,'') po,
         coalesce(s.summary,'') sm, coalesce(s.faith_status,'') fs,
         coalesce(s.faith_note,'') note, coalesce(s.needs_rewrite,0) nr
  from summaries s
  join items i on i.uid = s.uid
  left join transcripts t on t.uid = i.uid and t.status = 'ok'
  where s.status = 'ok'
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认 dry-run）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")

    flip: list[tuple[str, str]] = []      # (uid, 新 note)
    clear: list[str] = []                 # 只清 needs_rewrite 的 uid
    keep: list[str] = []                  # 有正文、保留重写队列
    for r in conn.execute(SELECT):
        speech = speech_evidence_chars(r["tx"], r["po"])
        ocr_chars = ocr_evidence_chars(r["ocr_text"])
        body_ok = has_verifiable_body(speech, r["ocr_text"])
        if r["fs"] == "ok" and not body_ok:
            note = (f"正文无可核验内容（口播有效字 {speech} < {NO_SPEECH_MIN}，"
                    f"画面文字有效字 {ocr_chars} < {MIN_OCR_EVIDENCE}），"
                    "摘要只能由标题推测，不可核验")
            flip.append((r["uid"], note))
        elif r["nr"] and speech < NO_SPEECH_MIN:
            # 重写链路用的是**纠错后的口播正文**（summarize_batch Q70），
            # 没有口播就没有可重写的来源；哪怕画面文字很多，重写也只会
            # 再从标题/画面推测一遍。这类一律清标志。
            clear.append(r["uid"])
        elif r["nr"]:
            keep.append(r["uid"])

    print(f"待改判 faith ok → suspect：{len(flip)} 条")
    print(f"待清假待办 needs_rewrite（无素材可重写）：{len(clear)} 条")
    print(f"保留重写队列（有正文，重写有意义）：{len(keep)} 条")
    for r in conn.execute(SELECT):
        if any(r["uid"] == u for u, _ in flip[:5]):
            print(f"   改判  {(r['title'] or '')[:40]}")

    if not args.apply:
        print("\n[dry-run] 未写库；加 --apply 执行")
        conn.close()
        return 0

    with conn:
        for uid, note in flip:
            # needs_rewrite 一律 0：无素材可重写，排队只会变成永久假待办
            conn.execute(
                "update summaries set faith_status='suspect', faith_note=?, "
                "needs_rewrite=0 where uid=?", (note, uid))
        for uid in clear:
            conn.execute("update summaries set needs_rewrite=0 where uid=?", (uid,))
    print(f"\n已写库：改判 {len(flip)} 条，清假待办 {len(clear)} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
