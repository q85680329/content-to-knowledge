"""Q69（2026-12-05）：复核队列三级分级。

**问题**：复核队列只有 ok/suspect 二元，1015 条待复核等于「事实上放弃复核」——
人面对一千条同质的疑点，一个都不会看。

**分级口径**（按「疑点的性质」而不是「疑点的数量」）：

| 档 | 名称 | 判据 | 默认决策 |
|---|---|---|---|
| **A** | 高置信度误判 | 规则层已经放过（faith_status='ok' 或 halluc='clean'），但被另一层标了；或同音归一规则能解释 | **自动放行**（人工抽查即可） |
| **B** | 建议人看 | 单一疑点、指向具体词句、疑似同音错字 | **人看一眼**，多数是放行 |
| **C** | 必须人看 | 幻觉标记 / 数字漂移 / 摘要与原文主题完全不符 | **必须逐条判断** |

**分级的意义**：首页默认只显示 C 档（「必须人看」）。A 档批量放行，
B 档快速扫一眼。这样每天真正要人处理的是几十条，不是上千条。

**为什么不能只靠「疑点数量」分级**：一条有 5 个编造点但全是同音错字，
比一条只有 1 个编造点但原文完全对不上，更不需要人看。
"""

from __future__ import annotations

import re

# 档位常量
TIER_AUTO = "A"      # 高置信度误判：可自动放行
TIER_QUICK = "B"     # 建议人看
TIER_MUST = "C"      # 必须人看

TIER_CN = {
    TIER_AUTO: "高置信度误判（可自动放行）",
    TIER_QUICK: "建议人看",
    TIER_MUST: "必须人看",
}

# 「疑似同音/近音」的特征词——这些疑点多半是 ASR 错字，不是编造。
_HOMOPHONE_HINTS = (
    "同音", "近音", "拼写", "错别字", "写法", "简称", "全称", "大小写",
    "英文", "中文", "译名", "音译", "缩写",
)

# 「数字类」疑点——数字编造比用词编造严重（数字会直接误导人）
_NUMBER_HINT = re.compile(r"\d")


def classify_tier(
    *,
    faith_status: str = "",
    faith_note: str = "",
    halluc_status: str = "",
    halluc_note: str = "",
    polish_status: str = "",
    keep_status: str = "",
) -> tuple[str, str]:
    """判定疑点档位。返回 (档位, 理由)。

    档位判定按「严重性」从高到低：
    1. 幻觉标记（转录本身可疑）→ C 档
    2. 数字漂移 → C 档（数字会直接误导）
    3. 摘要主题完全不符（原文与摘要讲的不是一件事）→ C 档
    4. 摘要 suspect 但疑点像同音错字 → B 档
    5. 只有摘要 suspect，疑点具体但不像错字 → B 档
    6. 已被规则层放过（另一层标的）→ A 档
    """
    notes = f"{faith_note} {halluc_note}".strip()

    # —— C 档：必须人看 ——
    if (halluc_status or "") == "suspect":
        return TIER_MUST, "转录疑似幻觉（正文本身可疑）"
    if (polish_status or "") == "rejected":
        return TIER_MUST, "纠错被拒（可能改坏了原文）"
    if "数字" in notes or _NUMBER_HINT.search(notes) and "漂移" in notes:
        return TIER_MUST, "数字类疑点（会直接误导人）"
    if "完全未出现" in notes or "毫无关联" in notes or "主题" in notes and "不符" in notes:
        return TIER_MUST, "摘要与原文主题不符"

    # —— B 档：建议人看 ——
    if (faith_status or "") == "suspect":
        if any(h in notes for h in _HOMOPHONE_HINTS):
            return TIER_QUICK, "疑点疑似同音/近音错字"
        if notes:
            return TIER_QUICK, "摘要有一处具体疑点"
        return TIER_QUICK, "摘要存疑但无具体疑点"

    # —— A 档：高置信度误判 ——
    if (keep_status or "") == "keep":
        return TIER_AUTO, "价值过滤已判保留，疑点大概率是误伤"
    return TIER_AUTO, "仅另一层标记，规则层已判干净"


def tier_summary(rows: list[dict]) -> dict[str, int]:
    """统计各档数量。"""
    out = {TIER_AUTO: 0, TIER_QUICK: 0, TIER_MUST: 0}
    for r in rows:
        tier, _ = classify_tier(
            faith_status=r.get("faith_status") or "",
            faith_note=r.get("faith_note") or "",
            halluc_status=r.get("halluc_status") or "",
            halluc_note=r.get("halluc_note") or "",
            polish_status=r.get("polish_status") or "",
            keep_status=r.get("keep_status") or "",
        )
        out[tier] = out.get(tier, 0) + 1
    return out
