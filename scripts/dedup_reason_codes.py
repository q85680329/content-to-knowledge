"""清洗 items.reason_codes 里的重复码（2026-12-10）。

根因已修（core/human_decide.override_decision 去重保序）：此前
`tuple(over.reason_codes) + (R_HUMAN_DECIDED,)` 在裁定记录本身就含
HUMAN_DECIDED 时会拼出两份。实测 9 条，全是人工条目被重算过一次的。

本脚本只把存量清干净，层态/状态不动。
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config/state/catalog.sqlite3"


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    fixed = 0
    for r in conn.execute(
            "select uid, native_id, reason_codes from items "
            "where reason_codes not in ('', '[]')"):
        try:
            codes = json.loads(r["reason_codes"])
        except ValueError:
            continue
        uniq = list(dict.fromkeys(codes))
        if uniq == codes:
            continue
        fixed += 1
        print(f"  {r['native_id']}  {codes} → {uniq}")
        if apply:
            conn.execute("update items set reason_codes=? where uid=?",
                         (json.dumps(uniq, ensure_ascii=False), r["uid"]))
    print(f"\n需清洗 {fixed} 条")
    if apply:
        conn.commit()
        print("已写库")
    else:
        print("（dry-run；加 --apply 写库）")


if __name__ == "__main__":
    main()
