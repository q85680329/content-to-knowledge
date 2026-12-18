"""Excel 公式错误值过滤（P2，2026-12-17 用户拍板）。

背景：WPS 报表里大量单元格是 Excel 公式错误值（`#DIV/0!` `#VALUE!` `#REF!`…），
LLM 抽取「概念」时把它们当成了术语词，于是 `00-导航/概念索引.md` 里出现
`[[#DIV/0!]] ×15`、`[[#VALUE!]] ×14`、`[[#REF!]] ×2` —— 排在「商业与职场」分类
的第 5/8/38 位，点击跳到不存在的概念页，污染检索入口。

做法：**单源过滤函数**，所有消费概念词的地方（build_obsidian 概念层聚合、
条目内「## 概念」区、build_kb 概念渲染）都调它，改一处三处生效。
不依赖 LLM 重抽，也不改库里的历史 concepts 字段——过滤发生在展示/聚合层，
所以存量数据和未来新数据一并被挡住。

纯函数、无 IO、无依赖，便于单测。
"""
from __future__ import annotations

import re

# Excel 公式错误值全集（Excel 常见 8 种 + 扩展）
EXCEL_ERROR_VALUES = frozenset({
    "#DIV/0!",   # 除零
    "#VALUE!",   # 类型不符
    "#REF!",     # 无效引用
    "#NAME?",    # 未知名称
    "#NULL!",    # 空交集
    "#NUM!",     # 数值无效
    "#N/A",      # 值不可用
    "#GETTING_DATA",  # 加载中
    "#SPILL!",   # 溢出区被挡
    "#CALC!",    # 循环引用
    "#FIELD!",   # 字段错误（Power Query）
    "#BLOCKED!", # 外部数据被阻
    "#UNKNOWN!", # 未知错误
    "#CONNECT!", # 连接错误
    "#BUSY!",    # 资源忙
})

# 兜底正则：形如 #XXXX! / #XXXX? 的错误值（防止漏掉新版本 Excel 的错误码）
_RE_EXCEL_ERROR = re.compile(r"^#[A-Z][A-Z0-9_]{1,20}[!?]$")


def is_excel_error(term: str) -> bool:
    """判断一个概念词是否是 Excel 公式错误值。纯函数。"""
    t = (term or "").strip()
    if not t:
        return False
    if t.upper() in EXCEL_ERROR_VALUES:
        return True
    return bool(_RE_EXCEL_ERROR.match(t.upper()))


def filter_concepts(concepts) -> list:
    """过滤掉 Excel 错误值概念，返回原形态的列表（不改动入参）。

    入参可以是 list[dict]（{"term":..., "def":...}）或 list[str]，
    非 dict/非 str 元素原样保留（不误伤别的形态）。
    """
    if not concepts:
        return []
    out = []
    for c in concepts:
        if isinstance(c, dict):
            if is_excel_error(str(c.get("term") or "")):
                continue
        elif isinstance(c, str):
            if is_excel_error(c):
                continue
        out.append(c)
    return out


def filter_concept_terms(terms) -> list:
    """过滤字符串形态的概念词列表。纯函数。"""
    if not terms:
        return []
    return [t for t in terms if not is_excel_error(t)]
