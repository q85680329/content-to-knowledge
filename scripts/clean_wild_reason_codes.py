# -*- coding: utf-8 -*-
"""清洗历史人工裁定里的野原因码（2026-12-18 Q6 红灯的根因）。

背景：控制台复核页在 2026-12-12/12-13 登记人工裁定时，写的是野码
`manual_review_drop` / `manual_review_keep`——这两个码不在
`core.decision_policy.REASON_CODES` 里。2026-12-14 修了写入端
（改用 `dp.R_HUMAN_EXCLUDED`），但**存量数据没清**。
2026-12-18 升 `policy_version` 到 a17-form-9 触发全库重判时，
`override_decision` 把野码原样带进 `items.reason_codes` → Q6 亮红（4 条）。

本脚本：
  1. 把 `human_decisions` 里的野码换成同义已知码；
  2. 按同一条判定链重算受影响条目的 `items.reason_codes`；
  3. 打印改动清单。默认 dry-run，加 --apply 才写库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 野码 → 同义已知码（同义关系来自 apply_review_decisions.py 2026-12-14 修 Q6 的注释）
ALIAS = {
    "manual_review_drop": dp.R_HUMAN_EXCLUDED,
    "manual_review_keep": dp.R_HUMAN_DECIDED,
}


def main() -> int:
    ap = argparse.ArgumentParser(description="清洗人工裁定里的野原因码")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    known = set(dp.REASON_CODES)

    dirty_rows = []
    for r in conn.execute("select id, uid, reason_codes, applied, undone, note"
                           " from human_decisions order by id"):
        try:
            codes = json.loads(r["reason_codes"] or "[]")
        except ValueError:
            codes = []
        unk = [c for c in codes if c not in known]
        if unk:
            dirty_rows.append((r, codes, unk))

    print(f"human_decisions 里含未知码的行：{len(dirty_rows)}")
    affected_uids = set()
    for r, codes, unk in dirty_rows:
        print(f"  id={r['id']} uid={r['uid']} codes={codes} applied={r['applied']} "
              f"undone={r['undone']} note={r['note'][:30]}")
        affected_uids.add(r["uid"])

    if not dirty_rows:
        print("无需清洗")
        conn.close()
        return 0

    if not args.apply:
        print("[dry-run] 未写库。加 --apply 执行")
        conn.close()
        return 0

    changed_hd = 0
    for r, codes, unk in dirty_rows:
        fixed = [ALIAS.get(c, c) for c in codes]
        fixed = [c for c in dict.fromkeys(fixed) if c in known]
        conn.execute("update human_decisions set reason_codes=? where id=?",
                     (json.dumps(fixed, ensure_ascii=False), r["id"]))
        changed_hd += 1

    # 受影响条目的 items.reason_codes 重算：与判定链同源
    changed_items = 0
    for uid in sorted(affected_uids):
        row = conn.execute("select uid, reason_codes, decision_layer, decision_status"
                           " from items where uid=?", (uid,)).fetchone()
        if row is None:
            continue
        over = hd.load_overrides(conn).get(uid)
        if over is None:
            continue
        codes = list(dict.fromkeys((*over.reason_codes, dp.R_HUMAN_DECIDED)))
        codes = [c for c in codes if c in known]
        if not codes:
            codes = [dp.R_HUMAN_DECIDED]
        new = json.dumps(codes, ensure_ascii=False)
        if new != (row["reason_codes"] or ""):
            conn.execute("update items set reason_codes=? where uid=?", (new, uid))
            changed_items += 1
            print(f"  items.reason_codes 更新 {uid}: {row['reason_codes']} → {new}")
    conn.commit()
    print(f"已清洗 human_decisions {changed_hd} 行、items.reason_codes {changed_items} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
