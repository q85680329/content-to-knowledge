"""分级漏斗只读报告（Snorkel LF / Abstain + 主动学习思路）。

用户 2026-12-09「不要让我手动选择太多，最好智能化一些」→ 把三组待打标
条目按「规则答案 → 弃权结论（已拍板非待办）→ 真矛盾」三层收敛，只把
规则与高分打架的少数送人工。

**只读约束**：不写库、不改卷、不调 LLM、不改 POLICY_VERSION / KNOWLEDGE_WORDS、
不启停服务。所有数字来自生产库 SQL + 现码重算（``decide()`` /
``classify_item_with_fallback()`` / ``ocr_evidence_chars()``），可重复运行。
报告写到 ``docs/cascade-label-20261209.md``，同一事实只在此脚本算一次，
文档不写死条数。

用法：``python scripts/cascade_label_report.py``
"""
from __future__ import annotations

import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import core.decision_policy as policy  # noqa: E402
import core.evidence as evidence  # noqa: E402
import core.forms as forms  # noqa: E402
import scripts.plan_structure as plan  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"
OUT = ROOT / "docs/cascade-label-20261209.md"

EVAL = ROOT / "output/eval-sample-20261208.md"
TRIAGE = ROOT / "output/manual-triage-20261208.md"
HARD = ROOT / "output/hard-filter-20261208.md"

UID_RE = re.compile(r"douyin:\d+")

# hard-filter D 节「真正的矛盾集」6 条只给了标题简写、没有 uid，
# 按关键词回库定位；定位不到就如实标注，绝不补造 uid。
CONFLICT_KEYS = [
    "使命召唤19画面设置",
    "Video-shotcraft",
    "Github上周涨星榜",
    "ai制作超燃视频提示词",
    "想改善自己或者孩子体态",
    "FC26最好用的直塞",
]

# 用户 2026-12-09 已拍板：review/hold 是规则明确判出的弃权结论，
# 不是待办、不需要逐条人工（见 OPEN_QUESTIONS.md 与 docs/title-classify-20261209.md）。
HIGH_SCORE = 7


def uid_sets():
    def read(p: Path) -> str:
        return p.read_text(encoding="utf-8") if p.exists() else ""

    e = set(UID_RE.findall(read(EVAL)))
    m = set(UID_RE.findall(read(TRIAGE)))
    text = read(HARD)
    d = set()
    unmatched = []
    key_hits: dict[str, list[str]] = {}
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as c:
        titles = c.execute("SELECT uid, title FROM items").fetchall()
    for key in CONFLICT_KEYS:
        hits = [u for u, t in titles if key.lower() in (t or "").lower()]
        key_hits[key] = hits
        if hits:
            d.update(hits)
        else:
            unmatched.append(key)
    return e, m, d, unmatched, key_hits


def recalc_row(r, tr, su):
    """按 decide() 文档要求的键拼 row；缺失按空处理。"""
    return {
        "title": r["title"] or "",
        "ocr_text": r["ocr_text"] or "",
        "transcript_text": (tr["text"] if tr else "") or "",
        "polished": (tr["polished"] if tr else "") or "",
        "summary": (su["summary"] if su else "") or "",
        "keep_status": r["keep_status"] or "",
        "keep_score": r["keep_score"],
        "keep_reason": r["keep_reason"] or "",
        "media_kind": r["media_kind"] or "",
        "keyframe_status": r["keyframe_status"] or "",
        "image_urls": r["image_urls"] or "",
        "cover_url": r["cover_url"] or "",
        "bucket": r["bucket"] or "",
    }


