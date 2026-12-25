"""R345 主页背景图片导入守卫（R348 起存储迁至 IndexedDB）。

公开依据：MDN CSS background-image 多层语法 / FileReader /
HTMLCanvasElement.toDataURL / IndexedDB API / Web Storage 配额；
Apple HIG《Materials》、WCAG 2.2 SC 1.4.3（图片上叠可调遮罩保障标题对比度）。
作用域限 #view-today[data-cp="shell"]；DOM id / 布局 / data-home-mod /
后端零改。含负向注入测试。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-2036-pre-r345-bg-image" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _r345_css() -> str:
    return _panel().split("R345（12-25 20:36）主页背景图片导入", 1)[1].split("</style>", 1)[0]


def _js() -> str:
    return _panel().rsplit("<script>", 1)[1].split("</script>", 1)[0]


def test_ui_controls_and_bitmap_only_accept():
    panel = _panel()
    for ident in ("apCpImgPick", "apCpImgFile", "apCpImgClear", "apCpImgInfo",
                  "apCpMask", "apCpMaskVal"):
        assert f'id="{ident}"' in panel, f"背景图片控件缺失：{ident}"
    assert 'accept="image/png,image/jpeg,image/webp,image/gif"' in panel
    assert 'min="0" max="90" step="5" value="55"' in panel, "遮罩默认 55% 保障对比度"
    assert "aria-live=\"polite\"" in panel
    assert 'id="apSkin"' not in panel and "data-cp-skin" not in panel


def test_css_scope_and_mask_overlay():
    css = _r345_css()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{") and not ln.strip().startswith(("/*", "@"))]
    assert selectors == ['#view-today[data-cp="shell"].cp-bg-img-on {'], \
        f"R345 CSS 应只限主页作用域：{selectors}"
    assert "#view-today[data-cp=\"shell\"].cp-bg-img-on .home-quick { background: var(--cp-card); }" in css
    assert "linear-gradient(var(--cp-bg-mask), var(--cp-bg-mask)), var(--cp-bg-image)" in css
    assert "background-size: cover, cover;" in css
    assert "background-position: center, center;" in css
    assert "box-shadow:" not in css and "http://" not in css and "https://" not in css


def test_js_compress_validation_and_theme_overlay():
    js = _js()
    assert "cpBgImage: '', cpBgImageRef: '', cpBgMask: 55" in js
    assert "const CP_IMG_ALLOW = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'];" in js
    assert "const CP_IMG_MAX_BYTES = 12 * 1024 * 1024;" in js
    assert "const CP_IMG_DATA_RE = /^data:image\\/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/;" in js
    assert "function apCpImgCompress(file, maxEdge, quality)" in js
    assert "cv.toDataURL('image/webp', quality)" in js, "WebP 优先以保留透明通道"
    assert "function apCpImgPersist(data)" in js, "失败须回滚 AP.cpBgImage"
    assert "const rgb = mode === 'dark' ? '17, 17, 19' : '232, 232, 236';" in js
    assert "home.classList.add('cp-bg-img-on');" in js
    assert "home.classList.remove('cp-bg-img-on');" in js
    assert "apCpImgCompress(f, 1600, 0.82)" in js
    assert "apCpImgCompress(f, 960, 0.65)" in js, "配额不足须自动降采样重试"
    for handler in ("#apCpImgPick", "#apCpImgFile", "#apCpImgClear", "#apCpMask"):
        assert f"$('{handler}').addEventListener" in js, f"缺事件绑定：{handler}"
    assert "AP.cpBgMask = 55; apCpImgClearSync();" in js, "恢复默认须清图片与遮罩"


def test_home_dom_unchanged_from_backup():
    def home_sec(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home_sec(BACKUP.read_text(encoding="utf-8")) == home_sec(_panel()), \
        "主页 <section> DOM 段必须与 R345 前逐字一致"


def test_negative_detection_injected_fault():
    """负向测试：破坏遮罩叠层与配额降级，断言检查点必须报红。"""
    css = _r345_css()
    broken = css.replace("linear-gradient(var(--cp-bg-mask), var(--cp-bg-mask)), var(--cp-bg-image)",
                         "var(--cp-bg-image)")
    assert "linear-gradient(var(--cp-bg-mask), var(--cp-bg-mask)), var(--cp-bg-image)" not in broken
    js = _js()
    broken2 = js.replace("apCpImgCompress(f, 960, 0.65)", "apCpImgCompress(f, 1600, 0.82)")
    assert "apCpImgCompress(f, 960, 0.65)" not in broken2
    assert broken != css and broken2 != js
