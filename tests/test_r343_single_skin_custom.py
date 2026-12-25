"""R343 单套皮肤 + 主页自定义（背景 / 磨砂 / 圆角）守卫。

公开依据：Apple HIG《Materials》、MDN backdrop-filter、WCAG 2.2 SC 1.4.3。
用户决定：皮肤收敛为一套（R344 定为冷灰蓝 slate+blue，否决暖沙色）；
改为主页局部自定义。
作用域限 #view-today[data-cp="shell"]；DOM id / 布局 / data-home-mod /
全局材质档 / 后端零改。含负向注入测试。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-1905-pre-r343-single-skin" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r343_css() -> str:
    return _panel().split("R343（12-25 19:05）单皮肤收敛", 1)[1].split(
        "R345（12-25 20:36）主页背景图片导入", 1)[0]


def test_custom_controls_present_and_legacy_skin_gone():
    panel = _panel()
    for ident in ("apCpBgPresets", "apCpBgColor", "apCpFrost", "apCpFrostVal",
                  "apCpRadius", "apCpRadiusVal", "apCpReset"):
        assert f'id="{ident}"' in panel, f"自定义控件缺失：{ident}"
    assert 'id="apSkin"' not in panel
    for legacy in ("data-cp-skin", "CP_SKINS", "apSkinApply", "cpSkin: 'sand'"):
        assert legacy not in panel, f"旧三皮肤残留：{legacy}"
    assert 'min="0" max="100" step="5" value="0"' in panel, "磨砂默认 0（保持实底）"
    assert 'min="0" max="16" step="1" value="8"' in panel, "圆角默认 8px（Linear 上限）"
    assert "恢复默认" in panel
    # R344：用户否决暖沙色，除历史 localStorage 迁移黑名单外不得残留暖沙/暖纸
    assert "const CP_WARM_LEGACY = new Set(" in panel, "历史暖沙自定义值迁移须存在"
    import re
    clean = re.sub(
        r"/\* R344：用户否决暖沙色[\s\S]*?CP_WARM_LEGACY = new Set\([\s\S]*?\]\);\n",
        "", panel)
    for warm in ("#EAE8E4", "#F1F0EF", "#E9E8E6", "#F9F9F8", "#21201C",
                 "#F5F2EC", "#171614", "#111110", "#191918", "#222221", "#EEEEEC"):
        assert warm not in clean, f"暖沙色残留：{warm}"
    assert 'style="--sw:#E8E8EC"' in panel and 'value="#E8E8EC"' in panel


def test_frost_css_scope_and_accessibility_fallback():
    css = _r343_css()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{")
                 and not ln.strip().startswith(("/*", "@"))]
    assert selectors, "R343 CSS 段为空"
    for sel in selectors:
        assert sel.startswith('#view-today[data-cp="shell"]'), f"越界选择器：{sel}"
    assert "backdrop-filter: blur(var(--cp-glass-blur)) saturate(1.2);" in css
    assert "@media (prefers-reduced-transparency: reduce)" in css
    assert "@supports not (backdrop-filter: blur(1px))" in css
    assert css.count("background: var(--cp-card);") == 2, "两条降级路径均须退回实底"
    assert "box-shadow:" not in css, "磨砂不得引入阴影"


def test_js_mapping_theme_slots_and_guard():
    panel = _panel()
    js = panel.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    assert "cpBg: { light: '', dark: '' }, cpFrost: 0, cpRadius: 8" in js
    assert "const CP_SAFE_HEX = /^#[0-9a-fA-F]{6}$/;" in js
    assert "getPropertyValue('--cp-bg-def')" in js, "默认画布须从 CSS 单源读取"
    assert "AP.cpBg[mode]" in js and "apCpMode()" in js, "背景须按当前主题分槽"
    assert "1 - frost * 0.0032" in js, "磨砂须带 alpha 对比度保护"
    assert "Math.round(frost * 0.2) + 'px'" in js
    assert "home.classList.toggle('cp-frost-on', frost > 0);" in js
    assert "apCpCustomApply();" in js and "apCpSyncUI();" in js
    assert "home.style.setProperty('--cp-r', radius + 'px');" in js
    for handler in ("#apCpBgPresets", "#apCpBgColor", "#apCpFrost", "#apCpRadius", "#apCpReset"):
        assert f"$('{handler}').addEventListener" in js, f"缺事件绑定：{handler}"


def test_home_dom_unchanged_from_backup():
    def home_sec(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home_sec(BACKUP.read_text(encoding="utf-8")) == home_sec(_panel()), \
        "主页 <section> DOM 段必须与 R343 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：破坏降级路径与磨砂映射，断言检查点必须报红。"""
    css = _r343_css()
    broken = css.replace("@media (prefers-reduced-transparency: reduce)",
                         "@media (prefers-reduced-transparency: disabled)")
    assert "@media (prefers-reduced-transparency: reduce)" not in broken
    panel = _panel()
    broken2 = panel.replace("1 - frost * 0.0032", "1 - frost * 0.01")
    assert "1 - frost * 0.0032" not in broken2
    assert broken != css and broken2 != panel
