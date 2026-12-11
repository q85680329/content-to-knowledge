# -*- coding: utf-8 -*-
"""对比 21:15 修复前备份与现库的逐字段差异（只读）。

用途：为结案报告提供实测改动条数，不写任何库。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OLD = ROOT / "config" / "state" / "backups" / "catalog-20261210-2115-pre-summary-defects.sqlite3"

PAIRS = [
    ("摘要 summary", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.summary,'')<>ifnull(o.summary,'')"),
    ("摘要 points", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.points,'')<>ifnull(o.points,'')"),
    ("摘要 value", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.value,'')<>ifnull(o.value,'')"),
    ("摘要 status", "select count(*) from summaries s join old.summaries o using(uid) where s.status<>o.status"),
    ("faith_status", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.faith_status,'')<>ifnull(o.faith_status,'')"),
    ("faith_note", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.faith_note,'')<>ifnull(o.faith_note,'')"),
    ("needs_rewrite", "select count(*) from summaries s join old.summaries o using(uid) where ifnull(s.needs_rewrite,0)<>ifnull(o.needs_rewrite,0)"),
    ("items.title", "select count(*) from items i join old.items o using(uid) where ifnull(i.title,'')<>ifnull(o.title,'')"),
    ("items 层态", "select count(*) from items i join old.items o using(uid) where i.decision_layer<>o.decision_layer or i.decision_status<>o.decision_status"),
    ("items.reason_codes", "select count(*) from items i join old.items o using(uid) where ifnull(i.reason_codes,'')<>ifnull(o.reason_codes,'')"),
    ("items.bucket", "select count(*) from items i join old.items o using(uid) where ifnull(i.bucket,'')<>ifnull(o.bucket,'')"),
    ("transcripts.polished", "select count(*) from transcripts t join old.transcripts o using(uid) where ifnull(t.polished,'')<>ifnull(o.polished,'')"),
    ("transcripts.text", "select count(*) from transcripts t join old.transcripts o using(uid) where ifnull(t.text,'')<>ifnull(o.text,'')"),
    ("transcripts.status", "select count(*) from transcripts t join old.transcripts o using(uid) where t.status<>o.status"),
]


def main() -> None:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.execute("attach database ? as old", (str(OLD),))
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731

    print(f"{'字段':<22}{'改动条数'}")
    print("-" * 34)
    for name, sql in PAIRS:
        print(f"{name:<22}{one(sql)}")
    print("-" * 34)
    print(f"{'topic_entries 净变化':<22}{one('select (select count(*) from topic_entries)-(select count(*) from old.topic_entries)')}")
    print(f"{'human_decisions 净变化':<22}{one('select (select count(*) from human_decisions)-(select count(*) from old.human_decisions)')}")
    print(f"{'summary_versions 净变化':<22}{one('select (select count(*) from summary_versions)-(select count(*) from old.summary_versions)')}")
    print(f"{'items 现库独有':<22}{one('select count(*) from items where uid not in (select uid from old.items)')}")
    print(f"{'items 备份独有':<22}{one('select count(*) from old.items where uid not in (select uid from items)')}")
    conn.close()


if __name__ == "__main__":
    main()
