#!/usr/bin/env python
"""弹奏演示类内容的归卷拍板（用户 2026-12-11）。

背景
----
乐器弹奏/演示类视频的知识在手上不在嘴上：口播只有技巧名词甚至只有 BGM，
指法动作 OCR 抓不到，于是按「读不出可核验正文」的口径判进素材层（asset）
的领域卷素材小节。但用户明确拍板：**这批内容正是他收藏知识库的目的，
要进主卷主列表**（「勾弦、揉弦、切音扫弦」原话，2026-12-11）。

与证据口径的关系
----------------
本拍板**不碰证据口径**：无可核验正文的条目进主卷后仍是降级渲染
（标题 + 口播原文 + 标签清单 + ⚑ 提示，不编摘要）。改的只是归卷层
asset/keep → core/keep 的落点。判定依据是标题/话题里的弹奏词面——
词表刻意收窄到乐器与演奏动作词，伴奏/歌单/说唱盘点等音乐氛围内容
不在列（维持素材层）。

排除侧（游戏门控）仍然生效：``decision_policy._decide`` 里本规则
排在游戏判定信号之后考虑，``game`` 命中的条目不适用本拍板。

只读模块：不碰数据库、不改状态。
"""
from __future__ import annotations

import re

# 弹奏/乐器演示词面。只收乐器名与演奏动作——「音乐」「歌曲」「伴奏」
# 这类泛词会把歌单/说唱盘点卷进来（实测会多卷 54 条氛围内容）。
# 「琴」单字保守收录：命中的口琴/风琴/琴房仍是乐器演示语境，
# 人名误命中率极低（实测全库 asset 层 0 条误命中）。
PLAY_WORDS: tuple[str, ...] = (
    "吉他", "电吉他", "贝斯", "尤克里里", "钢琴", "架子鼓", "爵士鼓",
    "口琴", "风琴", "提琴", "笛子", "唢呐", "古筝", "琵琶", "二胡",
    "指弹", "弹唱", "弹奏", "练琴", "拨片", "扫弦", "爬格子",
    "solo", "riff", "cover", "unplug",
)

_PLAY_RE = re.compile(
    "|".join(re.escape(w) for w in sorted(PLAY_WORDS, key=len, reverse=True)),
    re.IGNORECASE,
)


def performance_demo_reason(title: str) -> str:
    """标题/话题命中弹奏词面时返回命中的词（可作审计痕），否则空串。"""
    m = _PLAY_RE.search(title or "")
    return m.group() if m else ""


def is_performance_demo(title: str) -> bool:
    """是否弹奏演示类（按标题/话题词面，用户 2026-12-11 拍板）。"""
    return bool(performance_demo_reason(title))
