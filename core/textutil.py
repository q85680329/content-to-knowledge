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

# OCR 导读的最小信息量：少于这个字数就当「没有导读」。
# 4 个装饰字（「改 珠 搭 配」）不构成一句摘要，占着标题下的第一位只会让版面变空。
MIN_LEAD = 10


def extract_tags(text: str) -> list[str]:
    """从文本里提 # 话题，保序去重。"""
    return list(dict.fromkeys(TAG_RE.findall(text or "")))


def ocr_lead(ocr: str, limit: int = 160, lines: int = 5) -> str:
    """从画面文字里取一句导读。

    图文收藏的知识在画面里，但它可能带音轨（多半是背景音乐），ASR 出来
    是歌词，摘要自然变成「转录内容语义混乱，无法提取具体要点」。所以图文
    条目的导读一律从 OCR 取，跳过空行与「[图 01.jpg]」这类图注。

    R26（2026-12-06）：加最小信息量门槛 MIN_LEAD。此前取前 3 行就直接
    当导读，遇到「图上只有四个字」的条目（OCR 全文 18 字、逐行是
    「改/珠/搭/配」），导读就是「改 珠 搭」——占着「讲了什么」这个最重要的
    位置，却什么也没讲。这类宁可返回空串，让渲染层不显示该段。
    lines 由 3 放宽到 5：正常 OCR 的前几行常是图注/水印占位，
    只取 3 行容易把有用文字挤掉。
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
    if len(text) < MIN_LEAD:
        return ""
    return text[:limit] + "…" if len(text) > limit else text
