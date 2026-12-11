"""处置 44 条 needs_rewrite：按性质分流，不做无效重写。

背景（2026-12-07）：MAX_REWRITE=1，重写一次仍 suspect 就转人工，44 条卡死。
但逐条查下来，它们是四类完全不同的东西，ed「一律再重写一次」是错的：

A 无有效口播（26）    正文剔除幻觉句后 < 40 字，**没有素材可写**。
                      再重写 10 次也只能从标题编 → 不是重写能解决的。
                      处置：清 needs_rewrite，faith 保持 suspect 并写明
                      「已知限制：正文无有效口播，摘要仅据标题推测」；
                      其中 3 条在 core/keep（主卷=投递卷）→ 降级 review/hold。
B 实体错误（6）        有正文、判据明确（LoRA 写成 LULA、宣武引擎写成虚幻5…）
                      处置：attempts 归零，重写一轮（faith_note 会作为纠偏指令进 prompt）
C 不进卷（3 asset）    用户看不到，重写白烧 GPU → 清 needs_rewrite
D 状态不一致（1）      faith 已 ok 但 needs_rewrite 还挂着 → 清标记

用法：
  python scripts/resolve_rewrites.py            # dry-run
  python scripts/resolve_rewrites.py --apply --confirm-resolve
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import store  # noqa: E402
from core import decision_policy as dp  # noqa: E402
from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402

DB = Path("config/state/catalog.sqlite3")
NO_SPEECH_MIN = 40


def classify(note: str, text: str, attempts: int) -> str:
    if not (note or "").strip():
        return "D"
    if "正文无有效口播" in note:
        return "A"
    if any(k in note for k in ("fabricated_entity", "distortion", "unsupported_detail")):
        # 已经用满重写配额仍犯 → 不能再重置 attempts，否则无限循环烧 GPU。
        # 生成侧的「模型先验注入」重写解决不了（实测 minimaxh3 那条：
        # 正文讲 ComfyUI 工作流，模型补了 Baobola/Sbulala、Int8/BF16 等
        # 口播与画面都没有的名词，重写一次仍然编），只能如实标注转人工。
        return "F" if attempts >= store.MAX_REWRITE else "B"
    if "title_conflict" in note:
        # 数字冲突规则已于 2026-12-07 收紧（只认前缀截断），这些是旧口径留下的误报
        return "E"
    return "B"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-resolve", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """select s.uid, i.title, s.faith_note, s.faith_status, s.rewrite_attempts,
                  i.decision_layer, i.decision_status, i.reason_codes, t.text
           from summaries s join items i on i.uid = s.uid
           left join transcripts t on t.uid = s.uid
           where s.needs_rewrite = 1"""
    ).fetchall()

    plan: dict[str, list] = {}
    for r in rows:
        kind = classify(r["faith_note"] or "", r["text"] or "",
                        int(r["rewrite_attempts"] or 0))
        # asset/excluded 不进卷 → 不重写
        if (r["decision_layer"] or "") in ("asset", "excluded"):
            kind = "C"
        plan.setdefault(kind, []).append(r)

    titles = {
        "A": "无有效口播（清标记+降级）",
        "B": "实体错误（重置 attempts 待重写）",
        "C": "不进卷 asset（清标记）",
        "D": "状态不一致（清标记）",
        "E": "旧数字冲突误报（清标记）",
        "F": "重写配额已用尽仍存疑（标转人工）",
    }
    for k in ("A", "B", "C", "D", "E", "F"):
        items = plan.get(k, [])
        print(f"\n=== {k} {titles[k]}：{len(items)} 条")
        for r in items:
            clean, _ = strip_boilerplate(r["text"] or "")
            e = effective_chars(clean)
            tag = f"{r['decision_layer']}/{r['decision_status']}"
            extra = f" 有效口播{e}字" if k == "A" else ""
            print(f"   {tag:14} {r['title'][:36] if r['title'] else ''}{extra}")

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-resolve 写入）")
        return 0
    if not args.confirm_resolve:
        print("✗ 写库需要同时给 --apply 与 --confirm-resolve")
        return 2

    bak = Path("backups") / f"catalog.sqlite3.bak-resolve-{time.strftime('%Y%m%d-%H%M%S')}"
    store.backup_database(DB, bak)
    print(f"\n✓ 备份 {bak}")

    n_clear = n_reset = n_demote = n_review = 0
    for r in plan.get("A", []):
        clean, _ = strip_boilerplate(r["text"] or "")
        e = effective_chars(clean)
        note = (f"p4-2026-12-07｜已知限制：正文无有效口播（剔除 ASR 幻觉句后仅 {e} 字，"
                f"阈值 {NO_SPEECH_MIN}），摘要只能据标题推测，不可核验"
                f"｜证据=标题+话题+画面文字")
        conn.execute(
            "update summaries set needs_rewrite=0, rewrite_attempts=?, faith_status='suspect', "
            "faith_note=? where uid=?",
            (r["rewrite_attempts"], note, r["uid"]),
        )
        n_clear += 1
        if r["decision_layer"] == "core" and r["decision_status"] == "keep":
            # items 没有 decision_note 列，分流原因写在 reason_codes（JSON 数组）。
            # 保留原有 codes 并追加原因。两条硬约束（自检 Q5/Q6 守）：
            #   ① policy_version 只能写 decision_policy.POLICY_VERSION——
            #      库里出现第二个值就等于「有套未登记的策略在改数据」；
            #   ② reason_codes 只能用已登记的码，不许现编。
            # 语义上这次降级本就是 A17 该做的判定（RAW_MIN_BODY_CHARS 口径下
            # 「没有可核验的正文」），只是当初分类器给了 keep —— 所以用
            # A17 的版本号是纠正，不是伪造来源。
            codes = []
            try:
                codes = list(json.loads(r["reason_codes"] or "[]"))
            except (ValueError, TypeError):
                codes = []
            if dp.R_NO_EVIDENCE not in codes:
                codes.append(dp.R_NO_EVIDENCE)
            conn.execute(
                "update items set decision_layer='review', decision_status='hold', "
                "reason_codes=?, policy_version=?, decided_at=datetime('now') where uid=?",
                (json.dumps(codes, ensure_ascii=False), dp.POLICY_VERSION, r["uid"]),
            )
            n_demote += 1

    for k in ("C", "D", "E"):
        for r in plan.get(k, []):
            conn.execute(
                "update summaries set needs_rewrite=0 where uid=?", (r["uid"],)
            )
            n_clear += 1

    for r in plan.get("F", []):
        # 如实标注：不假装干净，也不让它在队列里空转。
        # 卷里会显示「摘要待核」提示，读者知道要核对。
        note = (r["faith_note"] or "").strip()
        tag = "｜已重写 1 次仍存疑，建议人工核对后再引用"
        if tag not in note:
            note += tag
        conn.execute(
            "update summaries set needs_rewrite=0, faith_note=? where uid=?",
            (note, r["uid"]),
        )
        n_review += 1

    for r in plan.get("B", []):
        conn.execute(
            "update summaries set rewrite_attempts=0, needs_rewrite=1 where uid=?",
            (r["uid"],),
        )
        n_reset += 1

    conn.commit()
    print(f"清标记 {n_clear}｜重置待重写 {n_reset}｜降级到弃权卷 {n_demote}"
          f"｜标转人工 {n_review}")
    print("剩余 needs_rewrite:", conn.execute(
        "select count(*) from summaries where needs_rewrite=1").fetchone()[0])
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
