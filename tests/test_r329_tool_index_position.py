"""R329（V4）：工具清单回归「提及频次统计表」定位，保留有效双链、不造空壳概念页。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402
NOTE = "定位：本表是提及频次统计"
CONCEPT_DIR = bo.VAULT / "10-知识库" / "04-概念"


def test_enhance_tool_index_adds_position_note_and_is_idempotent():
    src = (
        "# 我收藏里提到的工具清单\n\n"
        "> 已生成摘要的 10 条中，2 条明确提到了具体工具。\n"
        "> 生成于 2026-12-25 13:00 · 源：抖音收藏\n\n"
        "| 工具 | 提及条数 | 主要出现在 | 视频里用来做什么 |\n"
        "|---|---|---|---|\n"
        "| Agent | 5 | AI与编程（5） | 自动调用工具 |\n"
        "| 无概念工具 | 3 | AI与编程（3） | 生成图片 |\n"
    )
    out = bo._enhance_tool_index_vault(src, {"agent": "Agent"})
    assert out.count(NOTE) == 1
    assert "| [[Agent]] |" in out
    assert "| 无概念工具 |" in out
    assert "[[无概念工具]]" not in out
    assert bo._enhance_tool_index_vault(out, {"agent": "Agent"}).count(NOTE) == 1


def test_vault_tool_index_links_are_all_valid():
    path = bo.VAULT / "10-知识库" / "03-简报" / "08-工具清单.md"
    text = path.read_text(encoding="utf-8")
    assert NOTE in text
    rows = [ln for ln in text.splitlines()
            if ln.startswith("| ") and not ln.startswith("| 工具") and "---" not in ln]
    assert len(rows) >= 100
    linked = [m for ln in rows for m in re.findall(r"\[\[([^]]*)\]\]", ln.split("|")[1])]
    assert linked, "已有有效概念页的工具应保留双链"
    assert all((CONCEPT_DIR / f"{name}.md").is_file() for name in linked), "不允许悬空双链"
