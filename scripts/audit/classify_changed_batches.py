# -*- coding: utf-8 -*-
"""把 73 条被改写的摘要按批次清单归类，找出未归入任何批次的条目（只读）。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OLD = ROOT / "config" / "state" / "backups" / "catalog-20261210-2115-pre-summary-defects.sqlite3"

BATCH_FILES = {
    "batch1-noise": ROOT / "output" / "uids-batch1-noise.txt",
    "batch2-D": ROOT / "output" / "uids-batch2-D.txt",
    "batch3-C": ROOT / "output" / "uids-batch3-C.txt",
    "batch12": ROOT / "output" / "uids-batch12.txt",
}


def load_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.add(line.split()[0].replace("douyin:", ""))
    return out


def main() -> None:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.execute("attach database ? as old", (str(OLD),))
    changed = [
        r[0]
        for r in conn.execute(
            "select i.native_id from summaries s join old.summaries o using(uid) join items i using(uid) "
            "where ifnull(s.summary,'')<>ifnull(o.summary,'')"
        )
    ]
    changed = set(changed)
    print(f"摘要改写总数 {len(changed)}")
    covered: set[str] = set()
    for name, path in BATCH_FILES.items():
        ids = load_ids(path) & changed
        covered |= ids
        print(f"  {name:<14} 文件内命中 {len(ids)}")
    rest = sorted(changed - covered)
    print(f"\n未归入上述批次 {len(rest)} 条：")
    for nid in rest:
        row = conn.execute(
            "select substr(ifnull(i.title,''),1,30), s.status, ifnull(s.faith_status,'') from items i join summaries s using(uid) where i.native_id=?",
            (nid,),
        ).fetchone()
        print(f"  {nid} | {row[0]} | {row[1]} | faith={row[2]}")
    conn.close()


if __name__ == "__main__":
    main()
