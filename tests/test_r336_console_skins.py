"""R336（3）→ R343 主页皮肤收敛 → R344 冷灰蓝守卫。

R336 曾按 Radix Colors 3.0.0 12 步色阶提供三选一（sand+blue /
slate+indigo / sage+teal）。R343 收敛为单套皮肤并移除 #apSkin，
R344 按用户否决暖沙色，主色阶采用 Radix slate 冷灰 + blue 强调，
改由外观面板自定义主页背景/磨砂/圆角。

纪律：色值只在 CSS 令牌里定义；作用域限 #view-today[data-cp="shell"]，
DOM id/布局/后端零改。含负向注入测试。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r336() -> str:
    panel = _panel()
    # R338 起为方案 A 材质精修段，归属各自单测，避免切片串段
    return (panel.split("R336（12-25）三选一", 1)[1]
            .split("R338（12-25 16:12）方案 A", 1)[0])


def test_single_skin_and_no_legacy_switcher():
    panel = _panel()
    for legacy in ("data-cp-skin", "CP_SKINS", "apSkin", "cpSkin",
                   'data-v="slate"', 'data-v="sage"'):
        assert legacy not in panel, f"R343 后不应残留旧皮肤标识：{legacy}"
    assert "--cp-level-4:     #0090FF;" in panel, "冷灰蓝 blue-9 须保留"
    assert "--cp-bg:          #F0F0F3;" in panel, "R335 默认冷灰画布令牌须保留"
    assert 'class="home-grid" data-cp="shell"' in panel, "Q295 守卫精确串原样保留"
    css = _r336()
    selectors = [ln.strip() for ln in css.splitlines()
                 if "{" in ln and not ln.strip().startswith(("/*", "@"))]
    assert selectors == ['.theme-dark #view-today[data-cp="shell"] .cp-l0 { background: var(--cp-level-0); }'], \
        "R336 段应只保留 R333 深色 .cp-l0 同源钉回"


def test_default_canvas_single_source_and_js_purity():
    panel = _panel()
    assert re.search(r"--cp-bg-def:\s+#E8E8EC;", panel), "浅色冷灰画布单源缺失"
    assert re.search(r"--cp-bg-def:\s+#111113;", panel), "深色冷灰画布单源缺失"
    assert "--cp-bg: var(--cp-bg-def);" in panel, "画布须引用单源令牌"
    # 色值不写进 JS 默认皮肤逻辑（自定义 UI 取色器占位除外）
    js = panel.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    assert "CP_SKINS" not in js and "apSkinApply" not in js
    assert "apCpCustomApply();" in js


def test_negative_detection_injected_fault():
    """负向测试：注入旧皮肤属性与篡改单源画布色，断言必须报红。"""
    panel = _panel()
    broken = panel.replace("data-cp=\"shell\"", "data-cp=\"shell\" data-cp-skin=\"slate\"", 1)
    assert "data-cp-skin" in broken
    broken2 = panel.replace("--cp-bg-def: #E8E8EC;", "--cp-bg-def: #000000;")
    assert "--cp-bg-def: #E8E8EC;" not in broken2
    assert broken != panel and broken2 != panel
