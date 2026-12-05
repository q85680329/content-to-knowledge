#!/usr/bin/env python
"""时间戳文稿查询：定位「第几分钟讲了什么」。

为什么
------
whisper 本来就输出段级时间戳，2026-12-04 起转录时随 ts_segments 列落库。
历史条目媒体已删无法补跑，所以只有新转录的条目有此数据。

用法
----
  python scripts/transcript_timeline.py --uid douyin:7xxxxxxxxx
  python scripts/transcript_timeline.py --native-id 7509363065138285864
  python scripts/transcript_timeline.py --uid douyin:7xx --keyword 显存
      # 只看命中关键词的段（含前后各 1 段上下文）
  python scripts/transcript_timeline.py --stats     # 看有多少条带时间戳

输出格式：[mm:ss-mm:ss] 段文本
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def fmt(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def main() -> int:
    parser = argparse.ArgumentParser(description="时间戳文稿查询")
    parser.add_argument("--uid", default="")
    parser.add_argument("--native-id", default="")
    parser.add_argument("--keyword", default="", help="只看命中段（含前后各1段）")
    parser.add_argument("--stats", action="store_true", help="统计覆盖情况")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    if args.stats:
        total, with_ts = conn.execute(
            "select count(*), sum(case when ts_segments != '' then 1 else 0 end)"
            " from transcripts where status='ok' and chars>0"
        ).fetchone()
        print(f"有正文转录 {total} 条，带时间戳 {with_ts or 0} 条"
              f"（2026-12-04 起新增转录才有）")
        conn.close()
        return 0

    if not args.uid and not args.native_id:
        parser.error("需要 --uid 或 --native-id（或 --stats）")

    row = conn.execute(
        """
        select t.ts_segments, t.duration, t.chars, i.title
        from transcripts t join items i on i.uid = t.uid
        where t.status='ok' and (? != '' and t.uid = ?
              or ? != '' and t.native_id = ?)
        """,
        (args.uid, args.uid, args.native_id, args.native_id),
    ).fetchone()
    conn.close()

    if not row:
        print("没有找到这条转录")
        return 1
    print(f"《{(row['title'] or '')[:56]}》　{row['chars']} 字 / {fmt(row['duration'] or 0)}")

    segs = json.loads(row["ts_segments"]) if row["ts_segments"] else []
    if not segs:
        print("该条没有时间戳数据（早于 2026-12-04 转录，媒体已删无法补）")
        return 0

    if args.keyword:
        hits = [i for i, s in enumerate(segs) if args.keyword in s[2]]
        if not hits:
            print(f"未命中关键词「{args.keyword}」")
            return 0
        shown: set[int] = set()
        for i in hits:
            shown.update(range(max(0, i - 1), min(len(segs), i + 2)))
        segs = [s for j, s in enumerate(segs) if j in sorted(shown)]
        print(f"关键词「{args.keyword}」命中 {len(hits)} 段：\n")

    for start, end, text in segs:
        print(f"[{fmt(start)}-{fmt(end)}] {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
