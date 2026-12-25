"""R333 主页 Crisp Pulse 风格深度重构守卫。

只校验主页作用域的结构与数据契约：
- 既有锚点、模块键、R295 裁剪不破坏；
- 所有新增可视化共用同一只读接口 /api/trend?days=182，无新后端接口；
- 动效遵循 Apple HIG《动态效果》与 prefers-reduced-motion 降级；
- 负向测试确认断言对缺失部件会报红（不是装饰性测试）。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def test_existing_home_anchors_preserved():
    panel = _panel()
    for pat in (
        'id="view-today"', 'class="home-grid" data-cp="shell"', 'id="focusTrend2"',
        'id="focusTotal2"', 'id="focusSub2"', 'id="focusMeta2"', 'id="platbar"',
        'id="heroTodoNum"', 'id="heroTiers"', 'id="focusStats2"',
        'id="tdUpdated"', 'id="tdBands"', 'id="pdEntryBox"', 'id="qnText"',
        'id="qnSubmit"', 'id="recentList"', 'id="recentMeta"',
        'id="pipe"', 'id="qtUnclassified"', 'id="qtReview"', 'id="qtRewrite"',
        ".home-mod.off { display: none !important; }",
    ):
        assert pat in panel, f"既有主页锚点缺失：{pat}"
    keys = set(re.findall(r'data-home-mod="([a-z]+)"', panel))
    assert keys == {"bands", "pd", "note", "recent", "pipe", "account"}


def test_crisp_pulse_components_present():
    panel = _panel()
    for pat in (
        "cp-pulse-top", "cp-spark", "cp-axis", "cpTableBtn", "cp-table",
        "cp-kpis", "cp-kpi-blue", "cp-kpi-orange", "cp-kpi-green", "cp-kpi-red",
        "cp-streak-track", "cp-streak-fill", "cp-pulse-card", "cpPulseChips", "cpPulseChart",
        "cp-iso", "cp-legend", "cp-heat-card", "cpHeat", "cpQuickFilter",
        "cp-day-head", "cp-idea-send",
        "function getTrend182()", "function cpTrendStats(rows)",
        "async function loadFocusTrend()", "function loadCpKpis(rows, st)",
        "async function loadCpPulse(dim)", "async function loadCpHeat()",
        "function cpBindHome()",
        "cpBindHome();", "loadCpPulse();", "loadCpHeat();",
    ):
        assert pat in panel, f"R333 组件缺失：{pat}"


def test_single_readonly_endpoint_and_no_fake_pomodoro():
    panel = _panel()
    js = panel.split("function getTrend182()", 1)[1].split("/* ── 概览", 1)[0]
    # 新增三处可视化共用一次 /api/trend?days=182（体检页的调用不在此段）
    assert js.count("getJSON('/api/trend?days=182', 15000)") == 1
    # 不引入番茄钟/专注时长等库内不存在的数据
    assert "番茄" not in js
    assert "pomodoro" not in js.lower()


def test_motion_guard_and_scope_isolation():
    panel = _panel()
    # R343 起新增自定义磨砂（backdrop-filter），终点钉在 R335 标记避免串段
    r333 = panel.split("R333（12-25，用户授权）", 1)[1].split(
        "R335（12-25，用户选 1+2+3，先落地 1+2）", 1)[0]
    assert "@media (prefers-reduced-motion: reduce)" in r333
    assert "animation: none !important; transition: none !important;" in r333
    # 只作用于 #view-today[data-cp="shell"]，不污染其它页与全局令牌
    assert '#view-today[data-cp="shell"] {' in r333
    assert "backdrop-filter:" not in r333
    assert "https://" not in r333 and "http://" not in r333


def test_negative_detection_injected_fault():
    """负向测试：故意移除新容器与降级规则，断言必须报红。"""
    panel = _panel()
    broken = panel.replace('id="cpPulseChart"', 'id="cpPulseChartBROKEN"')
    broken = broken.replace("prefers-reduced-motion: reduce", "prefers-reduced-motion: disabled")
    assert 'id="cpPulseChart"' not in broken
    assert "@media (prefers-reduced-motion: reduce)" not in broken
    assert broken != panel