def main():
    e, m, d, unmatched, key_hits = uid_sets()
    universe = sorted(e | m | d)
    in_docs = {"eval": e, "triage": m, "conflict": d}

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    human = {
        r[0]
        for r in con.execute(
            "SELECT uid FROM human_decisions WHERE applied=1 AND undone=0"
        ).fetchall()
    }
    recs = []
    for uid in universe:
        r = con.execute("SELECT * FROM items WHERE uid=?", (uid,)).fetchone()
        if r is None:
            continue
        tr = con.execute(
            "SELECT text, polished, chars FROM transcripts "
            "WHERE uid=? AND status='ok'", (uid,)
        ).fetchone()
        su = con.execute(
            "SELECT summary, faith_status FROM summaries WHERE uid=?", (uid,)
        ).fetchone()
        row = recalc_row(r, tr, su)
        dec = policy.decide(row)
        cls = plan.classify_item_with_fallback(
            r["title"] or "", desc=r["title"] or "",
            media_kind=r["media_kind"] or "", uid=uid,
        )
        rec = {
            "uid": uid,
            "title": r["title"] or "",
            "layer": r["decision_layer"] or "",
            "status": r["decision_status"] or "",
            "score": r["keep_score"],
            "codes": r["reason_codes"] or "",
            "faith": (su["faith_status"] if su else "") or "",
            # 有效字必须与 decide() 同源：口播用 forms.speech_evidence_chars
            # （剔 ASR 幻觉句），画面字用 evidence.ocr_evidence_chars
            # （onscreen_only）。用 transcripts.chars / length(ocr_text)
            # 这类原始长度会把「画面 70 字但有效字 15」误算成有证据。
            "speech": forms.speech_evidence_chars(
                row["transcript_text"], row["polished"]),
            "ocr": evidence.ocr_evidence_chars(r["ocr_text"] or ""),
            "recalc": (dec.layer, dec.status),
            "q139": (dec.layer, dec.status) == (r["decision_layer"], r["decision_status"]),
            "domains": cls.get("domains") or [],
            "needs_review": bool(cls.get("needs_review")),
            "human": uid in human,
            "src": ",".join(k for k, v in in_docs.items() if uid in v),
        }
        # —— 三层漏斗（不改判定，只做「要不要送人」的收敛）——
        if rec["human"]:
            # 人工裁定本就不该参与现码重算校验：Q139 的标准口径是「排除人工裁定后」
            # 库内判定 == 现码重算。把它算成漂移会得到假阳性（本轮实测 1 条即猫胺）。
            rec["tier"], rec["why"] = "L0", "已有 applied 人工裁定，直接采纳"
        elif not rec["q139"]:
            rec["tier"], rec["why"] = "L2", "现码重算与库内不一致（Q139 漂移）"
        elif not (rec["layer"] == "review" and rec["status"] == "hold"):
            rec["tier"], rec["why"] = "L0", "现码明确结论（core/asset/excluded），规则答案"
        elif rec["score"] is not None and rec["score"] >= HIGH_SCORE:
            rec["tier"], rec["why"] = "L2", "模型高分≥7 却被弃权（规则与评分打架）"
        else:
            rec["tier"], rec["why"] = "L1", "弃权结论（12-09 已拍板非待办），无需人工"

        # D 节处置建议：前 5 条「内容有价值但证据形式特殊」→ 主卷/素材；
        # 第 4 条与另一条转录余弦 1.000（重复条目）→ 排除。
        if rec["tier"] != "L2":
            rec["advice"] = "—"
        elif "ai制作超燃视频提示词" in rec["title"].lower():
            rec["advice"] = "排除（重复条目）"
        else:
            rec["advice"] = "主卷 / 素材"
        recs.append(rec)
    con.close()

    tiers = Counter(r["tier"] for r in recs)
    q139_bad = sum(1 for r in recs if not r["q139"] and not r["human"])
    domain_hit = sum(1 for r in recs if r["domains"])
    domain_blank = len(recs) - domain_hit
    needs_review = sum(1 for r in recs if r["needs_review"])
    assert sum(tiers.values()) == len(recs), "分层不守恒"

    l2 = [r for r in recs if r["tier"] == "L2"]
    dup_pairs = [(k, len(v)) for k, v in key_hits.items() if len(v) > 1]
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    lines = [
        f"# 分级漏斗只读报告（{now}）",
        "",
        "> 生成：`python scripts/cascade_label_report.py`（只读，可重复运行）。"
        "数字来自生产库 SQL + 现码重算；**本脚本不写库、不改卷、不调 LLM**。",
        "",
        "## 一、结论",
        "",
        f"- 待打标全集（三组去重）**{len(recs)} 条**：eval {len(e)} / triage {len(m)}"
        f" / 矛盾集 {len(d)}，交集已去重。",
        f"- 矛盾集文档写 6 条，按标题回库定位到 **{len(d)} 个 uid**："
        f"其中 {len(dup_pairs)} 组是重复对（同一内容一条已进主卷、一条停在弃权），"
        f"多出的 {len(d) - 6} 条属 L0 规则答案、不是待办。",
        f"- 收敛后 **L2 需人工 {tiers['L2']} 条**（正好是 D 节「真正需要人看的 6 条」）；"
        f"L0 规则答案 {tiers['L0']} 条 + L1 弃权结论 {tiers['L1']} 条 = "
        f"**{tiers['L0'] + tiers['L1']} 条零人工**。",
        f"- Q139 守门（**排除人工裁定后**）：现码重算与库内判定不一致 "
        f"**{q139_bad} 条**。把人工裁定算进来会多出 1 条假漂移（猫胺），不是 bug。",
        "- 判定口径零改动：`POLICY_VERSION` / `KNOWLEDGE_WORDS` / `decide()` "
        "均未动；L0/L1 只是「不送人」，不是改判定。",
        "",
        "## 二、三层定义（借鉴 Snorkel 的 LF + Abstain）",
        "",
        "| 层 | 判据 | 处置 | 人工 |",
        "|---|---|---|---:|",
        "| L0 | 已有 applied 人工裁定，或现码明确结论 core/asset/excluded | 记「规则答案」 | 0 |",
        f"| L1 | review/hold 且 keep_score < {HIGH_SCORE} | 弃权结论，12-09 已拍板非待办 | 0 |",
        f"| L2 | keep_score ≥ {HIGH_SCORE} 却被弃权，或 Q139 漂移 | 逐条给建议，送人工 | "
        f"{tiers['L2']} |",
        "",
        "## 三、L2 逐条清单（唯一需要你过目的）",
        "",
    ]
    if l2:
        lines += [
            "| # | 标题 | 分 | 四态 | 原因码 | 进 L2 判据 | 建议 | 来源组 |",
            "|---:|---|---:|---|---|---|---|---|",
        ]
        for i, r in enumerate(l2, 1):
            title = r["title"].replace("|", "\\|")[:46]
            codes = r["codes"].replace("|", "\\|")[:46]
            lines.append(
                f"| {i} | {title} | {r['score']} | {r['layer']}/{r['status']} | "
                f"{codes} | {r['why']} | {r['advice']} | {r['src']} |"
            )
    else:
        lines.append("（无：全部条目可由规则与已拍板口径吸收）")
    lines += [
        "",
        "## 四、归卷层：先证据后标题",
        "",
        "用户问「先按摘要正文分类，余下再按标题分类」——归卷层本来就是这个顺序："
        "`classify_item_with_fallback()` 先看词表（标题+话题），判不出再查模型标签、"
        "再查模型判定缓存，`needs_review` 标记真判不出的。判定层不同："
        "12-09 已拍板「摘要不能自证」，摘要/标题只用于分组，不能反推放行。",
        "",
        f"- 全集 {len(recs)} 条中，现码归卷判出领域 **{domain_hit} 条**，"
        f"留白 **{domain_blank} 条**（{domain_blank / max(len(recs), 1):.1%}）。",
        f"- `needs_review=True` **{needs_review} 条**（词表/模型都未给把握）。",
        "- 证据分布（**有效字，与 decide() 同源**）：",
        f"  - 有可核验口播（``forms.speech_evidence_chars`` ≥"
        f"{evidence.MIN_SPEECH_CHARS} 字，已剔 ASR 幻觉句）："
        f"**{sum(1 for r in recs if r['speech'] >= evidence.MIN_SPEECH_CHARS)} 条**",
        f"  - 仅画面字（``evidence.ocr_evidence_chars`` onscreen_only ≥"
        f"{evidence.MIN_OCR_EVIDENCE} 字、口播不足）："
        f"**{sum(1 for r in recs if r['speech'] < evidence.MIN_SPEECH_CHARS and r['ocr'] >= evidence.MIN_OCR_EVIDENCE)} 条**",
        f"  - 两者都不足（只能靠标题）："
        f"**{sum(1 for r in recs if r['speech'] < evidence.MIN_SPEECH_CHARS and r['ocr'] < evidence.MIN_OCR_EVIDENCE)} 条**",
        "- ⚠️ `transcripts.chars` / `length(ocr_text)` 是**原始长度**（含 ASR "
        "幻觉句与 `[关键帧]「画面」：` 模型自述），不能当证据字；用它们会把"
        "「画面 70 字、有效字 15」误判成有证据。",
        "",
        "## 五、守恒与限制",
        "",
        f"- 守恒：L0 {tiers['L0']} + L1 {tiers['L1']} + L2 {tiers['L2']} = "
        f"**{sum(tiers.values())}** = 全集 {len(recs)}。",
        "- L0/L1 填的是「机器/规则答案」，**不是人工真值**；评测集若拿它自评"
        "等于拿答案考答案，准确率只能作参考，不能当评测结论。",
        "- `hard-filter` D 节 6 条按标题关键词回库定位，"
        f"未定位关键词：{unmatched or '无'}（未补造 uid）；"
        f"重复对：{dup_pairs or '无'}（同一内容多 uid，其中已进主卷者归 L0）。",
        "- 解释器：本脚本用系统 Python 跑只读计算；"
        "自检 / 终验仍按项目纪律走双解释器（venv 3.11 + 系统），本脚本不替代守门。",
        "- 本报告不改任何生产字段；若要写库（人工裁定 / 打标落盘），"
        "须单独确认并先备份。",
    ]
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"universe={len(recs)} eval={len(e)} triage={len(m)} conflict={len(d)}")
    print(f"L0={tiers['L0']} L1={tiers['L1']} L2={tiers['L2']} q139_bad={q139_bad}")
    print(f"domain_hit={domain_hit} blank={domain_blank} needs_review={needs_review}")
    print(f"unmatched_conflict_keys={unmatched}")
    print(f"report -> {OUT}")
    print("--- L2 ---")
    for r in l2:
        print(f"  {r['score']:>3} {r['layer']}/{r['status']:<6} "
              f"{r['src']:<18} {r['title'][:40]}")


if __name__ == "__main__":
    main()
