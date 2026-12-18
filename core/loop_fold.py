# -*- coding: utf-8 -*-
"""把 ASR 卡带（无限循环）就地折叠成人话。

为什么需要（2026-12-07）：
用户连贴三段转写稿——「每天每夜」重复几百次、「Five O'clock」×40、
「我记得。」×几十遍——问「这是什么情况、怎么避免」。根因是 whisper
批量推理没有温度回退（官方文档：temperature 只取首值，No fallback），
一旦解码进循环就一路循环到结尾。

治理分两层，缺一不可：
1. **源头**：`transcribe_batch` 现在传 `no_repeat_ngram_size=3`，新条目不再卡带；
2. **存量**：51 条旧稿里 34 条能重新取到音频重转（`scripts/repair_transcripts.py`），
   剩下 16 条音频已随 `--rm-media` 删除、地址也过期，**只能折叠**。

折叠不是「假装没发生」：保留位置、写明重复了几次、原文可在原视频核对。
折叠同时用于两处——摘要输入（省 token、防带偏）和卷正文（读者不必翻几十屏）。

判定阈值与 `core.hallucination` 保持一致，避免「检测说卡带、渲染不折叠」。
"""
from __future__ import annotations

import re

from core.hallucination import (
    CHAR_REPEAT_N,
    PHRASE_REPEAT_N,
    DOCUMENT_PLATFORMS,
    _phrase_loops,
)

# 折叠后留下的占位，读者一眼看懂发生了什么
FOLD_TMPL = "（此处录音卡带，同一句「{unit}」重复约 {n} 次，已省略）"
CHAR_FOLD_TMPL = "（此处录音卡带，同一字「{unit}」连续重复约 {n} 次，已省略）"


def fold_loops(text: str, platform: str | None = None) -> tuple[str, list[str]]:
    """折叠连续重复，返回 (新文本, 说明列表)。

    只处理「同一短语连续 ≥PHRASE_REPEAT_N 次」和「同一字连续 ≥CHAR_REPEAT_N 次」。
    正常说话不会这样，所以阈值可以卡得死；达不到阈值的原样返回（零影响）。

    从后往前替换，避免前面的替换让后面的偏移错位。

    `platform` 可选（默认 None = 旧行为）。文档平台跳过折叠：WPS 表格/合同
    下划线/破折号填空的重复是正文内容，不是 ASR 卡带，折叠等于内容破坏。
    """
    if not text:
        return text, []
    if platform in DOCUMENT_PLATFORMS:
        return text, []

    spans: list[tuple[int, int, str]] = []
    for phrase, count, start, end in _phrase_loops(text):
        unit = phrase.strip()
        if not unit:
            continue
        spans.append((start, end, FOLD_TMPL.format(unit=unit[:20], n=count)))

    for m in re.finditer(rf"(.)\1{{{CHAR_REPEAT_N - 1},}}", text, re.S):
        ch = m.group(1)
        if ch.isspace():
            continue
        n = len(m.group(0))
        spans.append((m.start(), m.end(), CHAR_FOLD_TMPL.format(unit=ch, n=n)))

    if not spans:
        return text, []

    # 去掉被别的区间完全覆盖的（短语循环常把单字重复包在里面）
    spans.sort(key=lambda s: (s[0], -s[1]))
    kept: list[tuple[int, int, str]] = []
    for span in spans:
        if kept and span[0] < kept[-1][1]:
            if span[1] <= kept[-1][1]:
                continue
        kept.append(span)

    notes: list[str] = []
    out = text
    for start, end, label in reversed(kept):
        notes.append(label)
        out = out[:start] + label + out[end:]

    return out, list(reversed(notes))


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=折叠报告旧入口；真相源 fold_loops()
def fold_report(old: str, new: str) -> str:
    """折叠前后的人话对比，用于日志。"""
    return f"{len(old)} → {len(new)} 字"
