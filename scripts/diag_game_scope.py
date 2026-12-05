#!/usr/bin/env python
"""诊断：找出所有 game 领域的保留条目，区分「游戏实况/攻略」与「游戏硬件/外设」。

只读，不改库。输出到 stdout。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

from plan_structure import classify  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def main() -> None:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, native_id, title, author, seq, media_kind, ocr_text, keep_status "
        "from items"
    ).fetchall()
    conn.close()

    games = []
    for r in rows:
        title = (r["title"] or "").strip()
        tags = [t for t in title.split() if t.startswith("#")]
        clean = " ".join(t.strip("#") for t in tags) or title
        row = {"tags": tags, "title": title, "desc": title}
        cls = classify(row)
        if "game" in cls["domains"]:
            games.append((r, cls))

    print(f"game 领域命中总数：{len(games)}")
    keep = [g for g in games if (g[0]["keep_status"] or "") in ("keep", "")]
    print(f"其中 keep_status in (keep,''): {len(keep)}")
    drop = [g for g in games if (g[0]["keep_status"] or "") == "drop"]
    print(f"其中 keep_status=drop: {len(drop)}")
    print()
    for r, cls in keep:
        ocr = (r["ocr_text"] or "").replace("\n", " ")[:80]
        print(f"{r['seq']:>5} | {r['media_kind'] or '-':5} | {r['title'][:60]}")
        if ocr:
            print(f"      OCR: {ocr}")
    print()
    print("=== drop 样例（前 20）===")
    for r, cls in drop[:20]:
        print(f"{r['seq']:>5} | {r['title'][:60]}")


if __name__ == "__main__":
    main()
