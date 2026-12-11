"""只读预警：列出「口播弱、OCR 强」的进卷条目，供人工核对摘要是否漏掉画面核心知识。

背景（2026-12-10，output/coverage-blindspot-audit-20261210.md）：
    summarize_batch.pick_rows 的证据选择是「有口播就用口播，没口播才用 OCR」
    (item["text"] = speech if speech else ocr)，忠实度 p4 只查编造、不查遗漏。
    当口播是歌词/无关独白、核心知识全在 OCR 里时，摘要会忠实于口播却漏掉核心价值。
    这是有限规模的设计盲点；通用修复（方案 B）风险高，故先做只读预警，
    每轮守护或人工可跑本脚本拿到候选清单，人工看完整 OCR 后再决定是否定向处理。

本脚本严格只读：
    - 不写库、不改任何代码/口径/层态、不重建、不投递。
    - 证据字口径复用现码 forms.speech_evidence_chars() / evidence.ocr_evidence_chars()。
    - prompt_hash 含 -ocrfix 的条目是已定向修过的，标为 [已修]。

用法：
    python scripts/audit_ocr_coverage.py            # 打印候选
    python scripts/audit_ocr_coverage.py --report   # 同时写 output/coverage-watchlist-<date>.md

判据（与 coverage-blindspot-audit-20261210.md 一致）：
    进卷层(core/keep + review/hold + asset/keep)中，口播有效字 >= 40，
    且 OCR 有效字 >= 3*口播 且 >= 100。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import forms, evidence  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 进卷口径：core/keep、review/hold（弃权卷）、asset/keep（领域素材小节）
IN_VOLUME = [("core", "keep"), ("review", "hold"), ("asset", "keep")]
MIN_SPEECH = 40
OCR_RATIO = 3
MIN_OCR = 100


def scan():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    where = " OR ".join(
        f"(i.decision_layer='{a}' AND i.decision_status='{b}')" for a, b in IN_VOLUME
    )
    rows = c.execute(
        f"""SELECT i.uid, i.title, i.decision_layer, i.decision_status, i.media_kind,
                   coalesce(t.polished, t.text, '') speech,
                   coalesce(i.ocr_text, '') ocr,
                   coalesce(s.summary, '') summary,
                   coalesce(s.status, '') sstatus,
                   coalesce(s.faith_status, '') faith,
                   coalesce(s.prompt_hash, '') phash,
                   i.bucket
            FROM items i
            LEFT JOIN transcripts t ON t.uid=i.uid AND t.status='ok'
            LEFT JOIN summaries s ON s.uid=i.uid
            WHERE {where}"""
    ).fetchall()
    out = []
    for r in rows:
        sp = forms.speech_evidence_chars(r["speech"])
        oc = evidence.ocr_evidence_chars(r["ocr"])
        if sp >= MIN_SPEECH and oc >= OCR_RATIO * sp and oc >= MIN_OCR:
            out.append(
                {
                    "uid": r["uid"],
                    "title": r["title"],
                    "layer": f"{r['decision_layer']}/{r['decision_status']}",
                    "media_kind": r["media_kind"],
                    "speech": sp,
                    "ocr": oc,
                    "sstatus": r["sstatus"],
                    "faith": r["faith"],
                    "fixed": "-ocrfix" in r["phash"],
                    "summary": r["summary"],
                    "bucket": r["bucket"],
                }
            )
    c.close()
    out.sort(key=lambda x: -x["ocr"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true", help="写 output 报告")
    ap.add_argument("--min-speech", type=int, default=MIN_SPEECH)
    args = ap.parse_args()

    rows = scan()
    n_fix = sum(1 for r in rows if r["fixed"])
    n_open = len(rows) - n_fix
    print(f"=== OCR 覆盖率预警（只读）===")
    print(f"判据：口播有效字≥{args.min_speech} 且 OCR≥3×口播 且 OCR≥100")
    print(f"命中 {len(rows)} 条（已定向修复 {n_fix} / 待核 {n_open}）")
    for r in rows:
        tag = "已修" if r["fixed"] else "待核"
        print(
            f"  [{tag}] 口播{r['speech']:>4}/OCR{r['ocr']:>5} | {r['layer']:14} | "
            f"{r['uid']} | {r['title'][:34]}"
        )
        print(f"         摘要[{r['sstatus']}]: {(r['summary'] or '(空)')[:70]}")

    if args.report:
        from datetime import datetime
        out = Path(__file__).resolve().parent.parent / "output" / (
            f"ocr-coverage-watch-{datetime.now():%Y%m%d-%H%M}.md"
        )
        lines = [
            "# OCR 覆盖率预警清单（只读，自动产出）",
            "",
            f"> {datetime.now():%Y-%m-%d %H:%M} 生成。判据：口播有效字≥{args.min_speech} 且 OCR≥3×口播 且 OCR≥100，"
            "复用现码 `forms.speech_evidence_chars()` / `evidence.ocr_evidence_chars()`。",
            "> 命中即**候选**——需人工看完整 OCR 才能判断摘要是否跑偏，不自动写库、不改判定。",
            "",
            f"命中 **{len(rows)}** 条（已定向修复 {n_fix} / 待核 {n_open}）。",
            "",
            "| 状态 | uid | 标题 | 层态 | 口播字 | OCR字 | 摘要状态 | 摘要开头 |",
            "|---|---|---|---|---:|---:|---|---|",
        ]
        for r in rows:
            tag = "已修" if r["fixed"] else "**待核**"
            title = r["title"].replace("|", "\\|")
            summ = (r["summary"] or "(空)").replace("|", "\\|")[:50]
            lines.append(
                f"| {tag} | {r['uid']} | {title} | {r['layer']} | {r['speech']} | "
                f"{r['ocr']} | {r['sstatus']} | {summ} |"
            )
        lines += [
            "",
            "## 处置建议",
            "- **待核**条目：人工读完整 OCR（不凭标题），确认摘要是否漏核心。若跑偏，走 "
            "`scripts/resummarize_ocr_coverage.py` 同款一次性定向重摘要（复用现码 OCR_TEMPLATE，通用代码零改）。",
            "- **已修**条目（prompt_hash 含 `-ocrfix`）：本轮已定向处理，留作回归对照，无需再动。",
            "- 通用修复（改 `summarize_batch.pick_rows` 让 OCR 远强时也走 OCR/融合）属方案 B，风险较高，需单独拍板。",
            "",
        ]
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n报告已写：{out}")


if __name__ == "__main__":
    main()
