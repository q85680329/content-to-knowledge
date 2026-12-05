#!/usr/bin/env python
"""一次性：把「标称成功但正文为空」的僵尸转录重置为待重转。

2026-12-05 现场：triage_hallucination 在「整篇都是结构性幻觉」时清空了 text，
但没改 status/chars，留下 status='ok'、chars>0、text='' 的 40 条。
本脚本只改这三列与 items 的待转状态，不动其他任何字段。

用法：python scripts/_retry_hollow.py [--apply]
不加 --apply 只打印将要处理的数量。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "config" / "state" / "catalog.sqlite3"
MARK = "整篇结构性幻觉已清空，待重转"


def main() -> int:
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB, timeout=60)
    try:
        uids = [r[0] for r in conn.execute(
            "select uid from transcripts where status='ok' "
            "and trim(coalesce(text,''))='' and coalesce(chars,0)>0"
        )]
        print(f"待重置 {len(uids)} 条")
        if not apply:
            print("（dry-run，加 --apply 才写库）")
            return 0

        # status 改成 failed：pick_items 排除 ok/empty/skipped_no_video 三种，
        # 停在 empty 会被永久跳过，所以必须先离开 empty/ok。
        cur = conn.execute(
            "update transcripts set status='failed', chars=0, error=? "
            "where status='ok' and trim(coalesce(text,''))='' and coalesce(chars,0)>0",
            (MARK,),
        )
        print(f"  transcripts 重置 {cur.rowcount} 条")
        cur = conn.execute(
            "update items set transcript_status='not_requested', transcript_len=0 "
            "where transcript_status='empty' and uid in "
            "(select uid from transcripts where error=?)",
            (MARK,),
        )
        print(f"  items 置为待转 {cur.rowcount} 条")
        conn.commit()
        left = conn.execute(
            "select count(*) from transcripts where status='ok' "
            "and trim(coalesce(text,''))='' and coalesce(chars,0)>0"
        ).fetchone()[0]
        print(f"  剩余僵尸行 {left} 条")
        return 0 if left == 0 else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
