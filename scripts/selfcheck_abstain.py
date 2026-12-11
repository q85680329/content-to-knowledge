#!/usr/bin/env python
"""「弃权待判断」只读自检：把 review/hold 的条目按「要不要人逐条选」分层。

背景（2026-12-08 用户反馈）：预览页里 30 弃权待判断有 13 卷、1449 条，
每条都挂着「请你自己看」，用户要做的选择太多。但实测这些条目里绝大多数
不是「内容有争议」，而是**历史判定状态**没重评（LEGACY_DROP_PRE_EVIDENCE /
UNEXPLAINED_LEGACY_DROP / LLM_UNAVAILABLE / UNSCORED），或者是**没有正文的
纯目录条目**——后者根本没有内容可判断。

本脚本不写库、不改卷、不投递，只输出分层报告，用来回答「先进行自检」：
  A 历史状态未重评（证据其实已齐）  → 建议重跑判定，不该占用人工
  B 仅目录条目（无口播、无摘要、无画面文字干货）→ 无需人工，卷里已收敛
  C 真灰区（有正文但判定冲突 / faith 存疑 / 知识信号矛盾）→ 才需要人工

产物：output/abstain-selfcheck.json（给 build_preview 内嵌摘要）
      output/abstain-selfcheck-YYYYMMDD.md（给人看的逐层清单）
"""
from __future__ import annotations

