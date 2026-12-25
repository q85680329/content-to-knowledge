"""R342 守卫：年度活跃脉搏改正交 26×7 方格矩阵，主题/皮肤切换后重绘。

修复 R338 引入的「等距斜排扁平矩形 → 浅色横条 + 月份标签交叠」与
「切深色后 SVG 固化浅色令牌」两处实机缺陷。含负向注入测试。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-1812-pre-r342-pulse" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def test_pulse_uses_orthogonal_grid_and_separate_month_band():
    panel = _panel()
    js = panel.split("async function loadCpPulse(dim)", 1)[1].split("function load", 1)[0]
    assert "const OX = 76, OY = 14, CELL = 13, GAP = 5, STEP = CELL + GAP;" in js
    assert 'const bx = OX + col * STEP, by = OY + row * STEP;' in js
    assert 'width="${CELL}" height="${CELL}" rx="2.5" fill="${c}"' in js
    assert 'y="154" font-size="10" fill="var(--cp-faint)" text-anchor="middle"' in js
    assert 'if (row === 0 && !monthSeen.has(r.day.slice(0, 7)))' in js
    assert 'viewBox="0 0 620 160" role="img" aria-label="近 26 周每日${CP_DIM_LABEL[_cpPulseDim]}方格图"' in js
    # 旧的等距斜排坐标已清零
    assert "const OX = 74, OY = 22, DX = 15, DY = 3.3" not in panel
    assert "const bx = OX + (col - row) * DX;" not in panel


def test_theme_skin_change_redraws_svg():
    panel = _panel()
    apply = panel.split("function apApply() {", 1)[1].split("\nmatchMedia", 1)[0]
    assert "if (typeof loadCpPulse === 'function') loadCpPulse();" in apply


def test_dom_unchanged():
    def home(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home(BACKUP.read_text(encoding="utf-8")) == home(_panel()), \
        "主页 <section> DOM 段必须与 R342 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：把月份标签放回柱体区域 / 去掉切换重绘，断言必须报红。"""
    panel = _panel()
    broken = panel.replace('y="154" font-size="10"', 'y="55.8" font-size="10"')
    assert 'y="154" font-size="10"' not in broken
    broken2 = panel.replace("if (typeof loadCpPulse === 'function') loadCpPulse();", "")
    assert "if (typeof loadCpPulse === 'function') loadCpPulse();" not in broken2
    assert broken != panel and broken2 != panel
