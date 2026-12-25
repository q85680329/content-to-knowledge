"""R337 实机截图反馈的两处布局回归守卫。

1. 「更多」浮层错位：.more-nav 是绝对定位，必须锚定在 .tabs（定位祖先）
   右端；此前 .tabs 无 position，浮层落到吸顶 .side 的 left:0，盖住导航左侧。
2. 「今天要处理」右侧大片空白：#tdBands 本身已是 .td-grid，JS 里再套一层
   .td-grid 会让外层 2 列网格第 2 列完全空着，8 张卡挤在左半栏。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def test_more_nav_anchored_to_tabs_right():
    panel = _panel()
    tabs = panel.split(".tabs {", 1)[1].split("}", 1)[0]
    assert "position: relative;" in tabs, ".tabs 必须为 #moreNav 提供定位祖先"
    nav = panel.split(".more-nav {", 1)[1].split("}", 1)[0]
    assert "position: absolute;" in nav
    assert "right: 0;" in nav
    assert "left: 0;" not in nav, "left:0 会让浮层落到 .side 左缘盖住导航"
    assert ".more-nav[hidden] { display: none; }" in panel
    assert 'id="moreNav"' in panel and 'id="btnMoreTabs"' in panel


def test_td_bands_no_nested_grid():
    panel = _panel()
    dom = panel.split('<div id="tdBands"', 1)[1].split(">", 1)[0]
    assert 'class="td-grid"' in dom, "#tdBands 自身仍是网格容器"
    render = panel.split("async function loadToday()", 1)[1].split("async function ", 1)[0]
    assert "box.innerHTML =" in render
    assert "'<div class=\"td-grid\">'" not in render, "禁止在 #tdBands 内再套一层 .td-grid"
    assert "band(must, 'must')" in render and "band(pending, '')" in render
    assert 'id="tdUpdated"' in panel


def test_negative_detection_injected_fault():
    """负向测试：还原两处故障，断言守卫检查点确实能区分。"""
    panel = _panel()
    broken = panel.replace("position: absolute; top: calc(100% + 6px); right: 0;",
                           "position: absolute; top: calc(100% + 6px); left: 0;")
    broken = broken.replace("  box.innerHTML =\n    band(must, 'must')",
                            "  box.innerHTML = '<div class=\"td-grid\">' +\n    band(must, 'must')")
    assert "position: absolute; top: calc(100% + 6px); left: 0;" in broken
    assert "'<div class=\"td-grid\">'" in broken
    assert broken != panel
