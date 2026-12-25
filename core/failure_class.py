"""Q50（2026-12-05）：失败三分类。

**为什么需要**：此前失败只有「可重试 / 终态」两分，但实际有三类完全不同的
失败，混在一起会让流水线做无用功：

| 类别 | 含义 | 该怎么办 |
|---|---|---|
| `throttled` **限流** | 抖音风控限流（取地址失败、429、空响应） | **退避后重试**——等一会儿就好 |
| `transient` **临时故障** | 网络抖动、模型超时、浏览器崩了 | **立即重试**——通常下次就好 |
| `terminal` **终态失败** | 视频文件不在、格式不支持、内容本身不可用 | **不要重试**——重试一万次也是这个结果 |

第三类是关键：一条「视频已删」的条目如果被当成可重试，守护每轮都会重跑它，
永远「无进展」——队列排不空，流水线卡死。

实测数据（本次）：转录失败 417 条里 **411 条是限流**（取地址失败），
只有 6 条是下载失败（临时）。而摘要失败里 1 条是「ASR 重复退化」——
那是**终态**（内容本身没救了），重试无意义。

判定靠**错误文本的特征**，因为失败原因都写在 `error` 字段里。
新增错误类型时记得在这里加规则，否则会被归到 unknown。
"""

from __future__ import annotations

import re

# 限流特征：风控、HTTP 429、too many、rate limit、稍后重试
# 【R347】裸 "429" 会误伤正文补抓的「提升不足（现 429 字）」，故收紧到 HTTP 上下文。
_THROTTLE_PATTERNS = (
    "风控", "限流", "rate limit", "too many",
    "http 429", "status 429", "429 too many", "稍后重试",
    "retry later", "被限制", "访问频繁",
)

# 正文补抓的质量结论（「现 429 字」「仅 0 字」）：既不是限流也不是下载故障，
# 属源正文可用性问题，交人工确认（unknown），不冒充可自动重试的 transient。
_BODY_QUALITY_MARKERS = ("提升不足", "未取到有效正文")

# 临时故障特征：超时、网络、连接、下载失败、崩溃
_TRANSIENT_PATTERNS = (
    "timeout", "timed out", "超时", "网络", "connection", "连接",
    "reset", "broken pipe", "浏览器", "browser", "崩溃", "crash",
    "temporarily", "临时", "下载失败", "download", "retry",
)

# 终态特征：文件不在、已删、不支持、格式错、无法解码、内容为空
_TERMINAL_PATTERNS = (
    "不存在", "已删除", "已失效", "不支持", "unsupported", "格式",
    "无法解码", "解码失败", "文件缺失", "404", "invalid data",
    "moov atom", "内容为空", "重复退化", "no such file", "not found",
    "corrupt", "不可用",
)

# 三类的中文名（写进 note / 报告里给人看）
CATEGORY_CN = {
    "throttled": "限流（退避后可重试）",
    "transient": "临时故障（立即重试）",
    "terminal": "终态失败（重试无意义）",
    "unknown": "未知（按临时故障处理）",
}


def classify_failure(error: str) -> str:
    """把错误文本分类。返回 throttled / transient / terminal / unknown。

    unknown 按 transient 处理（立即重试）——**宁可多重试几次，也不要把
    可能只是网络抖动的失败当成终态丢掉**。终态判定要保守。
    """
    text = (error or "").lower()
    if not text.strip():
        return "unknown"
    # 终态优先：它的特征更明确，误判代价更大（丢掉内容）。
    for pat in _TERMINAL_PATTERNS:
        if pat in text:
            return "terminal"
    # 正文补抓的质量结论优先于限流/临时判据（避免「现 429 字」被当成 HTTP 429）。
    for pat in _BODY_QUALITY_MARKERS:
        if pat in text:
            return "unknown"
    for pat in _THROTTLE_PATTERNS:
        if pat in text:
            return "throttled"
    for pat in _TRANSIENT_PATTERNS:
        if pat in text:
            return "transient"
    return "unknown"


def should_retry(error: str, attempts: int, max_attempts: int = 3) -> bool:
    """这条失败还该不该重试。

    - 终态 → 永不重试（这是让队列能排空的关键）
    - 其他 → 尝试次数没到上限就重试
    """
    cat = classify_failure(error)
    if cat == "terminal":
        return False
    return attempts < max_attempts


def backoff_seconds(category: str, attempt: int,
                     base: float = 60.0, cap: float = 1800.0) -> float:
    """退避时长（秒）。

    限流要等得久（指数退避），临时故障等一下就行。
    """
    attempt = max(1, int(attempt))
    if category == "throttled":
        # 指数退避：60s → 120s → 240s … 上限 30 分钟
        return min(cap, base * (2 ** (attempt - 1)))
    if category == "terminal":
        return 0.0
    # 临时故障：短退避 + 抖动
    import random
    return min(cap, base / 4) * random.uniform(0.8, 1.4)


def describe(error: str) -> str:
    """给报告用的一句话说明。"""
    cat = classify_failure(error)
    return CATEGORY_CN.get(cat, CATEGORY_CN["unknown"])
