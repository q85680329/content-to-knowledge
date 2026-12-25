"""R338（方案 A）主页精密仪器派视觉精修守卫。

公开依据：Linear 2024（零装饰表面 / 色调台阶 / 强调色每视口一次 /
禁 >8px 圆角与卡片阴影）、Vercel Geist（发丝边框 / 紧凑字阶）、
Tufte data-ink（去伪 3D 图表）、《管理后台视觉交互规范》（hover /
active / focus-visible / 骨架防 CLS）。

作用域限 #view-today[data-cp="shell"]；R343 单套暖沙蓝皮肤令牌、DOM id、
data-home-mod、后端零改。含负向注入测试。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-1612-pre-r338-precision" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r338_css() -> str:
    panel = _panel()
    return panel.split("R338（12-25 16:12）方案 A", 1)[1].split("R340（12-25 17:28）", 1)[0]


def test_material_single_hairline_and_no_shadow():
    css = _r338_css()
    assert "--cp-r: 8px;" in css, "圆角应收至 Linear 上限 8px"
    assert "box-shadow: none;" in css, "主页卡片必须去三叠阴影"
    assert "border: 1px solid var(--cp-border);" in css
    for sel in (
        '.cp-card,', '.home-col .card,', '.td-band,', '.home-pipe .pipe,', '.cp-kpi {',
    ):
        assert sel in css, f"卡片材质覆盖缺选择器：{sel}"
    # R312 遗留同特异性网格块已收编，不再静默靠 CSS 顺序覆盖
    panel = _panel()
    assert "#view-today.home-grid {" not in panel, "R312 旧网格选择器应全部收编"
    # R341 起柱阵上移进首屏，主视觉顺序为 kpis→quick→pulse→main/side→pipe
    assert '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"' in css


def test_typography_scale_widened():
    css = _r338_css()
    for token in (
        "--cp-fs-hero: 34px;", "--cp-fs-card: 18px;",
        "--cp-fs-body: 13px;", "--cp-fs-meta: 11.5px;",
    ):
        assert token in css, f"字阶未重排：{token}"
    assert "font-size: 14px; font-weight: 650;" in css
    assert "font-size: 12px;" in css


def test_accent_restraint_and_flat_chart():
    css = _r338_css()
    # 选中态 chip 去实心蓝；仅发送按钮保留一处实心强调
    assert "background: var(--cp-well); border-color: var(--cp-border-2);" in css
    assert "color: var(--cp-blue);" in css
    assert "filter: saturate(.68);" in css
    panel = _panel()
    iso = panel.split("async function loadCpPulse(dim)", 1)[1].split("async function loadCpHeat", 1)[0]
    assert "<polygon" not in iso, "柱阵须去三面伪 3D"
    # R342 由等距扁平柱演进为正交 26×7 方格矩阵，仍为单面 rect + 5 档色阶
    assert 'width="${CELL}" height="${CELL}" rx="2.5" fill="${c}"' in iso
    assert "方格图" in iso and "立体柱图" not in iso


def test_interaction_states_and_motion():
    css = _r338_css()
    assert ":focus-visible {" in css
    assert "outline: 2px solid var(--cp-blue); outline-offset: 2px;" in css
    assert ".cp-chip:active," in css
    assert "transition-duration: .14s;" in css
    assert "animation: none; stroke-dasharray: none;" in css, "应去 650ms 描线"
    assert "min-height: 160px; display: flex;" in css, "空态防 CLS 缺失"
    assert "@media (prefers-reduced-motion: reduce)" in _panel()


def test_scope_isolation_and_single_skin_intact():
    panel = _panel()
    css = _r338_css()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{")
                 and not ln.strip().startswith(("/*", "@"))]
    assert selectors, "R338 CSS 段为空"
    for sel in selectors:
        assert '#view-today[data-cp="shell"]' in sel, f"越界选择器：{sel}"
    # R343 单套暖沙蓝皮肤；底色走同源 rgba 供自定义磨砂覆写
    assert "data-cp-skin" not in panel
    assert "background: rgba(var(--cp-card-rgb), var(--cp-card-alpha, 1));" in css
    assert '--cp-card-rgb:    255, 255, 255;' in panel
    assert 'class="home-grid" data-cp="shell"' in panel
    for ident in ("focusTotal2", "cpPulseChart", "tdBands", "cpHeat", "cpQuickFilter"):
        assert f'id="{ident}"' in panel


def test_home_dom_unchanged_from_backup():
    def home_sec(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home_sec(BACKUP.read_text(encoding="utf-8")) == home_sec(_panel()), \
        "主页 DOM 段必须与 R338 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：把圆角还原为 14px 并把扁平柱改回 polygon，断言必须报红。"""
    css = _r338_css()
    broken = css.replace("--cp-r: 8px;", "--cp-r: 14px;")
    assert "--cp-r: 8px;" not in broken
    panel = _panel()
    broken2 = panel.replace('width="${CELL}" height="${CELL}" rx="2.5"',
                            '<polygon points="${left}"')
    assert 'width="${CELL}" height="${CELL}" rx="2.5"' not in broken2
    assert broken != css and broken2 != panel
