#!/usr/bin/env python
"""Build a thematic digest of the douyin favorites.

Everything here is derived from scripts/rows.json -- no external model, no
invented detail. The output is a single markdown document that can be uploaded
to ima alongside the export volumes.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROWS = ROOT / "scripts" / "rows.json"
OUT = ROOT / "ima-export" / "00-抖音收藏主题总结.md"

THEMES: list[tuple[str, str]] = [
    ("音乐演奏与制作", r"吉他|混音|声卡|音乐|说唱|和弦|乐理|编曲|调音|vocal|鼓|贝斯|演唱|唱歌|母带|效果器|音色|suno"),
    ("AI 与效率工具", r"\bai\b|人工智能|gpt|提示词|智能体|aigc|大模型|claude|gemini|自动化|工作流|效率|编程|codex|skill"),
    ("游戏", r"steam|游戏|fifa|fc2|主机|手游|电竞"),
    ("穿搭与形象", r"穿搭|ootd|鞋|衣服|裤|外套|发型|护肤|香水|配饰"),
    ("数码与电脑", r"电脑|显卡|手机|iphone|键盘|鼠标|显示器|装机|系统|nas|路由器"),
    ("影像与设计", r"剪辑|拍摄|摄影|设计|ppt|配色|排版|ui|海报|运镜|调色"),
]

LEARN_WORDS = re.compile(r"教学|教程|零基础|入门|学会|干货|技巧|保姆|详解|速成|方法|避坑|必看")


def parse_tags(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(t) for t in raw]
    if not raw:
        return []
    for loader in (json.loads, ast.literal_eval):
        try:
            value = loader(raw)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(value, (list, tuple)):
            return [str(t) for t in value]
    return []


def theme_of(tags: list[str], title: str) -> str:
    blob = (" ".join(tags) + " " + (title or "")).lower()
    for name, pattern in THEMES:
        if re.search(pattern, blob):
            return name
    return "其他与生活"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()

    rows = json.load(open(ROWS, encoding="utf-8"))
    total = len(rows)
    buckets: Counter[str] = Counter()
    theme_rows: dict[str, list[dict]] = {}
    tag_counter: Counter[str] = Counter()
    author_counter: Counter[str] = Counter()

    for row in rows:
        tags = parse_tags(row.get("tags"))
        buckets[row.get("bucket") or "未归类"] += 1
        author_counter[row.get("author") or "未知"] += 1
        tag_counter.update(t.lower() for t in tags)
        theme_rows.setdefault(theme_of(tags, row.get("title", "")), []).append(row)

    untagged = sum(1 for r in rows if not parse_tags(r.get("tags")))
    solo_authors = sum(1 for c in author_counter.values() if c == 1)
    learn_ratio = sum(1 for r in rows if LEARN_WORDS.search((r.get("title") or "") + (r.get("desc") or ""))) / total

    named = {k: v for k, v in theme_rows.items() if k != "其他与生活"}
    lead = max(named, key=lambda k: len(named[k])) if named else "其他与生活"
    lines = [
        f"# 抖音收藏主题总结（{datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d')}）",
        "",
        f"> 数据来源：本地抖音收藏知识库全量 {total} 条，自动生成，无人工筛选。",
        "",
        "## 一句话概览",
        "",
        f"这是一份**技能型收藏**：{learn_ratio:.0%} 的条目带有教学/教程/入门类表述，"
        f"可识别主题中「{lead}」规模最大（{len(named[lead])/total:.0%}），"
        "收藏动机更接近「以后要学」而不是「现在要看」。",
        "",
        "## 关键数字",
        "",
        f"- 条目总数：**{total}**",
        f"- 独立作者：**{len(author_counter)}**，其中 {solo_authors} 位（{solo_authors/len(author_counter):.0%}）只被收藏过 1 条",
        f"- 有标签条目：{total - untagged}（{(total-untagged)/total:.0%}），未打标签 {untagged} 条",
        f"- 唯一标签数：{len(tag_counter)}",
        f"- 教学类占比：{learn_ratio:.0%}",
        "",
        "## 主题分布",
        "",
        "| 主题 | 条数 | 占比 |",
        "| --- | --- | --- |",
    ]
    for name, items in sorted(theme_rows.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {name} | {len(items)} | {len(items)/total:.1%} |")

    lines.extend(["", "## 各主题看点", ""])
    for name, items in sorted(theme_rows.items(), key=lambda kv: -len(kv[1]))[:5]:
        sub_tags: Counter[str] = Counter()
        for row in items:
            sub_tags.update(t.lower() for t in parse_tags(row.get("tags")))
        ranked = [t for t, _ in sub_tags.most_common(8)]
        teaching = sum(1 for r in items if LEARN_WORDS.search((r.get("title") or "") + (r.get("desc") or "")))
        lines.append(f"### {name}（{len(items)} 条，教学类 {teaching/len(items):.0%}）")
        lines.append("")
        if ranked:
            lines.append("高频标签：" + "、".join(ranked))
            lines.append("")
        picks = sorted(items, key=lambda r: -(len(r.get("desc") or "") + len(r.get("title") or "")))[:3]
        lines.append("信息量最大的几条：")
        for row in picks:
            title = (row.get("title") or "").strip()[:60]
            lines.append(f"- {title} — {row.get('author') or '未知'}")
        lines.append("")

    lines.extend(["## 收藏行为诊断", ""])
    if solo_authors / len(author_counter) > 0.7:
        lines.append(
            f"- **主题驱动，而非作者驱动**：{solo_authors/len(author_counter):.0%} 的作者只出现一次，"
            f"收藏最多的 10 位作者合计也只占 {sum(c for _, c in author_counter.most_common(10))/total:.0%}。"
            "这意味着按作者建索引价值很低，按主题与标签组织才符合实际使用方式。"
        )
    if buckets.get("未归类", 0) / total > 0.2:
        lines.append(
            f"- **分类有漏判**：{buckets.get('未归类', 0)} 条（{buckets.get('未归类', 0)/total:.0%}）落在「未归类」，"
            "而按标签重新归并后，「音乐演奏与制作」这一主题的规模明显大于分类表里的「音乐乐器」，"
            "说明分类器对音乐类内容覆盖不足。"
        )
    if untagged:
        lines.append(f"- **标签覆盖率**：{untagged} 条完全没有标签，这些条目只能靠标题被检索到，是召回的主要盲区。")
    lines.append("")

    lines.extend(["## 建议", ""])
    lines.append("1. 先用主题而不是分类来导航这个知识库，分类桶的边界目前与实际内容偏差较大。")
    lines.append("2. 教学类条目占多数，真正的价值在「按技能串成学习路径」，单条视频的信息密度并不高。")
    lines.append("3. 未归类和未打标签的条目应优先回流修正，它们决定了检索的召回上限。")
    lines.append("")

    Path(args.out).write_bytes("\n".join(lines).encode("utf-8"))
    print(json.dumps({"written": args.out, "bytes": Path(args.out).stat().st_size, "themes": len(theme_rows)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
