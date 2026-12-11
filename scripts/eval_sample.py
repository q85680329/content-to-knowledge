#!/usr/bin/env python
"""按六形态分层抽样的评测集（只读，产出人工标注表）。

为什么按形态分层：现在只有 V_OCR 一档标过，其余五档没有样本，所以「不准」
到底不准在哪一档没人说得清——是纯图文把干货漏了，还是纯展示混进了主卷？
不分层抽，标 30 条也只会重复验证已知的那一档。

抽样是**确定性**的（按 uid 排序后等距取），换机器、隔天重跑都是同一批，
标注结果才能跨轮次比较。

用法：
    python scripts/eval_sample.py                 # 30 条，落 output/
    python scripts/eval_sample.py --per 12        # 每档 12 条
    python scripts/eval_sample.py --include-pinned  # 含人工已裁定的（默认排除）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from core import keyframe_text as kt  # noqa: E402
from core.forms import FORM_LABELS, from_row as form_from_row  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "output" / "eval-sample-20261208.md"

# 每档默认条数：有口播/仅画面字是主力，各给 8；稀有的给 3~5。
DEFAULT_PER = {
    "V_SPEECH": 8, "V_OCR": 8, "IMG_OCR": 5,
    "IMG_NONE": 3, "V_FRAME": 3, "V_SILENT": 3,
}

SELECT_SQL = """
    select i.uid, i.title, i.media_kind, i.keyframe_status,
           coalesce(i.ocr_text, '')     as ocr_text,
           coalesce(i.image_urls, '')   as image_urls,
           coalesce(i.cover_url, '')    as cover_url,
           coalesce(i.keep_status, '')  as keep_status,
           coalesce(i.keep_score, -1)   as keep_score,
           coalesce(i.keep_reason, '')  as keep_reason,
           coalesce(i.decision_layer, '')  as decision_layer,
           coalesce(i.decision_status, '') as decision_status,
           coalesce(t.text, '')         as transcript_text,
           coalesce(t.polished, '')     as polished,
           coalesce(s.summary, '')      as summary
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
    order by i.uid
"""


def _clip(text: str, limit: int) -> str:
    one = " ".join((text or "").split())
    if len(one) <= limit:
        return one
    return one[:limit] + "…"


def _take(items: list[dict], n: int) -> list[dict]:
    """等距取 n 条：避免都落在同一批导入的相邻条目上。"""
    if len(items) <= n:
        return items
    step = len(items) / float(n)
    return [items[int(i * step)] for i in range(n)]


def main() -> int:
    ap = argparse.ArgumentParser(description="六形态分层评测集抽样")
    ap.add_argument("--per", type=int, default=0,
                    help="每档统一条数（覆盖默认分配）")
    ap.add_argument("--include-pinned", action="store_true",
                    help="包含已人工裁定的条目（默认排除，避免用答案考答案）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(SELECT_SQL)]
    overrides = hd.load_overrides(conn)

    pools: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if not args.include_pinned and row["uid"] in overrides:
            continue
        form = form_from_row(row)
        row["_form"] = form
        pools[form.name].append(row)

    picked: list[dict] = []
    for name, n in DEFAULT_PER.items():
        want = args.per or n
        picked.extend(_take(pools.get(name, []), want))

    lines: list[str] = []
    add = lines.append
    add(f"# 六形态分层评测集（{len(picked)} 条，待人工标注）")
    add("")
    add("抽样方式：按形态分层、按 `uid` 排序后**等距**取，确定性可复现。"
        "已人工裁定的条目默认排除（不拿答案考答案）。")
    add("")
    add("## 怎么填")
    add("")
    add("在「人工判定」列填下面之一（照抄即可，我会据此算各档准确率）：")
    add("")
    add("| 填法 | 含义 |")
    add("| --- | --- |")
    add("| `主卷` | 有可消化的文字知识，该进正式卷 |")
    add("| `弃权` | 有内容但拿不准 / 摘要不可信，该进弃权卷等人工 |")
    add("| `素材` | 只有画面可看、读不出文字，不该进卷 |")
    add("| `排除` | 纯交易、讲怎么玩、或确无价值 |")
    add("| `形态错` | 形态本身判错了（例如明明有口播却判成 V_OCR） |")
    add("")
    add("「备注」列写一句原因就够（例如「标题是壁纸，画面里确实没字」）。")
    add("")
    dist = Counter(form_from_row(r).name for r in rows)
    add(f"> 全库形态分布：{', '.join(f'{k} {v}' for k, v in sorted(dist.items()))}"
        f"｜本次抽样 {len(picked)} 条")
    empty = [k for k in DEFAULT_PER if not pools.get(k)]
    if empty:
        add("")
        add(f"> ⚠️ 这几档当前**没有样本**，所以条数不足默认值：{'、'.join(f'`{k}`' for k in empty)}"
            "（`V_FRAME` 表示关键帧还没抽；抽完就转成 V_OCR / V_SILENT，"
            "所以它通常是暂时性的，等下一次有新条目进来再抽。）")
    add("")
    add("## 样本")
    add("")

    for i, row in enumerate(picked, 1):
        form = row["_form"]
        layer = f"{row['decision_layer'] or '(空)'}/{row['decision_status'] or '(空)'}"
        add(f"### {i}. {row['title'][:60] or '(无标题)'}")
        add("")
        add(f"- 形态：`{form.name}`（{FORM_LABELS.get(form.name, '')}）"
            f"｜口播有效字 {form.speech_chars}｜画面文字有效字 {form.ocr_chars}"
            f"｜当前判定 `{layer}`")
        add(f"- uid：`{row['uid']}`")
        onscreen = kt.onscreen_only(row["ocr_text"])
        desc = kt.describe_only(row["ocr_text"])
        if onscreen:
            add(f"- 画面文字：{_clip(onscreen, 160)}")
        if desc:
            add(f"- 画面描述（模型自述，不算画面文字）：{_clip(desc, 120)}")
        if row["transcript_text"]:
            add(f"- 口播：{_clip(row['transcript_text'], 200)}")
        if row["summary"]:
            add(f"- 当前摘要：{_clip(row['summary'], 160)}")
        add("")
        add("| 人工判定 | 备注 |")
        add("| --- | --- |")
        add("|  |  |")
        add("")

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"抽样 {len(picked)} 条：", dict(Counter(r['_form'].name for r in picked)))
    print(f"表：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
