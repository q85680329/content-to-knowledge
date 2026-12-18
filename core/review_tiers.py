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

from core.hallucination import drift_only_note  # noqa: E402  2026-12-07 分档对齐 R23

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

# 【2026-12-07 用户连举四例】措辞/专名近义差异，不是事实编造：
#   电影十佳→「释迦个人」（ASR 专名听错，摘要照抄）
#   剪映 Adult Skill→「剪映插件」（同一东西的换名）
#   75 家大模型→「75 家厂商」（概括粒度差异，模型自己写「编造风险」）
#   20 个工具→「2 个」（ASR「二四」被纠错改错）
# 判据取「判定文字里明确承认是识别/措辞问题」的强特征，命中即降 A；
# 同时排除「主题完全不符」这类真编造，避免过度放行。
_WORDING_HINTS = (
    "极可能是语音识别错误", "语音识别错误", "误读为", "错误归因",
    "编造风险", "而非通用的", "属于过度解读", "但原文仅表述",
    "未明确界定", "未明确提及", "整体事实陈述不忠实",
)
_HARD_FABRICATION_HINTS = (
    "完全未出现", "毫无关联", "主题不符", "与原文主题",
    "毫无依据", "凭空", "杜撰",
)


def wording_only_note(faith_note: str) -> bool:
    """忠实度疑点是否只是措辞/专名近义差异（可自动放行），而非真编造。

    保守口径：必须命中强特征词，且不含硬编造特征。宁可留在 B 档让人
    扫一眼，也不把「摘要与原文讲的不是一件事」这种真问题放过去。
    """
    n = faith_note or ""
    if not n:
        return False
    if any(h in n for h in _HARD_FABRICATION_HINTS):
        return False
    return any(h in n for h in _WORDING_HINTS)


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
        # 【2026-12-07 分档对齐 R23】纯软信号（数字漂移 / 采样投票）不占
        # 「必须人看」：build_kb 用 drift_only_note() 判它们留主卷只打提示，
        # 复核队列此前无条件把所有 halluc suspect 升 C，两套口径打架
        # （实测 C 档 173 条里 148 条是纯数字漂移，卷里其实都在主卷）。
        # 判据直接复用同一个函数，避免再写一套规则。
        if not drift_only_note(halluc_note or ""):
            return TIER_MUST, "转录疑似幻觉（正文本身可疑，含硬证据）"
    # 【2026-12-09 体检修复】原判「polish_status='rejected' 无条件升 C，
    # 理由可能改坏了原文」与定义相反：polish_transcript 的 rejected 是
    # 「质量闸门不通过，保留原文不纠错」的终态，原文根本没被改。
    # 实测 18 条仅因 rejected 被升「必须人看」，既无 faith 疑点也无幻觉，
    # 与 build_kb 的主卷提示口径打架。改为与幻觉同构：只在 rejected
    # 叠加其他疑点（faith/halluc）时才升 C，纯 rejected 不占人工。
    if (polish_status or "") == "rejected" and (faith_status or "") == "suspect":
        return TIER_MUST, "纠错被拒且摘要存疑（需核对原文是否被误改）"
    # 【2026-12-07 修】原先 `"数字" in notes` 会把任何含数字的正常笔记
    # （4060Ti / 6 倍 / 20 个工具）都升成 C，且数字漂移按 R23 属软提示。
    # 移除「数字类直通 C」，交给下面 B / A 档按疑点性质处理。
    if "完全未出现" in notes or "毫无关联" in notes or "主题" in notes and "不符" in notes:
        return TIER_MUST, "摘要与原文主题不符"

    # —— B 档：建议人看 ——
    if (faith_status or "") == "suspect":
        # 【2026-12-07 用户连举四例】ASR 专名听错 / 措辞粒度差异，
        # 判定文字自己已写明「语音识别错误 / 误读为 / 而非通用的」，
        # 却仍被丢进人工复核队列。这类降到 A 档（可批量放行）。
        # 判据保守：命中硬编造特征（主题不符/凭空杜撰）的不降。
        if wording_only_note(faith_note or ""):
            return TIER_AUTO, "措辞/专名近义差异，非事实编造，可批量放行"
        if any(h in notes for h in _HOMOPHONE_HINTS):
            return TIER_QUICK, "疑点疑似同音/近音错字"
        if notes:
            return TIER_QUICK, "摘要有一处具体疑点"
        return TIER_QUICK, "摘要存疑但无具体疑点"

    # —— A 档：高置信度误判 ——
    if (keep_status or "") == "keep":
        return TIER_AUTO, "价值过滤已判保留，疑点大概率是误伤"
    return TIER_AUTO, "仅另一层标记，规则层已判干净"


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=分档统计真相源 scripts/upload_review_queue.py（同判据副本）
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
