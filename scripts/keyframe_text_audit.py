#!/usr/bin/env python
"""关键帧描述是否在充当「画面文字」——只读审计（不写库、不改任何生产字段）。

> **2026-12-08 21:15 起本脚本已结案，别再用它下结论。**
> `core.evidence.ocr_evidence_chars` 已经接上 `onscreen_only`（a17-form-3 的 A），
> 于是 `now` 与 `after` 两条路径结果必然相同，本脚本会稳定输出「影响 0 条」——
> 那是「修复已生效」，不是「没有问题」。要核现状请用
> `_tmp_regress`/自检或直接查库，不要拿这里的 0 当结论。

问题：``items.ocr_text`` 以 ``[关键帧]`` 开头的是模型两段输出拼的，
「画面」是模型自己的叙述，「文字」才是画面上的字。``ocr_evidence_chars``
把两者一起数，于是**模型描述被当成画面文字**，撑起了一批「有正文」。

本脚本回答三个问题（都基于现有 2741 条，不重跑关键帧）：

1. 去掉描述后，多少条会从「有正文」翻成「无正文」？
2. 这些条目现在被判在哪一层？翻掉后会去哪一层？
3. 六形态各受多大影响？

把 ``items.ocr_text`` 换成 ``keyframe_text.onscreen_only(...)`` 的结果喂给
``decide_form()`` 就是「假设已修」的判定，与现状逐条对比即得影响面。

用法：
    python scripts/keyframe_text_audit.py
    python scripts/keyframe_text_audit.py --samples 12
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

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from core import keyframe_text as kt  # noqa: E402
from core.evidence import MIN_OCR_EVIDENCE, MIN_SPEECH_CHARS  # noqa: E402
from core.evidence import ocr_evidence_chars  # noqa: E402
from core.forms import from_row as form_from_row  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_MD = ROOT / "output" / "keyframe-text-audit-20261208.md"
OUT_JSON = ROOT / "output" / "keyframe-text-audit-20261208.json"

SQL = """
    select i.uid, i.title, i.media_kind, i.keyframe_status,
           coalesce(i.ocr_text, '')      as ocr_text,
           coalesce(i.image_urls, '')    as image_urls,
           coalesce(i.cover_url, '')     as cover_url,
           coalesce(i.keep_status, '')   as keep_status,
           coalesce(i.keep_score, -1)    as keep_score,
           coalesce(i.keep_reason, '')   as keep_reason,
           coalesce(i.decision_layer, '')  as decision_layer,
           coalesce(i.decision_status, '') as decision_status,
           coalesce(t.text, '')          as transcript_text,
           coalesce(t.polished, '')      as polished,
           coalesce(s.summary, '')       as summary
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
    where i.ocr_text like '[关键帧]%'
    order by i.uid
