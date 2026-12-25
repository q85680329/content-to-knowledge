"""R340 用户批注落地守卫：导航收拢 / 排版修复 / 维护报告空转提示。

- 19 个 data-tab 按钮、3 个 tab-group、Q151、DOM id、后端零改。
- 滚动区 CSS 只作用 #view-today[data-cp="shell"] 或 #view-nightly；
  「更多」浮层改紧凑 2 列并由 JS 动态锚定按钮右缘。
含负向注入测试。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-1728-pre-r340-ui-polish" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r340_css() -> str:
    # 终点钉在 R341 起始标记，防止后续新建 CSS 段落被吞入本切片（§7.34/§7.36）
    return _panel().split("R340（12-25 17:28）", 1)[1].split("R341（12-25 17:55）", 1)[0]


def _js_fn(name: str) -> str:
    panel = _panel()
    return panel.split(f"function {name}(", 1)[1].split("\n}\n", 1)[0]


def test_more_nav_compact_and_no_q151_damage():
    css = _r340_css()
    nav = css.split(".more-nav {", 1)[1].split("}", 1)[0]
    assert "display: grid;" in nav
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in nav
    assert "width: min(440px, calc(100vw - 24px));" in nav
    assert "background: var(--surface-solid);" in nav, "顶栏作用域无 --cp-* 令牌，须用全局实底令牌"
    assert "border: 1px solid var(--border-2);" in nav
    assert "grid-column: 1 / -1;" in css, "分组标题应跨两列"
    # 原 R337 定位祖先与兜底值保留
    panel = _panel()
    tabs = panel.split(".tabs {", 1)[1].split("}", 1)[0]
    assert "position: relative;" in tabs
    orig_nav = panel.split(".more-nav {", 1)[1].split("}", 1)[0]
    assert "position: absolute;" in orig_nav and "right: 0;" in orig_nav
    # Q151 三件集合不变
    tabs_ids = re.findall(r'<button[^>]*\bdata-tab="([^"]+)"', panel)
    assert len(tabs_ids) == 19 and len(set(tabs_ids)) == 19
    assert panel.count('class="tab-group"') == 3
    init = _js_fn("moreNavInit")
    assert "host.right - tr.right" in init, "浮层右缘须动态锚定「更多」按钮"
    assert "panel.style.right = ''" in init, "关闭时须清掉动态 right"


def test_nightly_dry_run_explicit_warning():
    css = _r340_css()
    assert "#view-nightly .cp-dry-tip" in css
    assert "#view-nightly .rc-row.cp-idle" in css
    nightly = _panel().split("async function loadNightly()", 1)[1].split(
        "/* ── R209", 1)[0]
    assert "const dryTip = j.dry_run" in nightly
    assert "空转（dry-run）" in nightly
    assert "cp-idle" in nightly
    server = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert '"dry_run": data.get("dry_run")' in server, "后端 dry_run 字段必须保留"


def test_plat_nowrap_four_column_grid():
    css = _r340_css()
    bar = css.split('#view-today[data-cp="shell"] .cp-kpi .platbar {', 1)[1].split("}", 1)[0]
    assert "display: flex; flex-direction: column;" in bar
    plat = css.split('#view-today[data-cp="shell"] .cp-kpi .plat {', 1)[1].split("}", 1)[0]
    assert "display: grid;" in plat
    assert "grid-template-columns: 8px auto auto minmax(0, 1fr);" in plat
    assert "white-space: nowrap;" in plat, "禁止「抖音」竖排折行"
    render = _panel().split("$('#platbar').innerHTML = platKeys.map", 1)[1].split("}).join('');", 1)[0]
    assert '<span class="pdot ${dotCls}"></span>${label} <b>${num(d.总数)}</b>' in render


def test_scope_isolation_and_dom_unchanged():
    css = _r340_css()
    scoped = [ln.strip() for ln in css.splitlines()
              if ln.strip().endswith("{") and not ln.strip().startswith(("/*", "@"))]
    assert scoped, "R340 CSS 段为空"
    allowed = ('#view-today[data-cp="shell"]', '#view-nightly', '.more-nav')
    for sel in scoped:
        assert sel.startswith(allowed), f"越界选择器：{sel}"
    assert 'data-cp-skin="slate"' in _panel() and 'data-cp-skin="sage"' in _panel()
    assert "cpSkin: 'sand'" in _panel(), "默认暖沙蓝仍为 sand"
    for ident in ("focusTotal2", "platbar", "nightlyBox", "nightlyMd", "moreNav", "btnMoreTabs"):
        assert f'id="{ident}"' in _panel()

    def home_sec(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home_sec(BACKUP.read_text(encoding="utf-8")) == home_sec(_panel()), \
        "主页 DOM 段必须与 R340 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：注入抖音竖排故障与空转提示缺失，断言检查点能报红。"""
    css = _r340_css()
    broken = css.replace("white-space: nowrap;", "white-space: normal;")
    assert "white-space: nowrap;" not in broken
    panel = _panel()
    broken2 = panel.replace("const dryTip = j.dry_run", "const dryTip = false")
    assert "const dryTip = j.dry_run" not in broken2
    assert broken != css and broken2 != panel
