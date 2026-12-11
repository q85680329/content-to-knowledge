#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""弃权卷预演：用候选口径（a17-form-2）算这 615 条各自会落到哪一层。

**为什么先算再让人看**
--------------------
`selfcheck_abstain` 把 615 条分成 A/B/C，其中 C 类 397 条要人工。但 C 类里
有 165 条是「证据齐全且判过 ok，却仍停在弃权层」——这本身就是矛盾，说明
它们不是内容争议，是历史判定没跟上证据。让人逐条看这 165 条是浪费。

本脚本不做任何判定变更，只回答一件事：**切生产之后，这 615 条还剩多少条
真的需要人决定。** 剩下的才是人工该看的清单。

只读。不写库、不重建卷、不调模型。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from selfcheck_abstain import classify  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_MD = ROOT / "output" / f"abstain-forward-{datetime.now():%Y%m%d}.md"

SQL = """
    select i.*, coalesce(t.text,'') text, coalesce(t.polished,'') polished,
           coalesce(s.status,'') sstatus, coalesce(s.summary,'') summary,
           coalesce(s.points,'') points,
           coalesce(s.faith_status,'') faith_status,
           coalesce(s.faith_note,'') faith_note
    from items i
    left join transcripts t on t.uid = i.uid
    left join summaries s on s.uid = i.uid
    where i.decision_layer = 'review' and i.decision_status = 'hold'
    order by i.uid
"""

LAYER_CN = {"core": "主卷", "asset": "素材", "review": "弃权", "excluded": "排除"}


