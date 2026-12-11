"""OCR 图文补摘要后的三桶重判（2026-12-08）。

背景：264 条只有画面文字（无口播）的图文条目，摘要流水线原来只 `join
transcripts`，永远选不到它们 → 摘要为空 → 判定层 NO_EVIDENCE → 进不了
知识库。85 条已补出 OCR 摘要（evidence='画面文字 OCR（图文）'）。

补了摘要 ≠ 都该进主卷。逐条看过 61 条（OCR 有效字 ≥20）后分三桶：

  core_keep  31  真知识：吉他谱/效果器音色/混音压缩参数/文玩排名/店铺
                  清单/绘本/职场话术/调色参数/游戏硬件参数
  asset_keep 21  纯展示：冲锋衣/水洗T/壁纸/桌搭/耳钉/键盘外观/专辑封面
                  ——保留为展示资产（不进主卷），对齐既有「穿搭保留口径」
  excluded    5  游戏：燕云十六声攻略×2 / 战地6 武器配置 / 战地6 帧数优化
                  / 小小梦魇（用户 2026-12-08 拍板「游戏类都不要」）

另 3 条 `overturn_human`：decision_reviews 里人工已裁 overturn_drop（推翻
历史 drop），但 items 的 layer/status 从没跟着改——人工结论未落地。本次
一并修正为 core/keep。

不动的：7 条摘要自述「核心信息在原图/无意义乱码」+ 23 条 OCR 有效字 <20
+ 3 条 legacy 无正文（毛呢/小秘密/心碎小曲），继续留 review/hold 等视频帧
OCR。

口径约束：
- 白名单固化 uid（native_id 后 12 位，全库唯一，脚本断言），不重算信号。
- keep_status / keep_score / keep_reason / bucket / policy_version 一律不动
  （历史生产字段，A17 §2.4）。
- 不写 decision_reviews——那张表的 verdict 是「人工抽样复核结论」，塞自动
  改判进去会让后续脚本把它们当成「已有人工结论」而静默跳过。审计轨迹改
  追加到 config/state/decision-log.jsonl。

用法：
  python scripts/reclassify_ocr_buckets.py                 # dry-run
  python scripts/reclassify_ocr_buckets.py --apply --confirm-ocrb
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
BUCKETS = ROOT / "config" / "state" / "ocr-buckets-20261208.json"
LOG = ROOT / "config" / "state" / "decision-log.jsonl"
SUFFIX_LEN = 12

# 目标「层/状态」与原因码：一条一条对齐 core/decision_policy.py 的常量
TARGETS = {
    "core_keep": (dp.LAYER_CORE, dp.STATUS_KEEP, (dp.R_KNOWLEDGE_PRESENT,)),
    "asset_keep": (dp.LAYER_ASSET, dp.STATUS_KEEP, (dp.R_DISPLAY_ONLY,)),
    "excluded": (dp.LAYER_EXCLUDED, dp.STATUS_DROP, (dp.R_GAME_PLAY_GUIDE,)),
    "overturn_human": (dp.LAYER_CORE, dp.STATUS_KEEP, (dp.R_KNOWLEDGE_PRESENT,)),
}


def resolve(conn: sqlite3.Connection, suffix: str) -> sqlite3.Row:
    """按 native_id 后缀取唯一一条。后缀不唯一或不存在都直接失败。"""
    rows = conn.execute(
        "select * from items where native_id like ?", (f"%{suffix}",)
    ).fetchall()
    if len(rows) != 1:
        raise SystemExit(f"✗ 后缀 {suffix} 命中 {len(rows)} 条，必须恰好 1 条")
    if not rows[0]["native_id"].endswith(suffix):
        raise SystemExit(f"✗ 后缀 {suffix} 匹配到 {rows[0]['native_id']}，非尾部匹配")
    return rows[0]


def build_plan(conn: sqlite3.Connection) -> tuple[list[dict], list[str]]:
    spec = json.loads(BUCKETS.read_text(encoding="utf-8"))
    expected = spec["_counts"]
    plan, skipped = [], []

    for bucket, want in expected.items():
        got = len(spec.get(bucket, []))
        if got != want:
            raise SystemExit(f"✗ {bucket} 白名单 {got} 条，声明 {want} 条——拒绝写库")

    seen: dict[str, str] = {}
    for bucket in TARGETS:
        for suffix in spec.get(bucket, []):
            if suffix in seen:
                raise SystemExit(f"✗ {suffix} 同时出现在 {seen[suffix]} 与 {bucket}")
            seen[suffix] = bucket

            r = resolve(conn, suffix)
            layer, status, codes = TARGETS[bucket]
            why = []
            if r["gone_at"]:
                why.append("已取消收藏")
            if r["decision_layer"] == layer and r["decision_status"] == status:
                why.append(f"已是目标态 {layer}/{status}")
            # 人工 overturn 组必须真有 overturn_drop 记录，否则不该动
            if bucket == "overturn_human":
                rv = conn.execute(
                    "select verdict from decision_reviews where uid=?", (r["uid"],)
                ).fetchone()
                if not rv or (rv["verdict"] or "") != "overturn_drop":
                    why.append("decision_reviews 无 overturn_drop，人工依据缺失")
            else:
                # 其余组不许覆盖已有人工结论（尊重人工优先）
                rv = conn.execute(
                    "select verdict from decision_reviews"
                    " where uid=? and coalesce(verdict,'')!=''", (r["uid"],)
                ).fetchone()
                if rv:
                    why.append(f"已有人工结论 {rv['verdict']}")
            if why:
                skipped.append(f"{suffix} [{bucket}] 跳过：{'，'.join(why)}")
                continue

            plan.append({
                "uid": r["uid"],
                "suffix": suffix,
                "title": r["title"] or "",
                "bucket": bucket,
                "from": (r["decision_layer"], r["decision_status"],
                         r["reason_codes"] or ""),
                "to": (layer, status, json.dumps(list(codes), ensure_ascii=False)),
            })
    return plan, skipped


def print_plan(plan: list[dict], skipped: list[str]) -> None:
    order = ["core_keep", "overturn_human", "asset_keep", "excluded"]
    label = {
        "core_keep": "core/keep   主卷知识",
        "overturn_human": "core/keep   人工翻案落地",
        "asset_keep": "asset/keep  展示资产（不进主卷）",
        "excluded": "excluded/drop 排除",
    }
    for b in order:
        rows = [p for p in plan if p["bucket"] == b]
        if not rows:
            continue
        print(f"\n=== {label[b]}：{len(rows)} 条")
        for p in rows:
            print(f"   {p['suffix']}  {p['from'][0]}/{p['from'][1]} → "
                  f"{p['to'][0]}/{p['to'][1]}  {p['title'][:40]}")
    print(f"\n合计 {len(plan)} 条")
    if skipped:
        print("\n=== 跳过")
        for s in skipped:
            print("  " + s)


def write_log(plan: list[dict]) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    with LOG.open("a", encoding="utf-8") as f:
        for p in plan:
            f.write(json.dumps({
                "at": ts,
                "script": "reclassify_ocr_buckets",
                "uid": p["uid"],
                "title": p["title"][:80],
                "bucket": p["bucket"],
                "from_layer": p["from"][0],
                "from_status": p["from"][1],
                "from_reason": p["from"][2],
                "to_layer": p["to"][0],
                "to_status": p["to"][1],
                "to_reason": p["to"][2],
            }, ensure_ascii=False) + "\n")


def apply_plan(conn: sqlite3.Connection, plan: list[dict]) -> int:
    n = 0
    for p in plan:
        cur = conn.execute(
            "update items set decision_layer=?, decision_status=?,"
            " reason_codes=?, decided_at=datetime('now')"
            " where uid=? and decision_layer=? and decision_status=?",
            (p["to"][0], p["to"][1], p["to"][2], p["uid"],
             p["from"][0], p["from"][1]),
        )
        if cur.rowcount != 1:
            raise SystemExit(f"✗ {p['uid']} 更新影响 {cur.rowcount} 行，已中止（事务未提交）")
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="OCR 图文三桶重判")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-ocrb", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    plan, skipped = build_plan(conn)
    print_plan(plan, skipped)

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-ocrb 写入）")
        conn.close()
        return 0
    if not args.confirm_ocrb:
        print("✗ 写库需同时给 --apply 与 --confirm-ocrb")
        conn.close()
        return 2
    expected_total = sum(json.loads(BUCKETS.read_text(encoding="utf-8"))["_counts"].values())
    if len(plan) != expected_total:
        print(f"✗ 预期 {expected_total} 条可改，实际 {len(plan)} 条——先查跳过原因")
        conn.close()
        return 3

    bak = ROOT / "backups" / (
        f"catalog.sqlite3.bak-ocrb-{time.strftime('%Y%m%d-%H%M%S')}")
    store.backup_database(DB, bak)
    print(f"\n✓ WAL 安全备份：{bak.name}")

    n = apply_plan(conn, plan)
    conn.commit()
    write_log(plan)
    conn.close()
    print(f"✓ 已写库：{n} 条；审计轨迹追加到 {LOG.relative_to(ROOT)}")
    print("✓ 回滚：用上述备份恢复，再按 build_briefing/build_kb/topic_grow/"
          "build_preview 顺序重建卷")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
