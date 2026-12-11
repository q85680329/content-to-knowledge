#!/usr/bin/env python
"""把可考证的人工/已拍板改判登记进 `human_decisions`（默认 dry-run）。

动机（2026-12-08 实测）：`shadow_decision --apply` 整列覆盖 5 个判定列，而人工
拍板只留在了 `items` 与 `keep_reason` 文本里。全库重跑一次，A 类 554 条放行就会
被「历史 drop→送复核」打回弃权卷，16 条「手机复核丢弃」会重新回到卷内。
登记之后，判定链路用 `core.human_decide.load_overrides()` 覆盖，重跑不再动人。

三个来源，全部可考证，不猜：

  1. `config/state/decision-log.jsonl`  —— OCR 三桶改判（63 条，含 from/to）
  2. `items`：`decided_at` 为 2026-12-08 的批量改判（A 类 547、吉他谱 19、
     crossval 21、97 条、OCR 三桶…全部对应用户当天的拍板）
  3. `items`：`keep_reason` 含「手机复核」—— 面板上人工丢弃，优先于算法

优先级 3 > 1 > 2（同一条只登记一次，取优先级最高的说法）。

用法：
    python scripts/register_human_decisions.py                 # 预览
    python scripts/register_human_decisions.py --apply --confirm-human
    python scripts/register_human_decisions.py --apply --confirm-human --no-items
        # 只登记不写 items（等同 applied=0，等下次 apply_pending）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import human_decide as hd  # noqa: E402
from core.decision_policy import LAYER_EXCLUDED  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
DECISION_LOG = ROOT / "config" / "state" / "decision-log.jsonl"
BASELINE_DAY = "2026-12-08"

NOTE_LOG = "OCR三桶改判（12-08 拍板）"
NOTE_HUMAN = "面板人工丢弃"
NOTE_BASE = "12-08 批量改判（已拍板基线）"
_PRIORITY = {NOTE_HUMAN: 3, NOTE_LOG: 2, NOTE_BASE: 1}


def collect(conn: sqlite3.Connection) -> dict[str, dict]:
    """uid → {layer, codes, note}，按优先级去重。"""
    picked: dict[str, dict] = {}

    def put(uid: str, layer: str, codes, note: str) -> None:
        old = picked.get(uid)
        if old and _PRIORITY[old["note"]] >= _PRIORITY[note]:
            return
        picked[uid] = {"layer": layer, "codes": list(codes), "note": note}

    # 2. 12-08 批量改判（先放低优先级，后面会覆盖）
    for row in conn.execute(
        "select uid, decision_layer, reason_codes from items"
        " where decided_at like ? and decision_layer != ''",
        (BASELINE_DAY + "%",),
    ):
        try:
            codes = json.loads(row[2] or "[]")
        except (ValueError, TypeError):
            codes = []
        put(row[0], row[1], codes, NOTE_BASE)

    # 1. 决策日志（有 from/to，最可信的脚本改判）
    if DECISION_LOG.exists():
        for line in DECISION_LOG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            uid = str(rec.get("uid") or "")
            layer = str(rec.get("to_layer") or "")
            if not uid or not layer:
                continue
            try:
                codes = json.loads(rec.get("to_reason") or "[]")
            except (ValueError, TypeError):
                codes = []
            put(uid, layer, codes, NOTE_LOG)

    # 3. 面板人工丢弃（最高优先级）
    for row in conn.execute(
        "select uid, decision_layer, reason_codes from items"
        " where keep_reason like '%手机复核%'"
    ):
        put(row[0], LAYER_EXCLUDED, ["HUMAN_EXCLUDED"], NOTE_HUMAN)

    return picked


def main() -> int:
    ap = argparse.ArgumentParser(description="登记人工/已拍板改判（默认 dry-run）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-human", action="store_true",
                    help="与 --apply 同时给出才真正写库")
    ap.add_argument("--no-items", action="store_true",
                    help="只登记不写 items（applied=0，等 apply_pending）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    try:
        picked = collect(conn)
        by_note = Counter(v["note"] for v in picked.values())
        by_layer = Counter(v["layer"] for v in picked.values())
        print(f"待登记 {len(picked)} 条")
        for k, v in by_note.most_common():
            print(f"  来源 {k:<24}{v}")
        for k, v in by_layer.most_common():
            print(f"  目标层 {k:<10}{v}")

        need_items = []
        for uid, v in picked.items():
            row = conn.execute(
                "select coalesce(decision_layer,''), coalesce(decision_status,'')"
                " from items where uid=?", (uid,)
            ).fetchone()
            cur = (row[0], row[1]) if row else ("", "")
            want = (v["layer"], hd._STATUS_OF[v["layer"]])
            if cur != want:
                need_items.append((uid, want, cur, v["note"]))
        print(f"\n登记后需要同步改 items 判定：{len(need_items)} 条")
        for uid, want, cur, note in need_items[:10]:
            print(f"  {uid}  {cur[0] or '(空)'} → {want[0]}   [{note}]")

        if not (args.apply and args.confirm_human):
            print("\n[dry-run] 未写库。加 --apply --confirm-human 执行")
            return 0

        applied = 0
        for uid, v in picked.items():
            row = conn.execute(
                "select coalesce(decision_layer,''), coalesce(decision_status,'')"
                " from items where uid=?", (uid,)
            ).fetchone()
            cur = (row[0], row[1]) if row else ("", "")
            want = (v["layer"], hd.status_for(v["layer"]))
            # 已经一致的登记为 applied=1（无需再写）；不一致的留 applied=0，
            # 交给 apply_pending 真正改 items 并翻状态。
            hd.register(conn, uid, v["layer"], v["codes"], v["note"],
                        applied=(cur == want) and not args.no_items)
            applied += 1
        conn.commit()
        print(f"\n已登记 {applied} 条")

        if args.no_items:
            print("未动 items（--no-items）；下次 apply_pending 生效")
            return 0
        changes = hd.apply_pending(conn, dry_run=False)
        print(f"已同步 items {len(changes)} 条：")
        for uid, layer, old in changes[:20]:
            print(f"  {uid}  {old} → {layer}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
