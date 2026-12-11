"""G9：数量词邻近字抖动纠回（确定性，宁漏不错）。

背景（2026-12-07 实测，见 output/ab-prompt-20261207-summary.md）：
给 whisper 加逐条 hotwords 后专名被纠正，但**紧邻的量词字**会被同韵字替换：

    标题「GitHub 狂揽 16 万星」
    → ASR 正文「吉他正狂揽 16 万新」          （无「个」）
    → LLM 纠错稿「吉他正狂揽 16 万个新的开源项目」（模型自己补了「个」）

beam=5 对此无效，属弱偏置的固有代价，调参数解决不了。这里用**确定性规则**
在 LLM 纠错之后兜底：标题是作者手写的，比 ASR 可靠。

判据（四条全满足才纠，任一不满足保持原文）：
  1. 标题里有「数字 + 万 + 一个字」且该字在量词白名单内；
  2. 正文里出现同一数字 + 万 + 可选「个」+ 另一个字；
  3. 正文那个字**不在**量词白名单 —— 「10 万份」这类本来就是正确量词，
     不在白名单才说明它被当成了普通字（如「万个新」）；
  4. 两字近音：去调拼音完全相同，或仅差鼻音尾（in/ing、en/eng、an/ang）。

为什么只做「万」：实测案例都是万级；「亿/千」同构但未验证，不扩面。

误纠风险（已知、已接受）：正文若真是「16 万个新的开源项目」（16 万个新项目），
也会被纠成「16 万星」。这类句子语义上说得通，但标题写的是「16 万星」，
以标题为准。每次纠回都返回明细，由调用方写入 polish_note 留痕。
"""

from __future__ import annotations

import re

from pypinyin import Style, lazy_pinyin

# 量词/单位白名单。宁可宽一点：白名单越宽 → 越少正文被判定为「被当普通字」
# → 越保守（漏放可以，错放不行）。
_MEASURE = set(
    "星人元次粉播字条台块张份片页集期首本辆件套家位名号斤克吨米秒分时"
    "点天年月周日段回趟遍顿部篇章句步招款种类型度倍岁级层届场局轮批档"
    "只头棵株盆瓶罐盒箱包袋双对副支根粒颗枚间桌椅剂丸贴堆摞沓捆"
)

# 仅鼻音尾差异的中文近音对（长 → 短）
_NASAL = (("ing", "in"), ("eng", "en"), ("ang", "an"))

_TITLE_Q = re.compile(r"(\d+(?:\.\d+)?)\s*万\s*([\u4e00-\u9fff])")
_BODY_Q = re.compile(
    r"(\d+(?:\.\d+)?)(\s*)万(\s*)(?:个)?(\s*)([\u4e00-\u9fff])"
)


def _py(ch: str) -> str:
    try:
        return lazy_pinyin(ch, style=Style.NORMAL)[0]
    except Exception:  # noqa: BLE001 —— 生僻字/非汉字，放弃判定
        return ""


def near_homophone(a: str, b: str) -> bool:
    """去调拼音相同，或仅差鼻音尾。"""
    pa, pb = _py(a), _py(b)
    if not pa or not pb:
        return False
    if pa == pb:
        return True
    for long, short in _NASAL:
        if pa.endswith(long) and pa[: -len(long)] + short == pb:
            return True
        if pb.endswith(long) and pb[: -len(long)] + short == pa:
            return True
    return False


def title_quantity_anchors(title: str) -> dict[str, str]:
    """标题里的「数字 → 量词字」映射，只收量词白名单内的字。"""
    out: dict[str, str] = {}
    for m in _TITLE_Q.finditer(title or ""):
        num, ch = m.group(1), m.group(2)
        if ch in _MEASURE:
            out.setdefault(num, ch)
    return out


def fix_quantity_near_homophone(
    title: str, body: str, *, max_fixes: int = 8
) -> tuple[str, list[str]]:
    """按标题纠回被偏置抖坏的数量词。返回 (新正文, 纠回明细)。"""
    if not title or not body:
        return body, []
    anchors = title_quantity_anchors(title)
    if not anchors:
        return body, []

    fixes: list[str] = []

    def repl(m: re.Match) -> str:
        num, sp1, sp2, sp3, ch = m.groups()
        want = anchors.get(num)
        if not want or ch == want:
            return m.group(0)
        if ch in _MEASURE:          # 正文本就是量词，可能是「10 万份」这类正确用法
            return m.group(0)
        if not near_homophone(ch, want):
            return m.group(0)
        if len(fixes) >= max_fixes:
            return m.group(0)
        fixes.append(f"{num}万{ch}→{num}万{want}")
        return f"{num}{sp1}万{sp2}{want}"

    new_body = _BODY_Q.sub(repl, body)
    return new_body, fixes
