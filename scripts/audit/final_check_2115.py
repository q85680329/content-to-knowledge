# -*- coding: utf-8 -*-
"""结案前终检：三条同型编造 + 7142 转录 + 脏串归零（只读）。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DB = ROOT / "config" / "state" / "catalog.sqlite3"

UIDS = {
    "7142845136089648420": "转录幻觉句已清空？",
    "7614062173521743154": "GLM5 被写成 GLM-4.5？",
    "7704647935380639601": "达芬奇 FILMSTUDIO？",
}

DIRTY = [
    ("摘要含 WorkBuddy 8", "select count(*) from summaries where summary like '%WorkBuddy 8%'"),
    ("摘要含 GLM-4.5", "select count(*) from summaries where summary like '%GLM-4.5%'"),
    ("摘要含 FILMSTUDIO", "select count(*) from summaries where summary like '%FILMSTUDIO%'"),
    ("摘要含 明波/明镜/MING", "select count(*) from summaries where summary like '%明波%' or summary like '%明镜%' or summary like '%MING PAO%'"),
    ("摘要含 版本过低", "select count(*) from summaries where summary like '%版本过低%'"),
    ("摘要含 不吝点赞", "select count(*) from summaries where summary like '%不吝点赞%'"),
    ("标题含 版本过低", "select count(*) from items where title like '%版本过低%'"),
    ("no_body 但 faith 非空", "select count(*) from summaries where status='no_body' and ifnull(faith_status,'')<>''"),
    ("reason_codes 重复", "select count(*) from items where reason_codes like '%HUMAN_DECIDED%HUMAN_DECIDED%'"),
    ("needs_rewrite=1", "select count(*) from summaries where needs_rewrite=1"),
    ("摘要含 关键帧", "select count(*) from summaries where summary like '%关键帧%'"),
]


def main() -> None:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731

    for nid, why in UIDS.items():
        uid = f"douyin:{nid}"
        row = conn.execute(
            "select s.status, ifnull(s.faith_status,''), length(ifnull(s.summary,'')), "
            "substr(ifnull(s.summary,''),1,90), t.status, length(ifnull(t.text,'')), length(ifnull(t.polished,'')) "
            "from items i left join summaries s using(uid) left join transcripts t using(uid) where i.uid=?",
            (uid,),
        ).fetchone()
        print(f"[{nid}] {why}")
        print(f"  summary: status={row[0]} faith={row[1]} len={row[2]}")
        print(f"  head: {row[3]!r}")
        print(f"  transcript: status={row[4]} text_len={row[5]} polished_len={row[6]}")
        print()

    print("脏串归零检查")
    print("-" * 34)
    for name, sql in DIRTY:
        print(f"{name:<24}{one(sql)}")
    conn.close()


if __name__ == "__main__":
    main()
