#!/usr/bin/env python
"""重置需要重新质检的摘要（截断的证据 / 口径变更后的存量）。

背景（2026-12-05）
------------------
忠实度质检的输出有两个截断上限：
  - num_predict=200：一条摘要常有 3~5 个编造点，200 token 只够写两个，
    后面的编造点直接被丢掉——用户实测「文字被截断了，问题在后面就没有了」。
  - problems 截断到 300 字：证据本身也被砍。

两个上限都已调大（num_predict=800、problems 上限 2000），
但**已经判过的存量**还带着旧的截断证据，需要重新判定。

本脚本只重置「证据被截断」的条目（note 长度贴着旧上限），
不做全量重检——全量 2000+ 条要跑一两个小时，性价比低。

安全约束：
- 默认 dry-run；
- --apply 前备份数据库；
- 重置时把旧证据存进 faith_note_history（不丢信息）。

用法：
  python scripts/reset_truncated_faith.py           # 看影响面
  python scripts/reset_truncated_faith.py --apply   # 执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
sys.stdout.reconfigure(encoding="utf-8")


def _backup_db(target: Path) -> None:
    """SQLite backup API 备份（Q81 WAL 安全：快照含 -wal 未合并数据）。"""
    src = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


# 旧上限：note 长度达到这个值就说明是被截断的
OLD_LIMIT = 300
# 判定「贴着上限」的阈值：≥ 95% 视为截断
NEAR_LIMIT = int(OLD_LIMIT * 0.95)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--all", action="store_true",
                    help="重置全部 suspect（不只截断的）")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    if args.all:
        rows = conn.execute(
            "select uid, faith_note from summaries "
            "where faith_status='suspect' and trim(coalesce(faith_note,''))!=''"
        ).fetchall()
    else:
        rows = conn.execute(
            "select uid, faith_note from summaries "
            "where faith_status='suspect' and length(faith_note) >= ?",
            (NEAR_LIMIT,),
        ).fetchall()
    total_suspect = conn.execute(
        "select count(*) c from summaries where faith_status='suspect'"
    ).fetchone()["c"]
    conn.close()

    print(f"suspect 总数 {total_suspect} 条；"
          f"本次将重置 {len(rows)} 条"
          + ("（全部 suspect）" if args.all else f"（证据长度 ≥ {NEAR_LIMIT}，即被旧上限截断）"))
    if not rows:
        print("没有需要重置的条目。")
        return 0

    print("\n样例：")
    for row in rows[:5]:
        note = (row["faith_note"] or "").replace("\n", " ")
        print(f"  {row['uid']} 证据 {len(note)} 字 …{note[-60:]}")

    if not args.apply:
        print("\nDRY-RUN（未写库）。加 --apply 执行。")
        return 0

    backup = DB.with_suffix(f".sqlite3.bak-faithreset-{datetime.now():%H%M%S}")
    _backup_db(backup)
    print(f"\n已备份数据库 → {backup.name}")

    conn = sqlite3.connect(DB, timeout=60)
    cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
    if "faith_note_history" not in cols:
        conn.execute(
            "alter table summaries add column faith_note_history "
            "text not null default ''"
        )
    uids = [row["uid"] for row in rows]
    marks = ",".join("?" * len(uids))
    conn.execute(
        f"update summaries set faith_note_history = "
        f"coalesce(nullif(faith_note,''), faith_note_history), "
        f"faith_note='', faith_status='' where uid in ({marks})",
        tuple(uids),
    )
    conn.commit()
    conn.close()
    print(f"已重置 {len(uids)} 条，证据存进 faith_note_history。")
    print("守护下一轮抽检会重新判定它们（每轮 10%）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
