# -*- coding: utf-8 -*-
"""列出 21:15 备份 vs 现库的具体改动条目（只读），供结案报告附录。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OLD = ROOT / "config" / "state" / "backups" / "catalog-20261210-2115-pre-summary-defects.sqlite3"

QUERIES = [
    ("A. 摘要状态变化", """
        select i.native_id, o.status, s.status, substr(ifnull(o.error,''),1,40)
        from summaries s join old.summaries o using(uid) join items i using(uid)
        where s.status <> o.status order by 1"""),
    ("B. 忠实度结论变化", """
        select i.native_id, ifnull(o.faith_status,'(空)'), ifnull(s.faith_status,'(空)'), substr(ifnull(s.faith_note,''),1,46)
        from summaries s join old.summaries o using(uid) join items i using(uid)
        where ifnull(s.faith_status,'') <> ifnull(o.faith_status,'') order by 1"""),
    ("C. 转录改动", """
        select i.native_id, o.status, t.status, length(ifnull(o.text,'')), length(ifnull(t.text,''))
        from transcripts t join old.transcripts o using(uid) join items i using(uid)
        where ifnull(t.text,'') <> ifnull(o.text,'') or t.status <> o.status order by 1"""),
    ("D. reason_codes 改动", """
        select i.native_id, ifnull(o.reason_codes,''), ifnull(i.reason_codes,'')
        from items i join old.items o using(uid)
        where ifnull(i.reason_codes,'') <> ifnull(o.reason_codes,'') order by 1"""),
]


def main() -> None:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.execute("attach database ? as old", (str(OLD),))
    for name, sql in QUERIES:
        rows = conn.execute(sql).fetchall()
        print(f"\n===== {name}（{len(rows)} 条）=====")
        for r in rows:
            print(" | ".join(str(x) for x in r))
    conn.close()


if __name__ == "__main__":
    main()
