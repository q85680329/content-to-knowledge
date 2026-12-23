"""R296（全库 md 排版体系 v3）：大表格清洗与渲染层增强回归测试。

覆盖：
- 用途摘录清洗（去「。；」脏标点、限长补省略号）
- 代表条目标题截断补省略号
- 工具对比矩阵不产生 [[X|X]] 冗余双链与脏标点
- 工具清单 vault 版清洗（ima 原件不动）
- CSS v3 关键规则与插件补齐
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402


def _vault() -> Path:
    return Path(json.loads(
        (ROOT / "config" / "config.json").read_text(encoding="utf-8")
    )["inputs"]["vault"])


def test_tidy_use_text_cleans_punctuation_and_truncates():
    assert bo._tidy_use_text("用于出图。；用于剪视频。") == "用于出图；用于剪视频"
    assert bo._tidy_use_text("；；测试长。；", limit=1) == "测…"
    assert bo._tidy_use_text("  ") == "—"


def test_short_cell_title_marks_truncation():
    assert bo._short_cell_title("短标题", limit=10) == "短标题"
    long = "这是一段非常非常长的标题需要被截断显示"
    out = bo._short_cell_title(long, limit=10)
    assert out.endswith("…") and len(out) <= 11


def test_write_tool_matrix_no_redundant_link_or_dirty_punct(monkeypatch, tmp_path):
    monkeypatch.setattr(bo, "NAV", tmp_path)
    notes = [{
        "no": "11-1234",
        "title": "这是一段非常非常长的标题需要被截断显示后面还有文字",
        "tools": [("Remotion", "接管时间线。；处理字幕和进场动画。"),
                  ("Docker", "用于部署环境。；用于容器运行。")],
    }]
    n = bo.write_tool_matrix(notes, {"Remotion": "Remotion", "Docker": "Docker"})
    assert n == 2
    text = (tmp_path / "工具对比矩阵.md").read_text(encoding="utf-8")
    assert "[[Remotion|Remotion]]" not in text
    assert "[[Docker|Docker]]" not in text
    assert "。；" not in text
    assert "…" in text


def test_enhance_tool_index_cleans_use_column():
    src = (
        "| 工具 | 提及条数 | 主要出现在 | 视频里用来做什么 |\n"
        "|---|---:|---|---|\n"
        "| 豆包 | 65 | AI与编程 | 用于生成背景图。；用于扩图以及分析字体风格。 |\n"
    )
    out = bo._enhance_tool_index_vault(src, {"豆包": "豆包"})
    assert "。；" not in out
    assert "用于生成背景图；用于扩图以及分析字体风格" in out
    assert "[[豆包]]" in out


def test_css_v3_and_plugins_present():
    vault = _vault()
    css = (vault / ".obsidian" / "snippets" / "kb-typography.css").read_text(
        encoding="utf-8")
    assert "R296 全库排版体系" in css
    assert "position: sticky;" in css
    assert "table-layout: fixed;" in css
    assert "@media print" in css
    plugs = json.loads((vault / ".obsidian" / "community-plugins.json").read_text(
        encoding="utf-8"))
    for pid in ("pretty-properties", "obsidian-contextual-typography",
                "obsidian-icon-folder"):
        assert pid in plugs
        assert (vault / ".obsidian" / "plugins" / pid / "main.js").is_file()