def main() -> int:
    conn = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(SQL)]
    conn.close()

    overrides = {}
    conn2 = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)
    try:
        overrides = hd.load_overrides(conn2)
    finally:
        conn2.close()

    # 交叉表：自检子类 × 候选口径落点
    cross: dict[str, Counter] = defaultdict(Counter)
    still: list[dict] = []
    for r in rows:
        sub, reason = classify(r)
        # display_gate 显式钉住 True：本脚本的结论（「122 口径 / 57 内容」）
        # 是在 form-2（带展示词前置门）下算出来的。2026-12-08 转正后
        # decide_form() 的默认值改成了 False，不钉死就会静默换口径、数字对不上。
        d = hd.override_decision(
            dp.decide_form(r, display_gate=True), overrides.get(str(r["uid"])))
        cross[sub][d.layer] += 1
        if d.layer == dp.LAYER_REVIEW:
            still.append({
                "uid": r["uid"], "title": (r["title"] or "")[:56],
                "sub": sub, "reason": reason,
                "codes": ",".join(d.reason_codes),
                "speech": len((r["polished"] or r["text"] or "").strip()),
                "ocr": len((r["ocr_text"] or "").strip()),
                "faith": r["faith_status"] or "",
            })

    lines: list[str] = []
    add = lines.append
    add(f"# 弃权卷预演：切生产后还剩多少条要人（{datetime.now():%Y-%m-%d %H:%M}）")
    add("")
    add(f"> 只读预演。对象是库里**当前**的全部 {len(rows)} 条 review/hold，"
        f"用候选口径 `{dp.POLICY_VERSION_FORM}` 重算，叠加 757 条人工裁定。")
    add("> 不改任何判定、不重建卷、不调模型。")
    add("")

    auto = len(rows) - len(still)
    add(f"## 结论")
    add("")
    add(f"- **{auto} 条会自动解决**（切生产后落进主卷/素材/排除，不需要人看）")
    add(f"- **{len(still)} 条切完仍在弃权层**，这才是人工该看的清单")
    add(f"- 人工量从自检报的 C 类 397 条，收敛到 **{len(still)} 条**"
        f"（{len(still)/max(397,1):.0%} 原量）")
    add("")

    # 按「性质」归并：同样是「停在弃权」，有的是口径没跟上证据，有的是内容
    # 真有争议。前者改一条规则就批量解决，逐条看是把规则问题当个案处理。
    KIND = {
        "证据齐全且判过 ok": ("口径", "有证据、摘要 ok、忠实度 ok，只因历史判死停在弃权"),
        "现证据已齐": ("口径", "历史判死时证据不齐，现在齐了，规则仍未放行"),
        "忠实度判存疑": ("内容", "忠实度可疑，需要人核对摘要与原文"),
        "证据不足或状态不一致": ("内容", "证据确实不够或有冲突，需要人判断"),
        "仅目录条目": ("无需人工", "无正文无摘要，可直接排除或留素材层"),
    }
    kinds: dict[str, list[dict]] = defaultdict(list)
    for s in still:
        k = next((v[0] for key, v in KIND.items() if key in s["reason"]), "内容")
        kinds[k].append(s)

    add("## 按性质归并：{0} 条里只有 {1} 条真需要看".format(
        len(still), len(kinds.get("内容", []))))
    add("")
    add("| 性质 | 条数 | 含义 | 怎么处理 |")
    add("|---|---:|---|---|")
    add(f"| 口径问题 | {len(kinds.get('口径', []))} | "
        f"有证据、摘要 ok、忠实度 ok，只因历史判死停在弃权 | "
        f"改一条规则批量解决，不必逐条看 |")
    add(f"| 内容问题 | {len(kinds.get('内容', []))} | "
        f"证据不足或忠实度存疑 | **只有这批需要人看** |")
    add(f"| 无需人工 | {len(kinds.get('无需人工', []))} | 无正文无摘要的目录条目 | "
        f"可批量排除 |")
    add("")

    add("## 交叉表：自检子类 × 候选口径落点")
    add("")
    add("| 自检子类 | 条数 | " + " | ".join(LAYER_CN[k] for k in
                                        ("core", "asset", "review", "excluded")) + " |")
    add("|---|---|---:|---:|---:|---:|")
    label = {"A": "A 历史未重评", "B": "B 纯目录", "C": "C 真灰区"}
    for sub in ("A", "B", "C"):
        c = cross[sub]
        n = sum(c.values())
        if not n:
            continue
        add(f"| {label[sub]} | {n} | " + " | ".join(
            str(c.get(k, 0)) for k in ("core", "asset", "review", "excluded")) + " |")
    add("")

    add(f"## 仍需人工的 {len(still)} 条")
    add("")
    by_reason: dict[str, list[dict]] = defaultdict(list)
    for s in still:
        by_reason[s["reason"]].append(s)
    for reason, items in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        add(f"### {reason}（{len(items)} 条）")
        add("")
        add("| uid | 标题 | 口播字 | 画面字 | 忠实度 | 判定原因 |")
        add("|---|---|---:|---:|---|---|")
        for s in items:
            t = s["title"].replace("|", "／")
            add(f"| `{s['uid']}` | {t} | {s['speech']} | {s['ocr']} | "
                f"{s['faith'] or '-'} | {s['codes']} |")
        add("")

    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- 人工打标表：只装「真需要看」的那批 ----
    # 报个数只是仪表盘；能让人坐下来一次填完，才算把 397 收敛到 61 落了地。
    content = kinds.get("内容", [])
    if content:
        by_uid = {str(r["uid"]): r for r in rows}
        mt: list[str] = []
        a = mt.append
        a(f"# 待人工裁定：{len(content)} 条（{datetime.now():%m-%d %H:%M}）")
        a("")
        a("> 只含**切生产后仍停在弃权层、且属内容争议**的条目。")
        a("> 口径问题那 118 条不在这里——它们改一条规则就批量解决，不必逐条看。")
        a("")
        a("> 每条给的是**事实**（字数、忠实度、现有摘要），不是我的建议。")
        a("> 判定列填 `主卷` / `弃权` / `素材` / `排除`，留空表示暂不处理。")
        a("")
        for i, s in enumerate(content, 1):
            r = by_uid.get(str(s["uid"]), {})
            speech = (r.get("polished") or r.get("text") or "").strip()
            ocr = (r.get("ocr_text") or "").strip().replace("\n", " ")
            summ = (r.get("summary") or "").strip().replace("\n", " ")
            note = (r.get("faith_note") or "").strip().replace("\n", " ")
            a(f"## {i}. {s['title']}")
            a("")
            a(f"- uid `{s['uid']}`｜{s['reason']}")
            a(f"- 口播 {len(speech)} 字｜画面 {len(ocr)} 字｜"
              f"忠实度 {r.get('faith_status') or '未判'}")
            if speech:
                a(f"- 口播摘录：{speech[:160]}")
            if ocr:
                a(f"- 画面摘录：{ocr[:120]}")
            if summ:
                a(f"- 现有摘要：{summ[:140]}")
            if note:
                a(f"- 忠实度疑点：{note[:140]}")
            a("- **判定：＿＿＿**")
            a("")
        manual = ROOT / "output" / f"manual-triage-{datetime.now():%Y%m%d}.md"
        manual.write_text("\n".join(mt) + "\n", encoding="utf-8")
        print(f"人工裁定表 → {manual}")
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "total": len(rows),
        "auto_resolved": auto,
        "still_review": len(still),
        "cross": {k: dict(v) for k, v in cross.items()},
    }
    (ROOT / "output" / "abstain-forward.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"\n报告 → {OUT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
