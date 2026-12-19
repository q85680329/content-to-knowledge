"""公众号正文「显著提升才覆盖」的判据（单一真相源）。

【为什么需要】
R264（2026-12-19）审查发现同一判据被写了两遍：
  scripts/enrich_retry.py        MIN_GAIN = 100 / MIN_RATIO = 1.5
  scripts/refresh_wxfav_bodies.py  MIN_GAIN = 100 / MIN_RATIO = 1.5

两条链路都做同一件事——「重新抓到的正文是否显著更好，好到值得覆盖原正文」，
但阈值与判据各写一份。更糟的是自检守卫 Q192/Q197 直接断言
`"MIN_GAIN = 100" in <文件>`，把「双写」这个状态固化成了标准。

后果：阈值要改时必须同步两个脚本 + 两处守卫断言，漏一处就出现两条链路
判据不一致——一条覆盖了原文、另一条没覆盖，用户看到的是「同一篇文章在两个
入口行为不同」。禁错清单铁律 0.4：同一事实只许一处表述。

【判据含义】
新正文必须**同时**满足「绝对长度提升 ≥ MIN_GAIN」与「相对长度提升 ≥ MIN_RATIO」：

    b >= a + MIN_GAIN   且   b >= a * MIN_RATIO

纯图片页、验证页、摘要页、标题回显都过不了这关（长度几乎不变）。
两个条件缺一不可：只看绝对值会让「原文 0 字 → 抓到 100 字」这种噪声覆盖
空条目；只看相对值会让「原文 50 字 → 抓到 100 字」（相对翻倍但绝对仍很少）
也覆盖。
"""
from __future__ import annotations

# 新正文至少要比旧正文长多少字才值得覆盖。
MIN_GAIN = 100
# 新正文至少要是旧正文的几倍才值得覆盖。
MIN_RATIO = 1.5


def is_improvement(old: str, new: str) -> bool:
    """新正文是否显著优于旧正文（值得覆盖）。

    Args:
        old: 现有正文。
        new: 重新抓到的正文。

    Returns:
        True=新正文显著更好，可以覆盖。
    """
    a, b = len(old or ""), len(new or "")
    return b >= a + MIN_GAIN and b >= a * MIN_RATIO
