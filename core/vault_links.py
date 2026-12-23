"""Vault 实物链接索引（A1/A2/K3 共用单一口径，只读）。

用途：
- uid_to_no(vault)：从 Obsidian 笔记 frontmatter 扫 uid → aliases 里的编号，
  供简报/工具清单生成 [[编号|短标题]] 双链。编号由 bk.plan 决定，不能靠
  items.bucket 或 seq 段位反推（审查禁错清单 G17）。
- concept_names(vault)：04-概念/ 的实际概念页名集合，供条目正文正链与
  工具清单着色，防悬空双链（不存在的概念页不链）。
- concept_key(term)：概念聚合键，与 build_obsidian.concept_key 同口径。

纯只读、无网络、不写 vault；vault 不存在时返回空集，调用方降级纯文本。
"""
from __future__ import annotations

import re
from pathlib import Path

DEFAULT_VAULT = Path("F:/Obsidian仓库")

_UID_RE = re.compile(r'^uid:\s*"?([^"\n]+)"?\s*$', re.M)
_ALIASES_RE = re.compile(r'^aliases:\s*\[([^\]]*)\]', re.M)
_NOTE_DIRS = ("01-收藏", "02-待判断", "04-工作资料", "98-已归档")


def concept_key(term: str) -> str:
    """聚合键：纯 ASCII 词大小写不敏感（Agent/agent 同键），其余原样。"""
    t = (term or "").strip()
    return t.lower() if t.isascii() else t


def uid_to_no(vault: Path = DEFAULT_VAULT) -> dict[str, str]:
    """扫 vault 正文笔记 frontmatter，返回 uid → no（如 17-3691）。"""
    root = Path(vault) / "10-知识库"
    out: dict[str, str] = {}
    for sub in _NOTE_DIRS:
        base = root / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*.md"):
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:900]
            except OSError:
                continue
            m_uid = _UID_RE.search(head)
            if not m_uid:
                continue
            m_al = _ALIASES_RE.search(head)
            if not m_al:
                continue
            no = m_al.group(1).split(",")[0].strip().strip('"\'')
            if no:
                out[m_uid.group(1).strip()] = no
    return out


def concept_names(vault: Path = DEFAULT_VAULT) -> dict[str, str]:
    """返回 {concept_key(页名): 页名}，只认 04-概念/ 下实际存在的页。"""
    base = Path(vault) / "10-知识库" / "04-概念"
    if not base.is_dir():
        return {}
    return {concept_key(p.stem): p.stem for p in base.glob("*.md")}


def strip_wikilinks(text: str) -> str:
    """投递到 ima 前把双链还原成纯文本（ima 不渲染 [[...]]）。"""
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    return re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)


# R306：输出层标点标准化前的技术片段保护清单（借鉴公开插件规则，
# 仅作用于派生文本，绝不修改源 .md 与生产库）。顺序：代码 > 链接 > 邮箱 >
# 数学 > 函数调用 > 浮点数；命中片段以 \x00n\x00 占位，处理完原样还原。
TECHNICAL_SPAN_RE = re.compile(
    r"`[^`\n]+`"
    r"|https?://[^\s<>\"'）)]+"
    r"|[\w.+-]+@[\w.-]+\.\w+"
    r"|\$[^$\n]+\$"
    r"|\b[A-Za-z_]\w*\([^()\n]*\)"
    r"|\b\d+\.\d+\b"
)


def protect_technical_spans(text: str) -> tuple[str, list[str]]:
    """把代码/URL/邮箱/数学/函数调用/浮点数替换为占位符，返回 (masked, spans)。"""
    spans: list[str] = []

    def _sub(m: re.Match) -> str:
        spans.append(m.group(0))
        return f"\x00{len(spans) - 1}\x00"

    return TECHNICAL_SPAN_RE.sub(_sub, text or ""), spans


def restore_technical_spans(text: str, spans: list[str]) -> str:
    """把占位符还原为原始技术片段。"""
    for i, raw in enumerate(spans):
        text = text.replace(f"\x00{i}\x00", raw)
    return text
