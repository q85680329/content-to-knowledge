#!/usr/bin/env python
"""把「正文不可用」的条目摘要置为 no_body 终态（转目录条目）。

背景（R21，2026-12-06 实测）：R19 把 8 条 ASR 乱码/歌词条目手工置成
`status='no_body'`（只留标题+画面文字当目录条目）。第二天守护又把这 8 条
重新摘要成 `status='ok'`，产出「转录内容为乱码，无法提取有效信息」这类
垃圾摘要，再触发重写与忠实度复检 —— 白烧几十次调用，R19 的判断被无声推翻。

根因不在判定，在口径：待摘要的候选筛选只认 `status='ok'` 算完成，
`no_body` 对它等于「还没摘要」。现已统一（store.SUMMARY_MAX_ATTEMPTS 同源，
pick_rows / 守护 / 看护 三处都排除 no_body），本脚本负责把历史判定补回去。

用法：
  python scripts/mark_no_body.py output/no-body-converted.txt          # 只看
  python scripts/mark_no_body.py output/no-body-converted.txt --apply  # 写库

清单文件：每行一个 uid（`douyin:xxx`），空行与 # 开头的行忽略。
可重复执行（幂等）：已是 no_body 的条目跳过，不会覆盖别的状态。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 与 R19 的处理一致：正文不可用的条目，摘要里的派生字段一并清空，
# 否则卷里会显示「无法提取有效信息」这类没有信息量的正文。
CLEAR_FIELDS = ("summary", "points", "questions", "concepts",
                "tools", "evidence", "tags", "value")


def load_uids(path: Path) -> list[str]:
    if not path.exists():
        raise SystemExit(f"清单文件不存在：{path}")
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line if ":" in line else f"douyin:{line}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="把正文不可用的条目摘要置为 no_body")
    ap.add_argument("uid_file", help="uid 清单（每行一个）")
    ap.add_argument("--apply", action="store_true", help="真写库（默认只看）")
    ap.add_argument("--reason", default="正文不可用（ASR 乱码/歌词），转目录条目",
                    help="写进 summaries.error 的原因说明")
    args = ap.parse_args()

    uids = load_uids(Path(args.uid_file))
    if not uids:
        print("清单是空的，无事可做")
        return 0

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        marks = ",".join("?" * len(uids))
        rows = conn.execute(
            f"select uid, status, faith_status, coalesce(rewrite_attempts,0) rw "
            f"from summaries where uid in ({marks})", uids).fetchall()
        by_uid = {r["uid"]: r for r in rows}
        todo = [u for u in uids if u in by_uid and by_uid[u]["status"] != "no_body"]
        missing = [u for u in uids if u not in by_uid]
        already = [u for u in uids if u in by_uid and by_uid[u]["status"] == "no_body"]

        print(f"清单 {len(uids)} 条：待改 {len(todo)}、已是 no_body {len(already)}、"
              f"无摘要行 {len(missing)}")
        for u in todo:
            r = by_uid[u]
            print(f"  {u}  status={r['status']} faith={r['faith_status'] or '-'} "
                  f"rewrite={r['rw']} → no_body")
        if missing:
            print("  无摘要行（跳过）：" + "、".join(missing[:5])
                  + ("…" if len(missing) > 5 else ""))
        if not args.apply:
            print("\n（dry-run，加 --apply 才写库）")
            return 0
        if not todo:
            print("无需改动")
            return 0

        sets = ", ".join(f"{f}=''" for f in CLEAR_FIELDS)
        conn.execute(
            f"update summaries set status='no_body', {sets}, "
            f"faith_status='', faith_note='', needs_rewrite=0, error=? "
            f"where uid in ({','.join('?' * len(todo))})",
            [args.reason, *todo],
        )
        conn.commit()
        print(f"\n已写库：{len(todo)} 条置为 no_body（清空正文派生字段）")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
