#!/usr/bin/env python
"""定向忠实度重判：只跑指定的 5 条新摘要（2026-12-10 OCR 重摘要结果）。

为什么需要它：``faithfulness_check.py --rescore`` 的候选条件是
``faith_status='suspect'``；而 save_summary 后按 Q70 语义把 faith 重置为
``''``（待检）。空状态既不是 suspect，也不在 --rescore 集合里，于是
「待重判 suspect 0 条」——新摘要不会被检。

主流程 ``pick()`` 用 ``order by random()`` 抽样，无法定向。这里直接复用
现码三件套：core.evidence.build_pack → faithfulness_check.check_pack →
faithfulness_check.write_verdict，只限定 uid 集合，不改任何口径。

用法：python scripts/rejudge_ocrfix5.py [--apply]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.faithfulness_check as fc  # noqa: E402
from core.evidence import build_pack  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

UIDS = [
    "douyin:7206106336805899531",
    "douyin:7218509829487267109",
    "douyin:7498671615400480051",
    "douyin:7493017684288818432",
    "douyin:7548669890186726691",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    fc.ensure_columns(conn)
    suspect = unknown = 0
    for index, uid in enumerate(UIDS, 1):
        row = conn.execute(
            "select s.summary, s.faith_status, i.title from summaries s"
            " join items i using(uid) where s.uid=?", (uid,)
        ).fetchone()
        if not row:
            print(f"  !! {uid} 无摘要行，跳过")
            continue
        pack = build_pack(conn, uid)
        if pack is None:
            print(f"  ? [{index}] {uid} 证据包缺失")
            unknown += 1
            continue
        status, note = fc.check_pack(pack, row["summary"] or "")
        print(f"  {uid} [{row['faith_status']!r}] → {status}  {note[:80]}")
        if status == "unknown":
            unknown += 1
            continue
        if status == "suspect":
            suspect += 1
        if args.apply:
            fc.write_verdict(conn, uid, status, note,
                             evidence=(f"{fc.PROMPT_VERSION}|{note.split('证据=', 1)[-1]}"
                                       if "证据=" in note else f"{fc.PROMPT_VERSION}|"))
            conn.commit()
    conn.close()
    print(f"\n{'写库完成' if args.apply else 'dry-run 未写库'}：ok {len(UIDS)-suspect-unknown}"
          f"，suspect {suspect}，未判定 {unknown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
