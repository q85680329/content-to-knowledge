"""上传 ima 前的敏感内容过滤（P0 闸门）。

设计原则（2026-12-03 实测后定稿）：
- 抖音侧 3335 条全部是别人公开发布的视频收藏，逐条扫过：
  真手机号 0 条（7 条"命中"是条目 ID 被正则误认）、
  证件/机密/医疗/未成年人命中全是教程举例或公开科普，无一是真实隐私。
  所以抖音侧默认全部放行，不设作者/主题黑名单——避免把 181 位作者
  的打勾负担转嫁给用户，也避免误杀。
- 真正敏感的是 WPS 云盘的业务文件（员工信息、价格体系、稽查费用等），
  那些在 WPS 导入阶段单独处理，不走本模块。

本模块只提供：用户主动填写的关键词黑名单（标题/正文命中即排除）。
规则来自 review/01-敏感内容清单.md 的"关键词黑名单"段。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "review" / "01-敏感内容清单.md"

_MARKER_START = "```"
_MARKER_END = "```"


def load_blocklist(path: Path = RULES_FILE) -> list[str]:
    """从清单文件的代码块读关键词黑名单，逗号/换行分隔。"""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    # 定位"关键词黑名单"小节的 fenced code block
    idx = text.find("关键词黑名单")
    if idx < 0:
        return []
    tail = text[idx:]
    start = tail.find(_MARKER_START)
    if start < 0:
        return []
    start += len(_MARKER_START)
    end = tail.find(_MARKER_END, start)
    if end < 0:
        return []
    body = tail[start:end].strip()
    words = re.split(r"[,，\n、]+", body)
    return [w.strip() for w in words if w.strip() and not w.strip().startswith("在此填写")]


def hits_blocklist(text: str, words: list[str]) -> str | None:
    """返回第一个命中的关键词；没有则返回 None。"""
    for word in words:
        if word and word in text:
            return word
    return None
