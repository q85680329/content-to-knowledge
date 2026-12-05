#!/usr/bin/env python
"""文本小工具：# 话题标签提取。

单独成一个模块，是为了让 `core/game_filter.py`（core 包）和
`scripts/plan_structure.py`（scripts 包）用**同一套**标签提取规则。
两边各写一份正则，迟早会漂——而标签是分类器里权重最高的信号（W_TAG=6），
漂了就等于分类口径漂了。
"""
from __future__ import annotations

import re
# 与 build_kb._extract_tags 同源：抓 # 后面的非空白串，返回值不含 '#'
TAG_RE = re.compile(r"#([^\s#@]+)")


def extract_tags(text: str) -> list[str]:
    """从文本里提 # 话题，保序去重。"""
    return list(dict.fromkeys(TAG_RE.findall(text or "")))


def ocr_lead(ocr: str, limit: int = 160, lines: int = 3) -> str:
    """从画面文字里取一句导读。

    图文收藏的知识在画面里，但它可能带音轨（多半是背景音乐），ASR 出来
    是歌词，摘要自然变成「转录内容语义混乱，无法提取具体要点」。所以图文
    条目的导读一律从 OCR 取，跳过空行与「[图 01.jpg]」这类图注。
    """
    if not ocr:
        return ""
    picked: list[str] = []
    for raw in ocr.splitlines():
        line = raw.strip()
        if not line or line.startswith("[图 "):
            continue
        picked.append(line)
        if len(picked) >= lines:
            break
    text = re.sub(r"\s+", " ", " ".join(picked)).strip()
    if not text:
        return ""
    return text[:limit] + "…" if len(text) > limit else text