import html
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402
from core.evidence import (  # noqa: E402  R36 单源判据 + 单源阈值
    has_verifiable_body, MIN_SPEECH_CHARS, MIN_OCR_EVIDENCE,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_JSON = ROOT / "output" / "abstain-selfcheck.json"

# 这四类原因码说的是「当时判不了」，不是「内容有问题」。
# 证据补齐后应该由流水线重评，不该让用户逐条拍板。
LEGACY_REASONS = {
    "LEGACY_DROP_PRE_EVIDENCE",
    "UNEXPLAINED_LEGACY_DROP",
    "LLM_UNAVAILABLE",
    "UNSCORED",
    "REFUSAL_ABSTAIN",
}
SPEECH_MIN = MIN_SPEECH_CHARS   # 与 build_kb / evidence 同源，不另写数字
OCR_GUIDE_MIN = MIN_OCR_EVIDENCE


CONSOLE_HTML = ROOT / "docs" / "kb-preview" / "console.html"


def sync_console_banner(s: dict) -> None:
    """把自检结论内嵌进裁定页，而不是靠 fetch。

    18737 独立服务只路由 / 与 /console.html，18888 把预览挂在 /preview/ 下，
    file:// 又没有同源 XHR —— 三种打开方式的相对路径都不一样，fetch 必然
    在至少两种下 404。用占位符整段替换，任何方式都能看到结论。
    """
    try:
        t = CONSOLE_HTML.read_text(encoding="utf-8")
    except OSError:
        return
    begin, end = "<!-- ABSTAIN:BEGIN", "<!-- ABSTAIN:END -->"
    i, j = t.find(begin), t.find(end)
    if i < 0 or j < 0 or j <= i:
        return
    start = t.find("\n", i) + 1
    block = (
        f'  <div class="selfcheck">⚑ 弃权待判断自检'
        f'（{html.escape(s["generated_at"])}，只读、未改库）：'
        f'共 <b>{s["total"]}</b> 条，其中历史判定未重评 '
        f'<b>{s["A_history_recheck"]}</b> 条、无有效正文的目录条目 '
        f'<b>{s["B_index_only"]}</b> 条——这两类不需要你逐条选；'
        f'真正需要人工的只有 <b>{s["C_needs_human"]}</b> 条。'
        '分层明细见 output/abstain-selfcheck-*.md。</div>\n')
    CONSOLE_HTML.write_text(t[:start] + block + t[j:], encoding="utf-8")


def _reasons(raw: str) -> set[str]:
    try:
        return set(json.loads(raw or "[]"))
    except (json.JSONDecodeError, TypeError):
        return set()


def classify(row: sqlite3.Row) -> tuple[str, str]:
    """返回 (层级, 一句话理由)。纯规则，不调模型。"""
    speech = effective_chars(strip_boilerplate(
        (row["polished"] or row["text"] or ""))[0])
    # R36：与 build_kb 共用单源判据（L1 原文有效字），不再拿导读字数判证据
    has_body = has_verifiable_body(speech, row["ocr_text"] or "")
    summary_ok = (row["sstatus"] == "ok" and bool((row["summary"] or "").strip()))
    faith = row["faith_status"] or ""
    reasons = _reasons(row["reason_codes"] or "")
    legacy = reasons & LEGACY_REASONS

    if not has_body and not summary_ok:
        return "B", "无有效口播、无摘要、画面文字也不足以还原内容（仅目录条目）"
    if legacy and has_body and summary_ok and faith in ("ok", ""):
        return "A", "当时判不了（" + "、".join(sorted(legacy)) + "），现证据已齐，建议重评"
    if faith == "suspect":
        return "C", "已有正文与摘要，但忠实度判存疑，需要人看一眼"
    if has_body and summary_ok and faith == "ok":
        return "C", "证据齐全且判过 ok，但仍停在弃权层，需确认是否为误弃"
    return "C", "证据不足或状态不一致，需人工确认"


def main() -> int:
    con = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select i.uid, i.native_id, i.title, i.reason_codes, i.keep_score,"
        " i.transcript_status, i.ocr_text, i.media_kind,"
        " coalesce(t.text,'') text, coalesce(t.polished,'') polished,"
        " coalesce(s.status,'') sstatus, coalesce(s.summary,'') summary,"
        " coalesce(s.faith_status,'') faith_status"
        " from items i"
        " left join transcripts t on t.uid=i.uid"
        " left join summaries s on s.uid=i.uid"
        " where i.decision_layer='review' and i.decision_status='hold'"
    ).fetchall()
    con.close()

    buckets: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    why = Counter()
    for r in rows:
        k, reason = classify(r)
        buckets[k].append({
            "uid": r["uid"], "native_id": r["native_id"],
            "title": (r["title"] or "")[:70], "reason": reason,
        })
        why[(k, reason)] += 1

    total = len(rows)
    summary = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "total": total,
        "A_history_recheck": len(buckets["A"]),
        "B_index_only": len(buckets["B"]),
        "C_needs_human": len(buckets["C"]),
        "note": "只读规则分层，未写库、未改卷、未投递；A 类建议重跑判定，C 类才需人工",
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"summary": summary, "buckets": buckets},
                         ensure_ascii=False, indent=2)
    OUT_JSON.write_text(payload, encoding="utf-8")
    # 同一份结论放到预览站根，docs/kb-preview/console.html 用 fetch 读它
    # （18737 服务根目录就是 docs/kb-preview，output/ 不在其下）。
    preview_json = ROOT / "docs" / "kb-preview" / "abstain.json"
    preview_json.write_text(payload, encoding="utf-8")
    sync_console_banner(summary)

    md = [
        "# 弃权待判断 · 只读自检（不写库）", "",
        f"生成于 {summary['generated_at']}　｜　review/hold 共 **{total}** 条", "",
        "> 本报告只做规则分层，不改写任何判定、不重建卷、不投递。",
        "> 「减少人工选择」靠的是把「不是内容争议」的条目识别出来，不是替你拍板。", "",
        "| 层级 | 条数 | 含义 | 该谁处理 |", "|---|---|---|---|",
        f"| A | {len(buckets['A'])} | 历史判定未重评，证据其实已齐 | 流水线重评，不该让人逐条选 |",
        f"| B | {len(buckets['B'])} | 无正文的纯目录条目 | 无需人工，卷里已只留标题与画面文字 |",
        f"| C | {len(buckets['C'])} | 真灰区（判定冲突 / faith 存疑） | **只有这层需要人工** |", "",
        "## 分层理由分布", "",
    ]
    for (k, reason), n in why.most_common():
        md.append(f"- **{k}** ×{n}：{reason}")
    md += ["", "## C 层（需人工）清单", ""]
    for it in buckets["C"]:
        md.append(f"- `{it['native_id']}` {it['title']} — {it['reason']}")
    md += ["", "## 结论 / 建议", "",
           f"- 逐条人工选择量可由 **{total}** 收敛到 **{len(buckets['C'])}** 条。",
           "- A 类可通过重跑价值判定（不是本脚本的职责，需显存与写库确认）自动收敛；",
           "  在重跑之前它们仍留在弃权卷，只是**不需要你先看**。",
           "- B 类卷内呈现已由 build_kb R35 收敛为「仅标题 + 画面文字」，",
           "  不会再挂摘要/要点/问句。", ""]
    out_md = ROOT / "output" / f"abstain-selfcheck-{datetime.now():%Y%m%d}.md"
    out_md.write_text("\n".join(md), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n报告 → {out_md}")
    print(f"JSON → {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
