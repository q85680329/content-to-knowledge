#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R243 清理：删除 transcripts 表里 items 已不存在的孤儿行（2026-12-18）。

背景
----
R242 审计报「transcripts 51 条孤儿行」（items 行已删、转录行留着）。
R243 实测确认：**51 条全是 bilibili 的空转录行**——
status 分布 `empty` 45 / `skipped_too_long` 5 / `skipped_no_video` 1，
**正文总字数 0**，且 `items` 表里确实没有对应 uid（0 条命中）。
即：这批行既没有内容、也没有主人，删掉不丢任何信息。

安全边界
--------
- **先备份**：跑之前必须已有快照（本轮快照 tag = ``pre-r243-cleanup``）。
- **只删 orphans**：SQL 用 ``left join items`` 精确圈定，绝不碰有主人的行。
- **默认 dry-run**：``--apply`` 才删；``--verify`` 对账。
- **幂等**：重复跑不会重复删（删完 orphans = 0）。

用法
----
    python scripts/clean_orphan_transcripts.py
    python scripts/clean_orphan_transcripts.py --apply
    python scripts/clean_orphan_transcripts.py --verify
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config" / "state" / "catalog.sqlite3"
ORPHAN_SQL = (
    "select t.uid, t.status, coalesce(t.chars,0) c, length(coalesce(t.text,'')) tl "
    "from transcripts t left join items i on i.uid = t.uid "
    "where i.uid is null"
)


def open_ro():
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main() -> int:
    ap = argparse.ArgumentParser(description="删除 transcripts 孤儿行")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()

    if args.verify:
        conn = open_ro()
        try:
            n = conn.execute(
                "select count(*) from transcripts t left join items i on i.uid=t.uid "
                "where i.uid is null"
            ).fetchone()[0]
            total = conn.execute("select count(*) from transcripts").fetchone()[0]
            print("== 对账 ==")
            print(f"  transcripts 总行数 : {total}")
            print(f"  孤儿行（items 无主）: {n}")
            print("  结论:", "干净 ✓" if n == 0 else f"仍有 {n} 条 ✗")
            return 0 if n == 0 else 1
        finally:
            conn.close()

    conn = open_ro()
    try:
        rows = conn.execute(ORPHAN_SQL).fetchall()
    finally:
        conn.close()

    total_chars = sum(r["tl"] or 0 for r in rows)
    print("== transcripts 孤儿行清单 ==")
    print(f"  条数     : {len(rows)}")
    print(f"  正文总字数: {total_chars}")
    from collections import Counter
    print(f"  status  : {dict(Counter(r['status'] for r in rows))}")
    for r in rows[:8]:
        print(f"    {r['uid']:36s} status={r['status']:20s} chars={r['c']} 正文={r['tl']}B")
    if len(rows) > 8:
        print(f"    … 其余 {len(rows) - 8} 条")
    if not args.apply:
        print("\n这是 dry-run。确认后加 --apply 才删（需已有快照）。")
        return 0

    # 写库：先备份检查
    snap = sorted((ROOT / "config/state/backups").glob("catalog-*-pre-r243-cleanup.sqlite3"))
    if not snap:
        print("⚠ 中止：没找到 pre-r243-cleanup 快照，先跑 "
              "`python scripts/backup_guard.py --snapshot --tag pre-r243-cleanup`")
        return 2

    conn = sqlite3.connect(DB)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        uids = [r["uid"] for r in rows]
        deleted = 0
        for u in uids:
            cur = conn.execute("delete from transcripts where uid=?", (u,))
            deleted += cur.rowcount
        conn.commit()
        print(f"\n已删除 {deleted} 条孤儿转录行（提交完成）")
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        print(f"❌ 失败已回滚：{exc}")
        return 1
    finally:
        conn.close()

    conn = open_ro()
    try:
        left = conn.execute(
            "select count(*) from transcripts t left join items i on i.uid=t.uid "
            "where i.uid is null"
        ).fetchone()[0]
        total = conn.execute("select count(*) from transcripts").fetchone()[0]
        items_n = conn.execute("select count(*) from items").fetchone()[0]
    finally:
        conn.close()
    print(f"  transcripts 总行数 {total}（原 4219）；孤儿 {left}；items {items_n}（应不变）")
    return 0 if left == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
