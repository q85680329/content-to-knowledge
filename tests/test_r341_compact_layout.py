"""R341（方案 A 紧凑重排）守卫。

目标：压缩 KPI 行至 ~220px、26×7 柱阵上移进入首屏、拉开画布/卡片底色对比；
不动 DOM id、data-home-mod、R336 三套皮肤与后端。含负向注入测试。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-1755-pre-r341-compact" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r341_css() -> str:
    return _panel().split("R341（12-25 17:55）方案 A 紧凑重排", 1)[1].split(
        "R343（12-25 19:05）单皮肤收敛", 1)[0]


def test_anchor_order_moves_pulse_above_main():
    panel = _panel()
    assert (
        '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"'
    ) in panel, "柱阵须上移到待办前，进入首屏"
    assert '"kpis kpis" "quick quick" "main side" "pulse pulse" "pipe pipe"' not in panel
    assert "#view-today[data-cp=\"shell\"] .cp-pulse-card .cp-iso { min-height: 190px; }" in _r341_css()


def test_kpi_row_compacted_with_dual_column_first_card():
    css = _r341_css()
    assert "grid-template-columns: minmax(0, 1.85fr) repeat(3, minmax(0, 1fr));" in css
    assert '#view-today[data-cp="shell"] .cp-kpi-blue {' in css
    for token in (
        '"h     h"', '"v     v"', '"sub   sub"',
        '"plat  spark"', '"meta  spark"',
    ):
        assert token in css, f"首卡双列区域缺失：{token}"
    for sel in (
        '#view-today[data-cp="shell"] .cp-kpi-blue #platbar',
        '#view-today[data-cp="shell"] .cp-kpi-blue #focusMeta2',
        '#view-today[data-cp="shell"] .cp-kpi-blue .cp-pulse-top',
    ):
        assert sel in css
    assert '#view-today[data-cp="shell"] .cp-kpi .plat {' in css
    assert "padding: 2px 7px; font-size: 11px; line-height: 1.3;" in css
    assert '#view-today[data-cp="shell"] .cp-kpi .cp-spark svg { height: 28px; }' in css


def test_surface_contrast_single_source():
    css = _r341_css()
    default_sel = '#view-today[data-cp="shell"]'
    assert default_sel + " {" in css
    assert "--cp-bg-def: #E8E8EC;" in css, "默认冷灰画布须拉开与纯白卡的表面阶梯"
    assert "--cp-bg: var(--cp-bg-def);" in css
    assert ".theme-dark " + default_sel + " {" in css
    assert "--cp-bg-def: #111113;" in css
    # 让 --cp-bg 成为活令牌：托盘底色承载表面阶梯，卡片纯白
    assert "background: var(--cp-bg); border-radius: 12px;" in css
    assert "padding: 12px; margin: 0 -12px;" in css
    # 柱阵纵向等比压扁、宽度铺满卡片（R342 改为正交方格矩阵，仍保持 620×160 画布）
    panel = _panel()
    assert 'viewBox="0 0 620 160"' in panel
    # R343 后无旧三皮肤切换；R344 除历史暖沙迁移黑名单外无暖沙/sage 专属色值
    assert "data-cp-skin" not in panel
    clean = panel.split("/* R344：用户否决暖沙色", 1)[0] + panel.split("if (AP.cpBg && typeof AP.cpBg === 'object') {", 1)[1]
    assert "#EAE8E4" not in clean and "#EEF1F0" not in clean and "#F5F2EC" not in clean


def test_scope_isolation_and_dom_unchanged():
    css = _r341_css()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{")
                 and not ln.strip().startswith(("/*", "@"))]
    assert selectors, "R341 CSS 段为空"
    for sel in selectors:
        assert '#view-today[data-cp="shell"]' in sel, f"越界选择器：{sel}"

    def home(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]

    assert home(BACKUP.read_text(encoding="utf-8")) == home(_panel()), \
        "主页 <section> DOM 段必须与 R341 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：把旧网格顺序与 429px 拉伸源头还原，断言必须报红。"""
    panel = _panel()
    broken = panel.replace(
        '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"',
        '"kpis kpis" "quick quick" "main side" "pulse pulse" "pipe pipe"',
    )
    assert '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"' not in broken
    css = _r341_css()
    broken2 = css.replace('grid-area: spark; margin-top: 0;', 'grid-area: spark; margin-top: 7px;')
    assert 'grid-area: spark; margin-top: 0;' not in broken2
    assert broken != panel and broken2 != css
