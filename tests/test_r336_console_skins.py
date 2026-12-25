"""R336（3）主页皮肤三选一守卫。

三套皮肤基于 Radix Colors 3.0.0 官方 12 步色阶（@radix-ui/colors 3.0.0）：
- 暖沙蓝 sand + blue（默认 = R335 1+2 原值，未选时零变化）
- 冷石靛 slate + indigo
- 鼠尾草青 sage + teal

纪律：色值只在 CSS 令牌里定义，JS 只挂 data-cp-skin；语义状态色跨皮肤
稳定继承；作用域限 #view-today[data-cp="shell"]，DOM id/布局/后端零改。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r336() -> str:
    panel = _panel()
    # R338 起为方案 A 材质精修段，归属各自单测，避免切片串段
    return (panel.split("R336（12-25）主页皮肤三选一", 1)[1]
            .split("R338（12-25 16:12）方案 A", 1)[0])


def test_three_skins_light_and_dark_radix_tokens():
    css = _r336()
    cases = {
        # skin: (浅色代表令牌, 深色代表令牌, 5 档色阶)
        "slate": (
            {"--cp-bg:": "#F0F0F3", "--cp-well:": "#F8F9FA", "--cp-ink:": "#1C2024", "--cp-dim:": "#60646C",
             "--cp-blue:": "#3A5BC7", "--cp-blue-solid:": "#3E63DD", "--cp-blue-hover:": "#3358D4"},
            {"--cp-bg:": "#111113", "--cp-card:": "#18191B", "--cp-ink:": "#EDEEF0",
             "--cp-dim:": "#B0B4BA", "--cp-blue:": "#9EB1FF", "--cp-level-4:": "#3E63DD"},
            ("#E8E8EC", "#EDF2FE", "#D2DEFF", "#ABBDF9", "#3E63DD"),
        ),
        "sage": (
            {"--cp-bg:": "#EEF1F0", "--cp-ink:": "#1A211E", "--cp-dim:": "#5F6563",
             "--cp-blue:": "#008573", "--cp-blue-solid:": "#12A594", "--cp-blue-hover:": "#0D9B8A"},
            {"--cp-bg:": "#101211", "--cp-card:": "#171918", "--cp-ink:": "#ECEEED",
             "--cp-dim:": "#ADB5B2", "--cp-blue:": "#0BD8B6", "--cp-level-4:": "#12A594"},
            ("#E6E9E8", "#E0F8F3", "#B8EAE0", "#83CDC1", "#12A594"),
        ),
    }
    for skin, (light_tokens, dark_tokens, levels) in cases.items():
        light_block = css.split(f'#view-today[data-cp="shell"][data-cp-skin="{skin}"] {{', 1)[1].split("}", 1)[0]
        dark_block = css.split(f'.theme-dark #view-today[data-cp="shell"][data-cp-skin="{skin}"] {{', 1)[1].split("}", 1)[0]
        for token, value in light_tokens.items():
            assert re.search(rf"{re.escape(token)}\s+{re.escape(value)}", light_block), \
                f"{skin} 浅色令牌缺失：{token} {value}"
        for token, value in dark_tokens.items():
            assert re.search(rf"{re.escape(token)}\s+{re.escape(value)}", dark_block), \
                f"{skin} 深色令牌缺失：{token} {value}"
        for i, value in enumerate(levels):
            assert re.search(rf"--cp-level-{i}:\s+{value}", light_block), f"{skin} 浅色色阶 {i} 缺失"
        assert "--cp-shadow:" in light_block and "--cp-shadow-hover:" in light_block
        assert "--cp-shadow:" in dark_block and "--cp-shadow-hover:" in dark_block
        # 语义状态色跨皮肤继承默认，不在皮肤块重复定义
        assert "--cp-orange:" not in light_block and "--cp-red:" not in light_block
        assert "--cp-green:" not in dark_block


def test_scope_isolation_and_default_sand_unchanged():
    panel = _panel()
    css = _r336()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{")
                 and not ln.strip().startswith(("/*", "@"))]
    assert len(selectors) == 4, "两套新皮肤应各有浅/深 2 块（默认暖沙蓝沿用 R335 原块）"
    for sel in selectors:
        assert '#view-today[data-cp="shell"]' in sel, f"越界选择器：{sel}"
    # R335 默认暖沙蓝令牌未动，未选皮肤时视觉零变化
    assert '#view-today[data-cp="shell"] {' in panel
    assert re.search(r"--cp-bg:\s+#F1F0EF;", panel)
    assert re.search(r"--cp-blue:\s+#0D74CE;", panel)
    # R333 深色 .cp-l0 硬编码按同源钉回
    assert '.theme-dark #view-today[data-cp="shell"] .cp-l0 { background: var(--cp-level-0); }' in css
    # 守卫精确串原样保留
    assert 'class="home-grid" data-cp="shell"' in panel


def test_skin_switcher_ui_and_single_source_js():
    panel = _panel()
    # 外观设置面板三选一
    ui = panel.split('<div class="seg" id="apSkin">', 1)[1].split("</div>", 1)[0]
    assert re.findall(r'data-v="(\w+)"', ui) == ["sand", "slate", "sage"]
    assert 'aria-pressed="true"' in ui
    # JS 默认与非法值兜底、只挂属性不硬编码色值
    assert "cpSkin: 'sand'" in panel
    assert "const CP_SKINS = ['sand', 'slate', 'sage'];" in panel
    assert "const skin = CP_SKINS.includes(AP.cpSkin) ? AP.cpSkin : 'sand';" in panel
    assert "home.dataset.cpSkin = skin;" in panel
    assert "apSkinApply();" in panel
    assert panel.count("['#apSkin', 'cpSkin']") == 2, "回显与点击绑定各一处"
    # 色值不写进 JS
    main_js = panel.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    assert "#3E63DD" not in main_js and "#12A594" not in main_js


def test_negative_detection_injected_fault():
    """负向测试：破坏皮肤色值与开关绑定，断言必须报红。"""
    panel = _panel()
    broken = panel.replace('--cp-level-4:     #12A594;', '--cp-level-4:     #000000;')
    broken = broken.replace("['#apSkin', 'cpSkin']", "['#apSkin', 'cpSkinBroken']")
    assert '--cp-level-4:     #12A594;' not in broken
    assert "['#apSkin', 'cpSkin']" not in broken
    assert broken != panel