"""


def _layer(d: dp.Decision) -> str:
    return f"{d.layer}/{d.status}"


def main() -> int:
    ap = argparse.ArgumentParser(description="关键帧描述污染证据 只读审计")
    ap.add_argument("--samples", type=int, default=10, help="每类抽样条数")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(SQL)]
    overrides = hd.load_overrides(conn)

    stat = Counter()
    by_form = Counter()
    by_form_flip = Counter()
    move = Counter()
    flip_samples: list[dict] = []
    move_samples: list[dict] = []
    drop_chars: list[int] = []

    for row in rows:
        ocr = row["ocr_text"]
        speech = speech_evidence_chars(row["transcript_text"], row["polished"])
        full = ocr_evidence_chars(ocr)
        real = ocr_evidence_chars(kt.onscreen_only(ocr))
        form = form_from_row(row)
        by_form[form.name] += 1

        had = speech >= MIN_SPEECH_CHARS or full >= MIN_OCR_EVIDENCE
        has = speech >= MIN_SPEECH_CHARS or real >= MIN_OCR_EVIDENCE
        stat["total"] += 1
        stat["speech_ok"] += int(speech >= MIN_SPEECH_CHARS)
        stat["desc_chars"] += int(len(kt.describe_only(ocr)))
        stat["onscreen_chars"] += int(len(kt.onscreen_only(ocr)))

        if had and not has:
            stat["flip_body"] += 1
            by_form_flip[form.name] += 1
            drop_chars.append(full - real)
            if len(flip_samples) < args.samples:
                flip_samples.append({
                    "uid": row["uid"], "title": row["title"][:60],
                    "form": form.name, "full": full, "real": real,
                    "desc": kt.describe_only(ocr)[:100].replace("\n", " "),
                    "onscreen": kt.onscreen_only(ocr)[:80].replace("\n", " "),
                    "layer": f"{row['decision_layer']}/{row['decision_status']}",
                })
        elif not had and has:
            stat["gain_body"] += 1
        elif had and has:
            stat["body_kept"] += 1
        else:
            stat["no_body"] += 1

        # 判定影响：已有可核验正文的条目才可能因证据变化改层。
        if row["uid"] in overrides:
            stat["human_pinned"] += 1
            continue
        now = dp.decide_form(row)
        patched = dict(row)
        patched["ocr_text"] = kt.onscreen_only(ocr)
        after = dp.decide_form(patched)
        if _layer(now) != _layer(after):
            move[f"{_layer(now)} → {_layer(after)}"] += 1
            if len(move_samples) < args.samples:
                move_samples.append({
                    "uid": row["uid"], "title": row["title"][:60],
                    "form": form.name, "before": _layer(now),
                    "after": _layer(after), "full": full, "real": real,
                })

    lines: list[str] = []
    add = lines.append
    add("# 关键帧描述是否在充当「画面文字」——只读审计")
    add("")
    add(f"- 范围：`ocr_text` 以 `[关键帧]` 开头的 **{stat['total']}** 条"
        f"（其中 {stat['human_pinned']} 条已是人工裁定，判定影响不计）")
    add(f"- 有真实口播（≥{MIN_SPEECH_CHARS} 有效字）**{stat['speech_ok']}** 条，"
        "这部分不受影响")
    add("- **零写库**：`items` / 分层 / 卷 / ima 均未改动。")
    add("")
    add("## 一、结论")
    add("")
    add("| 情形 | 条数 |")
    add("| --- | --- |")
    add(f"| 两边都有可核验正文 | {stat['body_kept']} |")
    add(f"| 只靠描述撑着 → **翻成无正文** | **{stat['flip_body']}** |")
    add(f"| 两边都没有正文 | {stat['no_body']} |")
    add(f"| 去掉描述反而有了正文（不该发生） | {stat['gain_body']} |")
    add("")
    if drop_chars:
        drop_chars.sort()
        add(f"翻掉的条目平均虚增有效字 **{sum(drop_chars) // len(drop_chars)}** 字"
            f"（中位 {drop_chars[len(drop_chars) // 2]}，最大 {drop_chars[-1]}）。")
    add("")
    add("## 二、按形态")
    add("")
    add("| 形态 | 条数 | 其中翻成无正文 |")
    add("| --- | --- | --- |")
    for name, n in by_form.most_common():
        add(f"| `{name}` | {n} | {by_form_flip.get(name, 0)} |")
    add("")
    add("## 三、对分层的影响（已假设「证据只认画面文字」）")
    add("")
    if move:
        add("| 判定变化 | 条数 |")
        add("| --- | --- |")
        for k, v in move.most_common():
            add(f"| {k} | {v} |")
    else:
        add("无变化。")
    add("")
    add("## 四、抽样")
    add("")
    add("### 只靠描述撑起「有正文」")
    add("")
    add("| 形态 | 有效字（描述→真文字） | 画面描述 | 真实画面文字 | 标题 |")
    add("| --- | --- | --- | --- | --- |")
    for s in flip_samples:
        add(f"| {s['form']} | {s['full']}→{s['real']} | {s['desc']} | "
            f"{s['onscreen'] or '（空）'} | {s['title']} |")
    add("")
    add("### 判定会变的条目")
    add("")
    add("| 形态 | 之前 | 之后 | 有效字 | 标题 |")
    add("| --- | --- | --- | --- | --- |")
    for s in move_samples:
        add(f"| {s['form']} | {s['before']} | {s['after']} | "
            f"{s['full']}→{s['real']} | {s['title']} |")
    add("")

    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    OUT_JSON.write_text(json.dumps({
        "total": stat["total"], "speech_ok": stat["speech_ok"],
        "flip_body": stat["flip_body"], "body_kept": stat["body_kept"],
        "no_body": stat["no_body"], "gain_body": stat["gain_body"],
        "by_form": dict(by_form), "by_form_flip": dict(by_form_flip),
        "move": dict(move),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"范围 {stat['total']} 条｜有口播不受影响 {stat['speech_ok']}")
    print(f"  两边都有正文 {stat['body_kept']}")
    print(f"  只靠描述撑着 → 翻成无正文 **{stat['flip_body']}**")
    print(f"  两边都无正文 {stat['no_body']}｜异常反向 {stat['gain_body']}")
    if move:
        print("  判定变化：", dict(move))
    print(f"报告：{OUT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
