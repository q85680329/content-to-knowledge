"""购物过滤器：在采集同步阶段跳过纯推销/引流内容，保留测评与知识性内容。

设计原则（来自分类抽检的教训）：
  1. 泛词（推荐/好物/种草/性价比/开箱）**不能单独定罪**——"性价比主板推荐"是
     真知识，"好物分享"可能是护肤教程。误杀不可逆，宁可漏杀。
  2. 只有"明确交易/引流信号"才直接跳过：下单/链接/橱窗/小黄车/领券/私信/addy。
  3. 交易信号 + 无知识信号（教程/测评/对比/避坑/安装/设置）才跳过。
  4. 存量条目永不受影响——过滤器只作用于新进来的 raw_items。

用法：
  from core.shopping_filter import is_promotional, classify_reason
  if is_promotional(title, description, tags): continue
"""
from __future__ import annotations

import re

# 一级信号：出现即判定为推销（明确的交易动作）
# 注意：「私信我/进群」这类引流词不在这里——它们常出现在教程结尾求关注，
# 误杀过「studio one 轨道讲解...私信我」，已降级到 SOFT_SIGNALS。
HARD_SIGNALS = (
    "下单", "小黄车", "橱窗", "领券", "优惠券", "拍下", "链接在", "链接见",
    "扫码购", "购买链接", "同款链接", "点击购买", "去购买", "立即购买",
    "录单", "返现", "佣金", "小黄车下单",
)

# 引流信号：需配合"无知识信号"才定罪（教程结尾常写「私信我」，不能一刀切）
LEAD_SIGNALS = ("私信我", "私信领", "进群", "加微", "加v", "扣1")

# 二级信号：交易意图，需配合"无知识信号"才定罪
SOFT_SIGNALS = (
    "好物分享", "好物推荐", "种草", "平替", "入手", "回购", "值得买",
    "秒杀", "团购", "清仓", "特价", "白菜价", "薅羊毛", "折扣",
)

# 知识信号：出现任一即保留（测评/教程/经验是用户真正要的）
KNOWLEDGE_SIGNALS = (
    "教程", "测评", "实测", "评测", "对比", "避坑", "齐活", "教学",
    "怎么做", "如何", "为什么", "原理", "分享经验", "踩坑", "安装",
    "设置", "配置", "攻略", "测评报告", "讲解", "盘点", "拆解",
)

# 话题标签里的活动名是平台噪声，不作为信号（沿用 plan_structure 的教训）
ACTIVITY_TAGS = (
    "种草计划", "新星计划", "萤火计划", "抖音精选", "创作灵感",
    "小助手", "上热门", "DOU+",
)


def _clean(text: str) -> str:
    for noise in ACTIVITY_TAGS:
        text = text.replace(noise, "")
    return text.lower()


def classify_reason(title: str, description: str = "", tags: list[str] | None = None) -> str:
    """返回跳过原因；空串表示保留。"""
    blob = _clean(" ".join([title, description, " ".join(tags or [])]))
    for signal in HARD_SIGNALS:
        if signal in blob:
            return f"明确交易信号：{signal}"
    if any(s in blob for s in KNOWLEDGE_SIGNALS):
        return ""
    soft = [s for s in (SOFT_SIGNALS + LEAD_SIGNALS) if s in blob]
    if soft:
        return f"推销+无知识信号：{soft[0]}"
    return ""


def is_promotional(title: str, description: str = "", tags: list[str] | None = None) -> bool:
    return bool(classify_reason(title, description, tags))
