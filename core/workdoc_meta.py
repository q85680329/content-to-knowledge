"""WPS 工作资料档案元数据提取（R227 / G1，2026-12-17）。

原则：**提取不到就留空，不猜**。WPS 报表是档案而不是知识卡，字段服务于
「按系列/期间/部门找原件」，任何猜测都会污染检索，宁可空着让人手填。
纯函数、无 IO、无依赖，便于单测与增量重建。
"""
from __future__ import annotations

import re
from pathlib import Path

# WPS 条目在库里 uid 固定以 wps: 开头（C1 入库口径），这是唯一可靠判据；
# source_url 可能为空或被 display_source 压缩，不作为判据。
WPS_UID_PREFIX = "wps:"

# 子目录（落点）与 frontmatter「档案类别」展示名一一对应
CATEGORY_DIRS = {
    "报表台账": "01-报表台账",
    "合同协议": "02-合同协议",
    "通知制度": "03-通知制度",
    "其他文档": "04-其他文档",
    "待定与空壳": "99-待定与空壳",
}

_RE_PERIOD_YM = re.compile(r"(20\d{2})\s*[.\-/年]\s*(\d{1,2})\s*月?")
_RE_PERIOD_Y = re.compile(r"(20\d{2})\s*年")
_RE_VERSION = re.compile(
    r"[（(]\s*(?:\d{1,4}|[一二三四五六七八九十百]{1,4})\s*[）)]"
    r"|[（(]\s*\d{1,4}\s*$|(?<=\D)\d+$")
_RE_EXT = re.compile(r"\.(xlsx?|docx?|pptx?|pdf|csv|wps|et|txt)$", re.I)
# 部门：只认显式的「X办事处/X分公司/X大区/X办」，不猜单字地名
_RE_DEPT = re.compile(
    r"([\u4e00-\u9fff]{2,6}?(?:办事处|分公司|大区|分公司|办(?![公事])))")


def is_wps_row(row: dict) -> bool:
    """是否 WPS 工作资料条目。uid 前缀是唯一判据。"""
    return str(row.get("uid") or "").startswith(WPS_UID_PREFIX)


def normalize_series(title: str) -> str:
    """去版本号/期号/扩展名后的系列名，用于把同系列不同期串起来。

    例：`(大连)竞赛活动明细表(111.xlsx` → `竞赛活动明细表`；
    `1.xx办事处1月份促费用申请(2)` → `xx办事处1月份促费用申请`。
    去不干净就保留原文（绝不输出空系列名）。
    """
    s = (title or "").strip()
    s = _RE_EXT.sub("", s)
    s = re.sub(r"^[（(]\s*20\d{2}[.年\-/].*?[）)]\s*", "", s)
    s = re.sub(r"^\d+[._、\-]\s*", "", s)
    s = _RE_VERSION.sub("", s)
    # 中文期号后无右括号的残件（如「明细表(111」已被上一行清掉）
    s = re.sub(r"\s+", "", s).strip(" -_")
    if not s or s in ("(", ")", "（", "）"):
        return (title or "无标题").strip()
    return s


def extract_period(title: str) -> str:
    """从标题提取期间：YYYY-MM 或 YYYY；提取不到返回空串。"""
    s = title or ""
    m = _RE_PERIOD_YM.search(s)
    if m:
        month = int(m.group(2))
        if 1 <= month <= 12:
            return f"{m.group(1)}-{month:02d}"
    m = _RE_PERIOD_Y.search(s)
    return m.group(1) if m else ""


def extract_dept(title: str) -> str:
    """从标题提取部门（显式后缀），提取不到返回空串。"""
    m = _RE_DEPT.search(title or "")
    if m:
        dept = m.group(1)
        # 「各办事处」「本公司」这类泛指不是部门名
        if dept and not dept.startswith(("各", "本", "该")):
            return dept
    return ""


def file_ext_of(source_url: str) -> str:
    """从 source_url 取文件扩展名（含点，小写）；取不到返回空串。"""
    if not source_url:
        return ""
    m = _RE_EXT.search(source_url.split("?")[0])
    return m.group(1).lower() if m else ""


def classify_doc(title: str) -> str:
    """档案类别（frontmatter 展示名）。纯关键词，命中优先级 合同 > 通知 > 报表 > 其他。"""
    s = title or ""
    if any(k in s for k in ("合同", "协议", "采购协议", "报价单", "订单")):
        return "合同协议"
    if any(k in s for k in ("通知", "处罚", "规定", "制度", "流程", "签呈")):
        return "通知制度"
    if any(k in s for k in ("统计", "明细", "费用", "工资", "稽核", "台账", "进度",
                            "报表", "汇总", "对比", "申请", "Inventory", "清单")):
        return "报表台账"
    return "其他文档"


def doc_status(chars: int, *, parse_failed: bool = False,
               dup_hint: bool = False) -> str:
    """档案状态：正常 / 空壳 / 解析失败 / 疑似重复。

    dup_hint 由主循环基于「同系列 + 同期」计数注入，本函数不自行跨条目判断。
    优先级：解析失败 > 空壳 > 疑似重复 > 正常。
    """
    if parse_failed:
        return "解析失败"
    if (chars or 0) < 100:
        return "空壳"
    if dup_hint:
        return "疑似重复"
    return "正常"


def workdoc_meta(title: str, source_url: str, chars: int, *,
                 parse_failed: bool = False, dup_hint: bool = False) -> dict:
    """一次性取出全部档案字段，供 build_note 写入 frontmatter。"""
    category = classify_doc(title)
    status = doc_status(chars, parse_failed=parse_failed, dup_hint=dup_hint)
    return {
        "档案类别": category,
        "类别目录": CATEGORY_DIRS[category if status == "正常" else
                              ("待定与空壳" if status in ("空壳", "解析失败") else category)],
        "系列": normalize_series(title),
        "期间": extract_period(title),
        "部门": extract_dept(title),
        "文件格式": file_ext_of(source_url),
        "档案状态": status,
    }
