#!/usr/bin/env python
"""Markdown 报告的统一排版规范。

为什么要有这个模块
------------------
本项目会生成十几份 md 报告（进度、质检、修复结果、磁盘预算…）。
各脚本各写各的格式，久了就会出现：标题里混着 hashtag 噪声、
几百条清单平铺、表格没有对齐、代码块没语言标记、手机上看不清。

这个模块提供统一的排版原语，让所有报告长成一个样：

    标题层级    一级=报告名，二级=大块，三级=子块，四级及以下用列表
    摘要区      报告开头固定一段「更新时间 / 口径 / 一句话结论」
    表格        表头 + 分隔行 + 对齐；长文本列自动截断
    清单        每条一行，标题清洗（去 hashtag、去尾部竖线作者）
    代码块      始终带语言标记，便于语法高亮
    结论区      报告末尾固定一段「接下来该做什么」

用起来：
    from core.md_report import Report
    r = Report("数字漂移修复报告", summary="修了 37 条")
    r.section("修复明细")
    r.table(["条目", "原因"], [["a", "b"]])
    r.write(Path("output/xxx.md"))
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# 标题里的噪声：抖音标签、话题符号、尾部「｜作者」
_HASHTAG = re.compile(r"#[^\s#｜|]+")
_AT_MENTION = re.compile(r"@\S+")
_TRAILING_AUTHOR = re.compile(r"\s*[｜|]\s*[^\s｜|]{1,20}\s*$")
_WS = re.compile(r"[ \t]+")


def clean_title(raw: str, max_len: int = 48) -> str:
    """清洗标题：去 hashtag、去 @提及、去尾部作者、压空白、限长。"""
    text = raw or ""
    text = _HASHTAG.sub("", text)
    text = _AT_MENTION.sub("", text)
    # 连续去尾部作者（有的标题是「… ｜作者 ｜作者」）
    for _ in range(3):
        new = _TRAILING_AUTHOR.sub("", text).strip()
        if new == text:
            break
        text = new
    text = _WS.sub(" ", text).strip(" ｜|")
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text or "（无标题）"


def escape_cell(text: str, max_len: int = 60) -> str:
    """表格单元格转义：竖线转义、换行压平、超长截断。"""
    t = str(text if text is not None else "").replace("|", "\\|")
    t = t.replace("\r", " ").replace("\n", " ").strip()
    t = _WS.sub(" ", t)
    if len(t) > max_len:
        t = t[: max_len - 1].rstrip() + "…"
    return t


@dataclass
class Report:
    """一份 Markdown 报告的构建器。"""

    title: str
    summary: str = ""
    updated_at: str = ""
    lines: list[str] = field(default_factory=list)
    footer: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.updated_at:
            self.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    # ---------------------------------------------------------- 结构

    def h1(self, text: str) -> "Report":
        self.lines.append(f"# {text}")
        self.lines.append("")
        return self

    def h2(self, text: str) -> "Report":
        self.lines.append(f"## {text}")
        self.lines.append("")
        return self

    def h3(self, text: str) -> "Report":
        self.lines.append(f"### {text}")
        self.lines.append("")
        return self

    def para(self, text: str) -> "Report":
        self.lines.append(text)
        self.lines.append("")
        return self

    def quote(self, text: str) -> "Report":
        """引用块——用于放口径说明、更新时间。"""
        self.lines.append(f"> {text}")
        self.lines.append("")
        return self

    def bullets(self, items: list[str], *, ordered: bool = False) -> "Report":
        for i, item in enumerate(items, 1):
            marker = f"{i}." if ordered else "-"
            self.lines.append(f"{marker} {item}")
        self.lines.append("")
        return self

    def blank(self) -> "Report":
        self.lines.append("")
        return self

    # ---------------------------------------------------------- 表格

    def table(self, headers: list[str], rows: list[list[str]],
              *, max_cell: int = 60) -> "Report":
        """输出一个 markdown 表格。表头与分隔行必给，保证渲染正常。"""
        if not headers:
            return self
        self.lines.append("| " + " | ".join(escape_cell(h, 40) for h in headers) + " |")
        self.lines.append("| " + " | ".join("---" for _ in headers) + " |")
        for row in rows:
            cells = [escape_cell(c, max_cell) for c in row]
            cells += [""] * (len(headers) - len(cells))
            self.lines.append("| " + " | ".join(cells[: len(headers)]) + " |")
        self.lines.append("")
        return self

    # DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=报表段落旧助手；现行 clean_title/escape_cell
    def list_section(self, title: str, items: list[str],
                     *, limit: int = 50, cleaner: bool = True) -> "Report":
        """清单区：标题一行一条，超过 limit 只给前 N 条并注明总数。"""
        self.h2(title)
        if not items:
            self.lines.append("- 无 ✅")
            self.lines.append("")
            return self
        shown = items[:limit]
        for item in shown:
            if cleaner:
                # 形如 "标题｜作者｜原因：xxx" → 只清洗标题段
                head, sep, tail = item.partition("｜")
                if sep and "原因" in item:
                    self.lines.append(f"- **{clean_title(head)}**｜{tail}")
                else:
                    self.lines.append(f"- {clean_title(item)}")
            else:
                self.lines.append(f"- {item}")
        if len(items) > limit:
            self.lines.append(f"- …（共 {len(items)} 条，只列前 {limit} 条）")
        self.lines.append("")
        return self

    def code(self, text: str, lang: str = "text") -> "Report":
        self.lines.append(f"```{lang}")
        self.lines.append(text.rstrip())
        self.lines.append("```")
        self.lines.append("")
        return self

    def kv_block(self, pairs: list[tuple[str, str]]) -> "Report":
        """键值块——用列表而不是表格，手机上更易读。"""
        for k, v in pairs:
            self.lines.append(f"- **{k}**：{v}")
        self.lines.append("")
        return self

    # ---------------------------------------------------------- 输出

    def next_steps(self, steps: list[str]) -> "Report":
        self.h2("接下来该做什么")
        self.bullets(steps, ordered=True)
        return self

    def render(self) -> str:
        head = [f"# {self.title}", ""]
        head.append(f"> 更新于 {self.updated_at}")
        if self.summary:
            head.append(">")
            head.append(f"> {self.summary}")
        head.append("")
        body = "\n".join(self.lines).rstrip()
        tail = ""
        if self.footer:
            tail = "\n\n---\n\n" + "\n".join(self.footer).rstrip() + "\n"
        return "\n".join(head) + "\n" + body + "\n" + tail

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render(), encoding="utf-8")
        return path


if __name__ == "__main__":
    # 自检：清洗与转义
    assert clean_title("AI工具实测 #AI #人工智能 @作者") == "AI工具实测"
    assert clean_title("视频标题 ｜某某博主") == "视频标题"
    assert escape_cell("a|b\nc") == "a\\|b c"
    print("md_report 自检通过")
