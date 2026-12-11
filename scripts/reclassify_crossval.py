"""多信号交叉验证高票条目改判定进主卷（2026-12-08）。

背景：OCR 单一字数判据把「图文本身就是内容」误杀。四路信号交叉后，
三路价值信号（证据/语义/结构）≥3 票且无人工结论的条目，用户拍板改判
core/keep 进主卷。落地范围经两轮弹窗收窄：
  - 29 条高票候选 → 排除 8 条游戏（含 3 条 GAME_PLAY_GUIDE + 漏网的
    王者万象棋阵容攻略）→ 21 条落地。
  - 1 条人工 confirm（混音日记 NS1，同意 asset/keep）尊重人工，排除。
  - 带货/低价值/LLM 异常兜底等「存疑条目」按用户拍板「一起放行」保留。

白名单来自 output/ocr-cross-validation-20261208.json 实时构造，固化在
config/state/crossval21-whitelist.json（21 个 uid）。脚本**只读白名单**，
不重算信号——避免信号口径漂移导致写库范围变化。

只改 decision_layer/status + reason_codes + decided_at；
生产字段 keep_status / keep_score / keep_reason / bucket / policy_version
/ 卷 / ima 一律不动（A17 文档 §2.4 铁律，Q5 要求 policy_version 全库唯一）。

用法：
  python scripts/reclassify_crossval.py                       # dry-run
  python scripts/reclassify_crossval.py --apply --confirm-crossval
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
WHITELIST = ROOT / "config" / "state" / "crossval21-whitelist.json"
EXPECTED = 21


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
        if not (r["ocr_text"] or "").strip():
            why.append("无 OCR")
        # 不用 keep_status 当闸门：它是历史生产字段（A17 §2.4 不动），
        # 全库已有 426 条 core/keep + keep_status=drop 先例；拿它否决
        # 本次改判等于用旧判据筛人（A 类 413/547、吉他谱均踩过）。
        if r["gone_at"]:
            why.append("已取消收藏")
        if not ((r["decision_layer"] == "review" and r["decision_status"] == "hold")
                or (r["decision_layer"] == "asset" and r["decision_status"] == "keep")
                or (r["decision_layer"] == "excluded" and r["decision_status"] == "drop")):
            why.append(f"非预期判定 {r['decision_layer']}/{r['decision_status']}")
        if why:
            skipped.append(f"{r['native_id'][-12:]} 跳过：{','.join(why)}")
            continue
        plan.append(dict(r))
    return plan, skipped


def print_plan(plan: list[dict], skipped: list[str]) -> None:
    print("\n=== 改判 core/keep 进主卷")
    for r in plan:
        print(f"   {r['native_id'][-12:]}  {r['decision_layer']}/{r['decision_status']}"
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
            " reason_codes=?, decided_at=datetime('now') where uid=?",
            (codes, r["uid"]),
        )
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-crossval", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    plan, skipped = build_plan(conn)
    print_plan(plan, skipped)

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-crossval 写入）")
        conn.close()
        return 0
    if not args.confirm_crossval:
        print("✗ 写库需同时给 --apply 与 --confirm-crossval")
        conn.close()
        return 2
    if len(plan) != EXPECTED:
        print(f"✗ 预期 {EXPECTED} 条，实际 {len(plan)} 条——拒绝写库，先查差异")
        conn.close()
        return 3

    bak = Path("backups") / (
        f"catalog.sqlite3.bak-crossval-{time.strftime('%Y%m%d-%H%M%S')}")
    store.backup_database(DB, bak)
    print(f"\n✓ WAL 安全备份：{bak}")

    n = apply_plan(conn, plan)
    conn.commit()
    conn.close()
    print(f"✓ 已写库：{n} 条 → core/keep")
    print(f"✓ 回滚：用上述备份恢复，再按 build_briefing/build_kb/topic_grow/"
          f"build_preview 顺序重建卷")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
