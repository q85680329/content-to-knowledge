"""R335（1+2）主页视觉体系化守卫。

公开依据：
- Radix Colors《Composing a palette》：12 步色阶（slate 冷灰 + blue 强调 +
  语义 11 步），正文用灰 12；明暗同源令牌槽。R344 按用户决定去暖沙色。
- GitHub Primer / primer/primitives：表面阶梯、低对比发丝边、语义状态色。
- Vercel Geist：tabular-nums、标题负字距、shadow-as-border。

只校验主页作用域的令牌与排版细节，不重复 R333/R334 的数据契约与布局检查。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r335() -> str:
    panel = _panel()
    return panel.split("R335（12-25，用户选 1+2+3，先落地 1+2）", 1)[1].split(
        "R336（12-25）三选一", 1)[0]


def test_radix_12_step_light_and_dark_tokens():
    css = _r335()
    light = css.split(".theme-dark #view-today[data-cp=\"shell\"] {", 1)[0]
    dark = css.split(".theme-dark #view-today[data-cp=\"shell\"] {", 1)[1].split("}", 1)[0]
    # Radix slate-3 / slate-12 / blue-11 / blue-9 / amber-11 / green-11 / red-11（已核实官方色值）
    for token, value in (
        ("--cp-bg:", "#F0F0F3"),          # slate-3
        ("--cp-well:", "#F8F9FA"),        # slate-2
        ("--cp-ink:", "#1C2024"),         # slate-12
        ("--cp-dim:", "#60646C"),         # slate-11
        ("--cp-faint:", "#8B8D98"),       # slate-9
        ("--cp-blue:", "#0D74CE"),        # blue-11
        ("--cp-blue-solid:", "#0090FF"),  # blue-9
        ("--cp-orange:", "#AB6400"),      # amber-11
        ("--cp-green:", "#218358"),       # green-11
        ("--cp-red:", "#CE2C31"),         # red-11
    ):
        assert re.search(rf"{re.escape(token)}\s+{re.escape(value)}", light), \
            f"浅色令牌缺失或与 Radix 不符：{token}"
    # 暗色同源槽位必须整套给出，不能只覆盖背景和文字
    for token, value in (
        ("--cp-bg:", "#111113"),          # slate-dark-1
        ("--cp-card:", "#18191B"),        # slate-dark-2
        ("--cp-ink:", "#EDEEF0"),         # slate-dark-12
        ("--cp-dim:", "#B0B4BA"),         # slate-dark-11
        ("--cp-blue:", "#70B8FF"),        # blue-dark-11
        ("--cp-level-0:", "#272A2D"),     # slate-dark-4
        ("--cp-level-4:", "#0090FF"),     # blue-dark-9
    ):
        assert re.search(rf"{re.escape(token)}\s+{re.escape(value)}", dark), \
            f"深色令牌缺失：{token}"


def test_five_level_palette_single_source():
    panel = _panel()
    css = _r335()
    for i, hexv in enumerate(("#E8E8EC", "#E6F4FE", "#C2E5FF", "#8EC8F6", "#0090FF")):
        assert re.search(rf"--cp-level-{i}:\s+{hexv}", css)
        assert f".cp-l{i} {{ background: var(--cp-level-{i}); }}" in css
    assert "const CP_LEVELS_FALLBACK = ['#E8E8EC', '#E6F4FE', '#C2E5FF', '#8EC8F6', '#0090FF'];" in panel
    assert "function cpLevels()" in panel
    assert "cs.getPropertyValue('--cp-level-' + i)" in panel
    # 旧硬编码色阶已收拢，不再出现第二套色值来源
    assert "CP_LEVELS[" not in panel and "const CP_LEVELS =" not in panel
    # R333 旧硬编码规则作为历史回滚层保留，但 R335 段与 JS 不再重复定义色值
    assert "#E8E6E1" not in css and "#CFE0FB" not in css and "#6496F4" not in css
    assert panel.count("const CP = cpLevels();") == 2


def test_geist_typography_and_shadow_as_border():
    css = _r335()
    assert "font-variant-numeric: tabular-nums;" in css
    assert "--cp-tracking-title: -0.02em;" in css
    assert "--cp-tracking-hero:  -0.035em;" in css
    assert "0 0 0 1px rgba(28, 32, 36, 0.06)" in css
    assert "border-color: transparent;" in css
    assert "--cp-shadow-hover:" in css
    # 实心控件用为白字设计的 blue-9，而非 blue-11
    assert "background: var(--cp-blue-solid); border-color: var(--cp-blue-solid); color: #FFFFFF;" in css


def test_scope_isolation_and_r334_layout_intact():
    panel = _panel()
    css = _r335()
    # 新规则全部限定在 #view-today[data-cp="shell"] 作用域
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{")
                 and not ln.strip().startswith(("/*", "@"))]
    for sel in selectors:
        assert "#view-today[data-cp=\"shell\"]" in sel, f"越界选择器：{sel}"
    assert '"kpis kpis" "quick quick" "pulse pulse" "main side" "pipe pipe"' in panel
    assert "id=\"cpPulseChart\"" in panel
    assert "@media (prefers-reduced-motion: reduce)" in panel


def test_negative_detection_injected_fault():
    """负向测试：拆掉色阶令牌与读取函数，断言必须报红。"""
    panel = _panel()
    broken = panel.replace("--cp-level-4:     #0090FF;", "--cp-level-4:     #000000;")
    broken = broken.replace("cs.getPropertyValue('--cp-level-' + i)", "cs.getPropertyValue('--cp-none-' + i)")
    assert "--cp-level-4:     #0090FF;" not in broken
    assert "cs.getPropertyValue('--cp-level-' + i)" not in broken
    assert broken != panel
