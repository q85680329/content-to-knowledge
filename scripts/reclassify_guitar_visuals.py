"""图文吉他谱 20 条改判定进主卷（2026-12-08）。

背景：图文本身就是谱面（吉他谱/指板图/和弦图），知识在原图里，OCR 只
照读出元信息头部（曲名/调弦/速度/制谱人）与零散品位数字。判定层仍按
OCR 字数记 NO_EVIDENCE / DISPLAY_ONLY，但证据层 has_verifiable_body()
对 20 条全部为 True——口径分叉。用户 2026-12-08 拍板：20 条改 core/keep
进主卷，谱面符号流保持折叠（ima 会自动 OCR 原图，不丢知识）。

范围严格锁定，防止误伤：
  - media_kind='image'；
  - 标题含 吉他 / 指弹 / 谱（含 和弦谱、指板图等）；
  - 当前 decision 为 review/hold（5 条）或 asset/keep（15 条）；
  - OCR 非空、有原图链接、无人工复核结论、keep_status='keep'、无 gone_at。

  注意：这里**不**用 has_verifiable_body() 做闸门——那正是本次要修的
  「文字少=内容无效」旧判据。图文吉他谱的知识在原图与元信息头部，
  「结婚口琴solo」那条 OCR 568 字但汉字仅 17 个（其余全是品位数字），
  用旧判据恰好把它挡在外面，等于拿错规则筛人。

只改 decision_layer/status + reason_codes + policy_version + decided_at；
生产字段 keep_status / keep_score / keep_reason / bucket / 卷 / ima 一律不动
（A17 文档 §2.4 铁律）。

用法：
  python scripts/reclassify_guitar_visuals.py            # dry-run（默认，零写库）
  python scripts/reclassify_guitar_visuals.py --apply --confirm-guitar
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

# 锁定范围：三条同时满足才算候选
TITLE_KEYWORDS = ("吉他", "指弹", "谱")
FROM_STATES = (("review", "hold"), ("asset", "keep"))
# 「食谱」「菜谱」等非吉他谱：标题含"谱"但 OCR 是游戏/烹饪步骤，不算。
TITLE_EXCLUDE = ("食谱", "菜谱", "配方")


def build_plan(conn: sqlite3.Connection) -> tuple[list[dict], list[str]]:
    rows = conn.execute(
        "select i.* from items i where i.media_kind='image'"
        " and (i.title like '%吉他%' or i.title like '%指弹%' or i.title like '%谱%')"
        " and ((i.decision_layer='review' and i.decision_status='hold')"
        "      or (i.decision_layer='asset' and i.decision_status='keep'))"
    ).fetchall()
    reviews = {r["uid"] for r in conn.execute(
        "select uid from decision_reviews where verdict != ''")}

    plan, skipped = [], []
    for r in rows:
        why = []
        if any(k in (r["title"] or "") for k in TITLE_EXCLUDE):
            why.append("非吉他谱（食谱/菜谱）")
        if not (r["ocr_text"] or "").strip():
            why.append("无 OCR")
        if not (r["image_urls"] or "").strip() or r["image_urls"] == "[]":
            why.append("无原图链接")
        if r["uid"] in reviews:
            why.append("已有人工复核结论")
        if r["keep_status"] != "keep":
            why.append(f"keep_status={r['keep_status']}")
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
        print(f"   {r['native_id']}  {r['decision_layer']}/{r['decision_status']}"
              f" → core/keep  {(r['title'] or '')[:42]}")
    print(f"\n合计 {len(plan)} 条")
    if skipped:
        print("\n=== 跳过（不满足前置校验）")
        for s in skipped:
            print("  " + s)


def apply_plan(conn: sqlite3.Connection, plan: list[dict]) -> int:
    codes = json.dumps([dp.R_KNOWLEDGE_PRESENT], ensure_ascii=False)
    n = 0
    for r in plan:
        conn.execute(
            "update items set decision_layer='core', decision_status='keep',"
            " reason_codes=?, policy_version=?, decided_at=datetime('now')"
            " where uid=? and media_kind='image'",
            (codes, dp.POLICY_VERSION, r["uid"]),
        )
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-guitar", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    plan, skipped = build_plan(conn)
    print_plan(plan, skipped)

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-guitar 写入）")
        conn.close()
        return 0
    if not args.confirm_guitar:
        print("✗ 写库需同时给 --apply 与 --confirm-guitar")
        conn.close()
        return 2
    if len(plan) != 19:
        print(f"✗ 预期 19 条，实际 {len(plan)} 条——拒绝写库，先查差异")
        conn.close()
        return 3

    bak = Path("backups") / (
        f"catalog.sqlite3.bak-guitar-{time.strftime('%Y%m%d-%H%M%S')}")
    store.backup_database(DB, bak)
    print(f"\n✓ WAL 安全备份：{bak}")

    n = apply_plan(conn, plan)
    conn.commit()
    conn.close()
    print(f"✓ 已写库：{n} 条 review/hold 或 asset/keep → core/keep")
    print(f"✓ 回滚：用上述备份恢复，再按 build_briefing/build_kb/topic_grow/"
          f"build_preview 顺序重建卷")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
