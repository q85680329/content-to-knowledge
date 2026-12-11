"""A 类 554 条历史判定重评：按人工复核结论分流后改判定层（2026-12-08）。

背景：A 类 554 条是 review/hold 里「当时判不了、现证据已齐」的条目
（selfcheck_abstain.classify() 单源判据）。用户 2026-12-08 拍板：
  ① 改判定进主卷（有效字 40/20 口径，554 条全进）；
  ② 其中 7 条已在 decision_reviews 有人工结论，尊重人工：
     - 6 条 overturn_drop（改判排除）→ excluded/drop
     - 1 条 confirm（同意弃权）→ 维持 review/hold 不动
  ③ 首投前定死，不投递 ima。

分流结果：547 条 review/hold → core/keep，6 条 → excluded/drop，
1 条维持。生产字段 keep_status / keep_score / keep_reason / bucket / 卷 / ima
一律不动（A17 文档 §2.4 铁律）。

硬约束（自检 Q5/Q6/Q7 守）：
  - policy_version 只能写 decision_policy.POLICY_VERSION，不升版本；
  - reason_codes 只写已登记码：主卷用 KNOWLEDGE_PRESENT，排除用
    GAME_PLAY_GUIDE / PROMO_HARD / DISPLAY_ONLY 等须人工逐条指定，
    本脚本统一用 NO_KNOWLEDGE_SIGNAL 并保留原码可追溯；
  - decision_layer/status 组合合法（core→keep、excluded→drop）。

用法：
  python scripts/reclassify_a_class.py            # dry-run（默认，零写库）
  python scripts/reclassify_a_class.py --apply --confirm-reclassify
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
from scripts.selfcheck_abstain import classify  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 人工结论 → 本次处置
# confirm=同意原 shadow（review/hold），overturn_drop=改判排除
DROP_CODES = {"overturn_drop"}
KEEP_HOLD_CODES = {"confirm"}


def build_plan(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "select i.uid, i.title, i.reason_codes, i.keep_status,"
        " i.decision_layer, i.decision_status,"
        " coalesce(t.text,'') text, coalesce(t.polished,'') polished,"
        " i.ocr_text, coalesce(s.status,'') sstatus,"
        " coalesce(s.summary,'') summary, coalesce(s.faith_status,'') faith_status"
        " from items i"
        " left join transcripts t on t.uid=i.uid"
        " left join summaries s on s.uid=i.uid"
        " where i.decision_layer='review' and i.decision_status='hold'"
    ).fetchall()
    reviews = {r["uid"]: r["verdict"] for r in conn.execute(
        "select uid, verdict from decision_reviews where verdict != ''")}

    plan = {"to_core": [], "to_excluded": [], "keep_hold": []}
    for r in rows:
        if classify(r)[0] != "A":
            continue
        verdict = reviews.get(r["uid"], "")
        if verdict in DROP_CODES:
            plan["to_excluded"].append((r, verdict))
        elif verdict in KEEP_HOLD_CODES:
            plan["keep_hold"].append((r, verdict))
        else:
            plan["to_core"].append((r, verdict))
    return plan


def print_plan(plan: dict) -> None:
    for key, title in (("to_core", "改 core/keep 进主卷"),
                       ("to_excluded", "按人工结论 excluded/drop"),
                       ("keep_hold", "维持 review/hold 不动")):
        items = plan[key]
        print(f"\n=== {title}：{len(items)} 条")
        for r, verdict in items:
            tail = f" [人工={verdict}]" if verdict else ""
            print(f"   {r['uid']}  {(r['title'] or '')[:44]}{tail}")
    print("\n合计：{} 条 A 类（含 {} 条人工结论）".format(
        sum(len(v) for v in plan.values()),
        len(plan["to_excluded"]) + len(plan["keep_hold"])))


def apply_plan(conn: sqlite3.Connection, plan: dict) -> tuple[int, int]:
    """返回 (改 core 数, 改 excluded 数)。"""
    n_core = n_excl = 0
    for r, _ in plan["to_core"]:
        conn.execute(
            "update items set decision_layer='core', decision_status='keep',"
            " reason_codes=?, policy_version=?, decided_at=datetime('now')"
            " where uid=?",
            (json.dumps([dp.R_KNOWLEDGE_PRESENT], ensure_ascii=False),
             dp.POLICY_VERSION, r["uid"]),
        )
        n_core += 1
    for r, _ in plan["to_excluded"]:
        codes = []
        try:
            codes = list(json.loads(r["reason_codes"] or "[]"))
        except (ValueError, TypeError):
            codes = []
        # 保留原码可追溯，追加「无知识信号」说明本次排除依据。
        if dp.R_NO_KNOWLEDGE_SIGNAL not in codes:
            codes.append(dp.R_NO_KNOWLEDGE_SIGNAL)
        conn.execute(
            "update items set decision_layer='excluded', decision_status='drop',"
            " reason_codes=?, policy_version=?, decided_at=datetime('now')"
            " where uid=?",
            (json.dumps(codes, ensure_ascii=False), dp.POLICY_VERSION, r["uid"]),
        )
        n_excl += 1
    return n_core, n_excl


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-reclassify", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    plan = build_plan(conn)
    print_plan(plan)

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-reclassify 写入）")
        conn.close()
        return 0
    if not args.confirm_reclassify:
        print("✗ 写库需同时给 --apply 与 --confirm-reclassify")
        conn.close()
        return 2

    bak = Path("backups") / (
        f"catalog.sqlite3.bak-reclassify-{time.strftime('%Y%m%d-%H%M%S')}")
    store.backup_database(DB, bak)
    print(f"\n✓ WAL 安全备份：{bak}")

    n_core, n_excl = apply_plan(conn, plan)
    conn.commit()
    conn.close()
    print(f"✓ 已写库：core/keep {n_core} 条，excluded/drop {n_excl} 条，"
          f"维持 review/hold {len(plan['keep_hold'])} 条")
    print(f"✓ 回滚：用上述备份恢复，再按 build_briefing/build_kb/topic_grow/"
          f"build_preview 顺序重建卷")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
