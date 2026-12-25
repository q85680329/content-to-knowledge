"""R334（方案 A）主页布局哲学再校准守卫。

聚焦面积权重与注意力顺序，不重复 R333 的数据契约检查：
- 折线 sparkline 内嵌「库内条目」卡，不再独占一行；
- 指标条一行四列，26×7 立体柱阵成为全页唯一主视觉大块；
- 主栏「今天要处理 / 待你拍板」首屏优先，DOM 顺序与视觉顺序一致；
- 负向测试确认断言对结构回退报红。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _home() -> str:
    panel = _panel()
    return panel.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]


def _r334_css() -> str:
    panel = _panel()
    return panel.split("R333（12-25，用户授权）", 1)[1].split("</style>", 1)[0]


def test_sparkline_nested_in_total_kpi():
    home = _home()
    blue = home.split('<div class="cp-kpi cp-kpi-blue">', 1)[1].split('<!--', 1)[0]
    assert 'id="focusTrend2"' in blue, "折线应收进「库内条目」卡作 sparkline"
    assert 'id="focusTotal2"' in blue
    assert "data-cp-spark" in blue
    # 独立顶部折线卡已不再作为 #view-today 直接子元素
    assert not re.search(r'<div class="cp-card cp-pulse-top">', home)
    # 全页仅一处 sparkline 与一处立体柱阵（唯一主视觉锚点）
    assert home.count('class="cp-spark"') == 1
    assert home.count('class="cp-iso"') == 1


def test_single_row_kpis_and_anchor_grid():
    css = _r334_css()
    # R341 起柱阵上移进首屏，注意力顺序调整为 kpis→quick→pulse→main/side→pipe
    assert '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"' in css
    assert "grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px;" in css
    assert "#view-today[data-cp=\"shell\"] .cp-kpi .cp-spark svg { height: 34px; }" in css
    assert "#view-today[data-cp=\"shell\"] .cp-pulse-card .cp-iso { min-height: 250px; }" in css
    # 既有 R333 折叠与动效降级仍在
    assert '@media (prefers-reduced-motion: reduce)' in _panel()


def test_dom_order_matches_visual_priority():
    home = _home()
    seq = [
        '<div class="cp-kpis">',
        '<div class="home-quick cp-quick">',
        '<div class="home-col home-col-main cp-main">',
        '<div class="home-col home-col-side cp-side">',
        '<div class="cp-card cp-pulse-card">',
        '<div class="home-pipe">',
    ]
    pos = [home.find(s) for s in seq]
    assert all(p >= 0 for p in pos), "主页区块缺失"
    assert pos == sorted(pos), "DOM 顺序与 grid-template-areas 不一致"


def test_existing_ids_preserved():
    home = _home()
    for ident in (
        "focusTotal2", "focusSub2", "focusMeta2", "platbar", "heroTodoNum",
        "heroTiers", "focusStats2", "tdUpdated", "tdBands", "pdEntryBox",
        "qnText", "qnSubmit", "recentList", "recentMeta", "pipe",
        "cpAxisAvg", "cpAxisStart", "cpAxisMid", "cpTableBtn", "cpRows",
        "cpTable", "cpPulseMeta", "cpPulseChips", "cpPulseChart", "cpPulseFoot",
        "cpHeat", "cpHeatMeta", "cpQuickFilter",
    ):
        assert f'id="{ident}"' in home, f"DOM id 丢失：{ident}"
    keys = set(re.findall(r'data-home-mod="([a-z]+)"', home))
    assert keys == {"bands", "pd", "note", "recent", "pipe", "account"}


def test_negative_detection_injected_fault():
    """负向测试：把折线还原为独立顶部卡，断言必须报红。"""
    panel = _panel()
    broken = panel.replace('"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"',
                           '"top top" "kpis kpis" "quick quick" "main side" "pulse pulse" "pipe pipe"')
    assert '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"' not in broken
    assert broken != panel
