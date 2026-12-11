"""NO_EVIDENCE 漏判条目改判定进主卷（2026-12-08）。

背景：805 条 review/hold 的 reason_codes 仍是 NO_EVIDENCE，但其中 97 条证据
其实已齐——分两种成因：
  ① 判定过期（17 条）：原始字 ≥200 或 OCR ≥100，说明转录/摘要后来成功了，
     但判定层从未重算。A 类重评筛的是 LEGACY 原因码，NO_EVIDENCE 不在名单，
     所以这批全被漏掉。
  ② 口径分叉（80 条）：口播短（30~130 字），决策层 RAW_MIN_BODY_CHARS=200
     卡住，卷层 MIN_SPEECH_CHARS=40 却认为有证据。两套门槛不一致，短口播
     教学（开嗓/mesh组网/混音技巧）被误判。

白名单来自 scripts/build_noevidence_whitelist.py，固化在
config/state/noevidence-whitelist.json（97 uid，硬门槛：摘要ok+faith ok+
无人工结论）。脚本只读白名单，不重算信号，防口径漂移。

只改 decision_layer/status + reason_codes + decided_at；
keep_status / keep_score / keep_reason / bucket / policy_version 一律不动。

用法：
  python scripts/reclassify_noevidence.py                    # dry-run
  python scripts/reclassify_noevidence.py --apply --confirm-ne
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import store  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
WHITELIST = ROOT / "config" / "state" / "noevidence-whitelist.json"
EXPECTED = 97


def build_plan(conn: sqlite3.Connection) -> tuple[list[dict], list[str]]:
    uids = json.loads(WHITELIST.read_text(encoding="utf-8"))
    if len(uids) != EXPECTED:
        raise SystemExit(f"✗ 白名单 {len(uids)} 条，预期 {EXPECTED} 条——拒绝写库")

    reviews = {r["uid"] for r in conn.execute(
        "select uid from decision_reviews where verdict != ''")}
    plan, skipped = [], []
    for uid in uids:
        r = conn.execute("select * from items where uid=?", (uid,)).fetchone()
        if not r:
            skipped.append(f"{uid} 跳过：库中不存在")
            continue
        why = []
        if r["uid"] in reviews:
            why.append("已有人工复核结论")
        if "NO_EVIDENCE" not in (r["reason_codes"] or ""):
            why.append("reason 已不含 NO_EVIDENCE")
        if not (r["decision_layer"] == "review" and r["decision_status"] == "hold"):
            why.append(f"非 review/hold（{r['decision_layer']}/{r['decision_status']}）")
        if r["gone_at"]:
            why.append("已取消收藏")
        if why:
            skipped.append(f"{r['native_id'][-12:]} 跳过：{','.join(why)}")
            continue
        plan.append(dict(r))
    return plan, skipped


def print_plan(plan: list[dict], skipped: list[str]) -> None:
    print("\n=== 改判 core/keep 进主卷")
    for r in plan:
        print(f"   {r['native_id'][-12:]}  review/hold → core/keep  "
              f"{(r['title'] or '')[:44]}")
    print(f"\n合计 {len(plan)} 条")
    if skipped:
        print("\n=== 跳过")
        for s in skipped:
            print("  " + s)


def apply_plan(conn: sqlite3.Connection, plan: list[dict]) -> int:
    codes = json.dumps([dp.R_KNOWLEDGE_PRESENT], ensure_ascii=False)
    n = 0
    for r in plan:
        conn.execute(
            "update items set decision_layer='core', decision_status='keep',"
            " reason_codes=?, decided_at=datetime('now') where uid=?",
            (codes, r["uid"]),
        )
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-ne", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    plan, skipped = build_plan(conn)
    print_plan(plan, skipped)

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-ne 写入）")
        conn.close()
        return 0
    if not args.confirm_ne:
        print("✗ 写库需同时给 --apply 与 --confirm-ne")
        conn.close()
        return 2
    if len(plan) != EXPECTED:
        print(f"✗ 预期 {EXPECTED} 条，实际 {len(plan)} 条——拒绝写库，先查差异")
        conn.close()
        return 3

    bak = Path("backups") / (
        f"catalog.sqlite3.bak-noevidence-{time.strftime('%Y%m%d-%H%M%S')}")
    store.backup_database(DB, bak)
    print(f"\n✓ WAL 安全备份：{bak}")

    n = apply_plan(conn, plan)
    conn.commit()
    conn.close()
    print(f"✓ 已写库：{n} 条 review/hold → core/keep")
    print("✓ 回滚：用上述备份恢复，再按 build_briefing/build_kb/topic_grow/"
          "build_preview 顺序重建卷")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
