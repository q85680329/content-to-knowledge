#!/usr/bin/env python
"""一次性：无正文条目的摘要与纠错状态归位。

2026-12-05 现场：40 条无口播条目被清空正文后，摘要仍是 status='ok'，
导致巡检每轮都报「无语音条目仍生成了摘要」；其中 2 条 polished 也是空，
纠错却标 ok。这里只改状态列，不删任何数据。

用法：python scripts/_fix_no_body_meta.py [--apply]
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "config" / "state" / "catalog.sqlite3"


def main() -> int:
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB, timeout=60)
    try:
        # 无正文 = transcripts 里 status 非 ok，或字数为 0，或正文是空串
        no_body = (
            "select uid from transcripts where status != 'ok' "
            "or coalesce(chars,0) = 0 or trim(coalesce(text,'')) = ''"
        )
        n_sum = conn.execute(
            f"select count(*) from summaries where status='ok' and uid in ({no_body})"
        ).fetchone()[0]
        n_pol = conn.execute(
            "select count(*) from transcripts where polish_status='ok' "
            "and trim(coalesce(polished,''))=''"
        ).fetchone()[0]
        print(f"待归位：摘要 {n_sum} 条、纠错 {n_pol} 条")
        if not apply:
            print("（dry-run，加 --apply 才写库）")
            return 0

        conn.execute(
            f"update summaries set status='no_body', "
            f"error='无正文，摘要仅依据标题生成，不进知识库' "
            f"where status='ok' and uid in ({no_body})"
        )
        conn.execute(
            "update transcripts set polish_status='rejected', "
            "polish_note='无正文可纠错（原文为空），保留原状' "
            "where polish_status='ok' and trim(coalesce(polished,''))=''"
        )
        conn.commit()
        print("已写库")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
