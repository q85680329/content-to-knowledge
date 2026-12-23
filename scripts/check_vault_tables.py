#!/usr/bin/env python
"""R306：Obsidian vault Markdown/HTML 表格结构只读检查（纯函数 + 全库扫描）。

借鉴公开 Skill `obsidian-compact-layout` 的 `check_obsidian_table.py` 检查口径，
并接入本项目既有体系：
  - `scripts/vault_health_report.py`（M5 体检第 5 项）
  - `scripts/selfcheck.py` Q306 守卫
  - `99-规则/排版规范.md` 表格条款

只做只读检查，不改任何笔记、不写生产库。检查项：
  1. Markdown 表格：表头/分隔行/数据行列数一致、分隔行格式合法
  2. Markdown 表格：表内空行导致表格被 Obsidian 断开
  3. HTML 表格：<table>/<tr>/<td>/<th> 标签闭合、块内无空行
  4. 列对齐约定：数值列独占时分隔行应含 `---:`（规范抽样项，由守卫单独断言）
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_obsidian as bo  # noqa: E402

DEFAULT_VAULT = bo.VAULT
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
SPLIT_PIPE_RE = re.compile(r"(?<!\\)\|")
WIKILINK_RE = re.compile(r"\[\[[^\]]*\]\]")
HTML_TAG_RE = re.compile(r"<(/?)(table|tr|td|th)\b[^>]*>", re.I)


def _cells(line: str) -> list[str]:
    """按未转义 | 切分一行表格，去掉首尾外框。

    Obsidian 表格内 [[链接|别名]] 的竖线属于双链语法而非列分隔，先占位保护。
    """
    s = line.strip()
    s = WIKILINK_RE.sub(lambda m: m.group(0).replace("|", "\x00"), s)
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    return [c.strip().replace("\x00", "|") for c in SPLIT_PIPE_RE.split(s)]


def _is_separator(line: str) -> bool:
    cells = _cells(line)
    return bool(cells) and all(SEP_CELL_RE.match(c) for c in cells)


def _strip_fences(lines: list[str]) -> list[str]:
    """把代码块内容替换为等长空行，避免代码里的 | 被误判为表格。"""
    out: list[str] = []
    fence: str | None = None
    for line in lines:
        m = FENCE_RE.match(line)
        if fence is None and m:
            fence = m.group(1)[0]
            out.append("")
            continue
        if fence is not None:
            out.append("")
            if m and m.group(1)[0] == fence:
                fence = None
            continue
        out.append(line)
    return out


def check_text(text: str, rel: str = "") -> tuple[int, list[dict]]:
    """检查单篇 md 的表格结构，返回 (markdown 表格数, 问题列表)。"""
    raw_lines = text.splitlines()
    lines = _strip_fences(raw_lines)
    issues: list[dict] = []
    table_count = 0
    i = 0
    n = len(lines)

    while i < n:
        if not lines[i].lstrip().startswith("|"):
            i += 1
            continue
        start = i
        block: list[int] = []
        while i < n and lines[i].lstrip().startswith("|"):
            block.append(i)
            i += 1
        # OCR 噪声行（如裸 "||"）全为空单元格，不是表格
        if not any(_cells(lines[block[0]])):
            continue
        table_count += 1
        if len(block) < 2:
            issues.append({"file": rel, "kind": "md_no_separator", "line": start + 1,
                           "detail": "表格缺少分隔行"})
            continue
        if not _is_separator(lines[block[1]]):
            issues.append({"file": rel, "kind": "md_bad_separator", "line": block[1] + 1,
                           "detail": "第二行不是合法分隔行"})
            continue
        cols = len(_cells(lines[block[0]]))
        for ln in block[1:]:
            c = len(_cells(lines[ln]))
            if c != cols:
                issues.append({"file": rel, "kind": "md_col_mismatch", "line": ln + 1,
                               "detail": f"列数 {c} ≠ 表头 {cols}"})
        # 表格被空行断开：紧接空行后又出现 | 行，且中间没有其他内容
        j = i
        while j < n and not lines[j].strip():
            j += 1
        if j > i and j < n and lines[j].lstrip().startswith("|"):
            issues.append({"file": rel, "kind": "md_blank_inside", "line": i + 1,
                           "detail": "表格内空行导致后续行被断开"})
        # 检查是否存在未转义的裸 | 被当列分隔（列数不一致已覆盖）与分隔行合法性
        sep_cols = len(_cells(lines[block[1]]))
        if sep_cols != cols:
            issues.append({"file": rel, "kind": "md_sep_col_mismatch", "line": block[1] + 1,
                           "detail": f"分隔行列数 {sep_cols} ≠ 表头 {cols}"})

    # HTML 表格：标签闭合 + 块内空行
    text_lines = _strip_fences(raw_lines)
    tags = Counter()
    for idx, line in enumerate(text_lines, 1):
        for closing, name in HTML_TAG_RE.findall(line):
            tags[(name.lower(), bool(closing))] += 1
    for name in ("table", "tr", "td", "th"):
        op, cl = tags[(name, False)], tags[(name, True)]
        if op != cl:
            issues.append({"file": rel, "kind": "html_unclosed", "line": 0,
                           "detail": f"<{name}> {op} 个 / </{name}> {cl} 个"})
    if tags[("table", False)]:
        for idx, line in enumerate(text_lines):
            if re.search(r"<table\b", line, re.I):
                k = idx + 1
                while k < len(text_lines) and not re.search(r"</table>", text_lines[k], re.I):
                    if not text_lines[k].strip():
                        issues.append({"file": rel, "kind": "html_blank_inside", "line": k + 1,
                                       "detail": "HTML 表格内空行会破坏 Obsidian 渲染"})
                        break
                    k += 1
    return table_count, issues


def scan_vault(vault: Path = DEFAULT_VAULT) -> dict:
    """全库只读扫描，返回 {files, tables, issues, by_kind}。"""
    vault = Path(vault)
    files = 0
    tables = 0
    issues: list[dict] = []
    if not vault.is_dir():
        return {"files": 0, "tables": 0, "issues": issues, "by_kind": {}}
    for p in sorted(vault.rglob("*.md")):
        rel = str(p.relative_to(vault))
        if rel.startswith((".obsidian/", ".trash/", ".git/")):
            continue
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files += 1
        c, errs = check_text(t, rel)
        tables += c
        issues.extend(errs)
    return {"files": files, "tables": tables, "issues": issues,
            "by_kind": dict(Counter(x["kind"] for x in issues))}


def main() -> int:
    r = scan_vault()
    print(f"扫描 {r['files']} 篇 md / {r['tables']} 张表格；结构问题 {len(r['issues'])} 处")
    for k, v in sorted(r["by_kind"].items()):
        print(f"  {k}: {v}")
    for x in r["issues"][:20]:
        print(f"  - {x['file']}:{x['line']} [{x['kind']}] {x['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
