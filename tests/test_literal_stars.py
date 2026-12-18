#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""字面星号串的渲染与判定（2026-12-18 H2 误报修复）。

背景：用户跑全量自检看到「H2 正文不用粗体」红了，指向
`ima-export/24-商业与职场-46.md` 里的 `**-**`。查证结果是**误报**：

- 原文（`wps:2fe8a8813a98c7ea` 社报表格模板）自带几十处 `****-**-**`
  —— 那是 HR 表格里表示「年月日」的日期格式占位，不是粗体；
- 摘要是**忠实**复述，不该改内容；
- 真正的毛病在渲染层：Markdown 会把 `****` 当成一对空粗体渲染掉，
  读者只看到「格式：-」，原文信息在渲染时丢失。

修法两条：
  ① core/md_design.escape_literal_stars —— 渲染层把 3+ 连续星号转义成
     字面星号（`\\*`），Obsidian/ima 渲染回 `****`，字面保留；
  ② core/md_design.real_bold_spans —— 守卫层按「粗体内容里至少有一个
     不是 - * | 空白的字符」判定，排除字面星号串。

只转义 3 个及以上：恰好 2 个是合法粗体，语义不同，不能碰。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.md_design import escape_literal_stars, real_bold_spans  # noqa: E402


def test_literal_date_placeholder_is_escaped():
    """WPS 日期占位转义成 Markdown 字面星号（渲染回原样）。"""
    out = escape_literal_stars("社保信息中首次缴纳时间格式为****-**-**")
    assert out == "社保信息中首次缴纳时间格式为\\*\\*\\*\\*-\\*\\*-\\*\\*"
    # 转义后不应再有相邻星号对（否则 Markdown 仍会当粗体渲染掉）
    assert "**" not in out.replace("\\*\\*", "")


def test_real_bold_is_untouched():
    """恰好两个星号是合法粗体，转义不能碰它。"""
    assert escape_literal_stars("**重点**") == "**重点**"
    assert escape_literal_stars("普通文本") == "普通文本"
    assert escape_literal_stars("") == ""


def test_real_bold_spans_detects_emphasis():
    """真粗体要被认出来（守卫要能拦住它）。"""
    assert real_bold_spans("这是**重点**内容") == ["**重点**"]
    assert real_bold_spans("普通文本没有粗体") == []


def test_real_bold_spans_ignores_literal_stars():
    """字面星号串不算粗体——这是本次误报的根因。"""
    assert real_bold_spans("格式：****-**-**") == []
    assert real_bold_spans("格式：****-**-**。") == []
    # 整段都是符号的也不算
    assert real_bold_spans("**-**") == []
    assert real_bold_spans("**|**") == []


def test_bold_inside_literal_run_still_detected():
    """字面串旁边若真有粗体，不能被一起放过。"""
    hits = real_bold_spans("格式：****-**-** 而 **重点** 在这")
    assert hits == ["**重点**"]


def test_escaped_placeholder_passes_guard():
    """转义后的文本过守卫不应报错（渲染层与守卫层口径一致）。"""
    rendered = escape_literal_stars("格式：****-**-**")
    assert real_bold_spans(rendered) == []
