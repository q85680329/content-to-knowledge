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
# CJK 统一表意文字：判断一行「有没有中文」，用于 L2 导读的纯 ASCII 行过滤。
_CJK = re.compile(r"[\u4e00-\u9fff]")

# OCR 导读的最小信息量：少于这个字数就当「没有导读」。
# 4 个装饰字（「改 珠 搭 配」）不构成一句摘要，占着标题下的第一位只会让版面变空。
MIN_LEAD = 10


def extract_tags(text: str) -> list[str]:
    """从文本里提 # 话题，保序去重。"""
    return list(dict.fromkeys(TAG_RE.findall(text or "")))


def ocr_lead(ocr: str, limit: int = 160, lines: int = 5) -> str:
    """从画面文字里取一句导读（OCR 三层规矩的 L2「有损清洗」层）。

    图文收藏的知识在画面里，但它可能带音轨（多半是背景音乐），ASR 出来
    是歌词，摘要自然变成「转录内容语义混乱，无法提取具体要点」。所以图文
    条目的导读一律从 OCR 取，跳过空行与「[图 01.jpg]」这类图注。

    R26（2026-12-06）：加最小信息量门槛 MIN_LEAD。「改/珠/搭/配」这种
    四个装饰字不构成摘要，宁可返回空串让渲染层不显示该段。

    R31（2026-12-06）：定「OCR 三层规矩」，本函数只负责 L2：

      L0 采集层  items.ocr_text 是唯一证据源，任何阶段不回写、不改字。
      L1 原文层  「画面文字」块逐行照录，不改字、不删有内容的行；
                 唯一例外是 core/ocr_shape.py 的图形段丝印清理（R29）。
                 OCR 错字（「出放社」「龙哑时代」「th」）保留原样并在
                 块头标注「可能有识别误差，以原图为准」——自动纠错需要
                 外部知识，改了就是篡改证据。
      L2 导读层  本函数。允许有损清洗，目标是「给人一眼扫懂」；
                 清洗后信息量不足就返回空，绝不用噪音凑字数。

    清洗顺序（每条都可在 tests/test_core.py 里找到对应断言）：
      1. 去空行与「[图 01.jpg]」图注。
      2. 整段中文 ≥6 字时丢掉不含中文的纯 ASCII 行——英文翻译、
         MACHINE PRESS 水印、单字母 i；中文很少时全留，纯英文图文不误伤。
      3. 丢掉单字装饰行（「當」「福」），仅当还有别的行时。
      4. 全局行去重：书封上「双雪涛作品」连印 3 次只留 1 次。
      5. 空格连接 + 连续短语重复 ≥3 次压成 1 次。
      6. 句子级去重：按 。！？； 切，去掉完全相同的片段
         （「当观水月，莫怨松风。」在原诗里出现两次）。
      7. 中文不足 MIN_LEAD → 返回空串，不显示「讲了什么」。
      8. 超 limit 时在最后一个句末标点处收尾，避免半句。

    lines 参数保留只为兼容旧调用（build_image_cards.py），新口径按「句」
    不按「行」——按行取前 5 行会把 OCR 断行后的半句（「面对如」）端上来。
    """
    if not ocr:
        return ""
    del lines  # 兼容旧签名；见 docstring
    raw_lines = [ln.strip() for ln in ocr.splitlines()
                 if ln.strip() and not ln.strip().startswith("[图 ")]
    if not raw_lines:
        return ""
    cjk_total = sum(len(_CJK.findall(ln)) for ln in raw_lines)

    # 2. 纯 ASCII 行只在「这段主要是中文」时丢；纯英文/游戏截图原样留。
    kept = [ln for ln in raw_lines if _CJK.search(ln)] if cjk_total >= 6 else raw_lines[:]
    # 3. 单字装饰行（图 02 的书法单字），只在还有别的内容时丢。
    if cjk_total >= 6 and len(kept) > 1:
        kept = [ln for ln in kept
                if not (len(ln) == 1 and not any(c in "。！？；，、：" for c in ln))]
    # 4. 全局行去重（保序）
    seen_lines: set[str] = set()
    deduped: list[str] = []
    for ln in kept:
        if ln in seen_lines:
            continue
        seen_lines.add(ln)
        deduped.append(ln)
    text = re.sub(r"\s+", " ", " ".join(deduped)).strip()
    if not text:
        return ""
    # 5. 连续短语重复 ≥3 次 → 1 次
    text = re.sub(r"(.{2,12})\1{2,}", r"\1", text)
    # 6. 句子级去重
    parts = [p.strip() for p in re.split(r"(?<=[。！？；])", text) if p.strip()]
    seen_parts: set[str] = set()
    sents: list[str] = []
    for part in parts:
        if part in seen_parts:
            continue
        seen_parts.add(part)
        sents.append(part)
    text = " ".join(sents).strip()
    # 7. 信息量门槛沿用 R26 的「总字符数」，不改用中文字符数：
    #    纯英文/游戏截图条目本来就没有中文，若按中文数判会把 60+ 条导读
    #    整段拿掉（修过头）；它们的原文行在第 2 步已原样保留。
    if len(text) < MIN_LEAD:
        return ""
    # 8. 超长在完整句末收尾
    if len(text) > limit:
        cut = text[:limit]
        ends = list(re.finditer(r"[。！？；]", cut))
        text = cut[:ends[-1].end()] if ends and ends[-1].end() >= MIN_LEAD else cut + "…"
    return text
