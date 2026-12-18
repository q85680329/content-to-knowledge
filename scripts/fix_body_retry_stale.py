#!/usr/bin/env python
"""R246：body_retry_queue 标记滞后收口（默认 dry-run，无备份拒绝写库）。

背景：批次 8（只读）查出 71 条 pending 中 61 条报「未取到有效正文（仅 0 字）」，
但其中 39 条口播有效字 >= 40（中位 328）且摘要齐全——正文早已由别的链路补齐，
只有队列记账没同步，导致控制台持续刷「待补正文」、下次重试还会做无用功。

判据（单一真相源，不另立阈值）：
  * core.evidence.MIN_SPEECH_CHARS (=40) —— 证据层「算有正文」的既有阈值；
  * core.forms.speech_evidence_chars() + core.evidence.ocr_evidence_chars()
    —— 与摘要/归卷同一套证据口径，不用原始 length(text)。

只处理 status='pending' 且 last_error 含「未取到有效正文」的行，且只改
status/last_error/updated_at 三列；**不碰正文、摘要、四态、重试次数**。
剩余 22 条（9 条正文本身短、13 条确实无正文）仍在退避自愈周期内
（attempts=5/8，next_retry_at 未到），不替重试做决定，原样保留。

用法：
    python scripts/fix_body_retry_stale.py              # dry-run 出清单
    python scripts/fix_body_retry_stale.py --backup     # WAL 安全备份
    python scripts/fix_body_retry_stale.py --apply      # 写库（须先备份）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_TAG = "pre-r246-body-retry-stale"

sys.path.insert(0, str(ROOT))
from core import evidence, forms, store  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def useful_chars(text: str, polished: str, ocr: str) -> int:
    """现码证据口径的有效字（与摘要/归卷同一套）。"""
    return (forms.speech_evidence_chars(text, polished)
            + evidence.ocr_evidence_chars(ocr))


def collect(conn: sqlite3.Connection) -> tuple[list[dict], list[dict]]:
    """返回 (应收口, 应保留)。只读。"""
    rows = conn.execute(
        """select b.uid, b.attempts, b.last_error, b.next_retry_at,
                  t.text, t.polished, i.ocr_text
           from body_retry_queue b
           join items i on i.uid = b.uid
           left join transcripts t on t.uid = b.uid
           where b.status = 'pending'
             and b.last_error like '%未取到有效正文%'"""
    ).fetchall()
    fix: list[dict] = []
    keep: list[dict] = []
    for r in rows:
        n = useful_chars(r["text"] or "", r["polished"] or "", r["ocr_text"] or "")
        item = {"uid": r["uid"], "chars": n, "attempts": r["attempts"],
                "next_retry_at": r["next_retry_at"]}
        (fix if n >= evidence.MIN_SPEECH_CHARS else keep).append(item)
    return fix, keep


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真写库（须已有备份）")
    ap.add_argument("--backup", action="store_true", help="打一份 WAL 安全备份")
    args = ap.parse_args()

    if args.backup:
        target = DB.parent / (
            f"catalog-{BACKUP_TAG}-{datetime.now():%Y%m%d-%H%M%S}.sqlite3")
        store.backup_database(DB, target)
        print(f"备份完成：{target.name}（WAL 安全）")
        return 0

    if args.apply:
        backups = sorted(DB.parent.glob(f"catalog-{BACKUP_TAG}-*.sqlite3"))
        if not backups:
            print(f"错误：没有 {BACKUP_TAG} 标签的备份，拒绝写库。先跑 --backup",
                  file=sys.stderr)
            return 2
        print(f"使用备份：{backups[-1].name}")

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    fix, keep = collect(conn)
    conn.close()

    print(f"待收口 {len(fix)} 条（有效字 >= {evidence.MIN_SPEECH_CHARS}）｜"
          f"保留 pending {len(keep)} 条（正文短或无正文，退避自愈中）")
    print("--- 收口清单（前 8 条）---")
    for r in fix[:8]:
        print(f"  {r['uid']}  有效字 {r['chars']}  attempts={r['attempts']}")
    if len(fix) > 8:
        print(f"  ... 其余 {len(fix) - 8} 条")
    print("--- 保留 pending（不替重试做决定）按有效字分布 ---")
    from collections import Counter
    print(" ", dict(Counter(x["chars"] // 10 * 10 for x in keep)))

    if not args.apply:
        print("\n[dry-run] 未写库。确认清单后：先 --backup，再 --apply")
        return 0

    backups = sorted(DB.parent.glob(f"catalog-{BACKUP_TAG}-*.sqlite3"))
    if not backups:
        print(f"错误：无备份，拒绝写库", file=sys.stderr)
        return 2

    conn = sqlite3.connect(DB, timeout=10)
    changed = 0
    for row in fix:
        uid = row["uid"]
        cur = conn.execute(
            """update body_retry_queue
                  set status='done', last_error='',
                      updated_at=datetime('now','localtime')
                where uid=? and status='pending'""", (uid,))
        changed += cur.rowcount
    conn.commit()
    conn.close()
    print(f"\n落库完成：改 done {changed} 条（预期 {len(fix)}）。"
          f"未动正文/摘要/四态/attempts。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
