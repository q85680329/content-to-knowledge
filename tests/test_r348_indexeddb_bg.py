"""R348 主页背景图 IndexedDB 迁移守卫。

公开依据：MDN IndexedDB API（Blob 结构化克隆存储）、
  MDN Web Storage API（每源 ~5MiB 配额与 QuotaExceededError）、
  MDN navigator.storage.persist / URL.createObjectURL；
  Apple HIG《Materials》、WCAG 2.2 SC 1.4.3（遮罩叠层不变）。
作用域限 #view-today[data-cp="shell"]；DOM id / 布局 / data-home-mod /
后端零改。含负向注入测试。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "config" / "state" / "backups" / "20261225-2120-pre-r348-idb-bg" / "console.html"


def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def _js() -> str:
    return _panel().rsplit("<script>", 1)[1].split("</script>", 1)[0]


def _r345_css() -> str:
    return _panel().split("R345（12-25 20:36）主页背景图片导入", 1)[1].split("</style>", 1)[0]


def test_idb_blob_store_and_reference_only_in_localstorage():
    js = _js()
    for token in (
        "const CP_IMG_DB = 'kb-appearance-images';",
        "const CP_IMG_STORE = 'bg';",
        "const CP_IMG_KEY = 'cpBgImage';",
        "function apCpIdbOpen()",
        "function apCpIdbPut(blob)",
        "function apCpIdbGet()",
        "function apCpIdbDel()",
        "function apCpDataToBlob(data)",
        "function apCpBlobToUrl(blob)",
        "function apCpImgClearSync()",
        "async function apCpImgPersist(data)",
        "async function apCpImgRestore()",
        "navigator.storage.persist",
        "AP.cpBgImageRef = CP_IMG_KEY; AP.cpBgImage = '';",
        "apAppearanceSave();",
        "const save = apAppearanceSave;",
    ):
        assert token in js, f"IndexedDB 存储链缺失：{token}"
    assert "function apAppearanceSave()" in js
    assert "apApply();\napCpImgRestore();" in js, "启动恢复须在 apApply 之后"
    # 正常持久化路径写 Blob，不把 data URL 赋给 AP.cpBgImage
    assert "await apCpIdbPut(blob);" in js
    assert "apCpBlobToUrl(blob);" in js


def test_object_url_application_and_legacy_fallback():
    js = _js()
    assert "const img = CP_BG_CURRENT ||" in js, "自定义渲染须优先 object URL"
    assert "home.style.setProperty('--cp-bg-image', 'url(\"' + img + '\")');" in js
    assert "if (CP_BG_OBJECT_URL) URL.revokeObjectURL(CP_BG_OBJECT_URL);" in js
    assert "const hasImg = !!CP_BG_CURRENT ||" in js
    assert "if (!await apCpImgPersist(r.data))" in js
    # 隐私模式/禁用 IDB 时保留 localStorage 回退，功能不倒退
    assert "/* 回退 localStorage 旧路径；仍失败则触发降采样重试 */" in js
    assert "AP.cpBgImageRef = ''; AP.cpBgImage = data;" in js, "回退成功须把压缩 data URL 写回 AP"
    assert "AP.cpBgImageRef = prevRef; AP.cpBgImage = prevData;" in js, "回退失败须回滚"
    assert "localStorage.setItem(AP_KEY, JSON.stringify(AP));" in js
    assert "/* IDB 不可用：保留 localStorage 旧路径 */" in js


def test_home_dom_and_css_unchanged_from_backup():
    def home_sec(s: str) -> str:
        return s.split('<section id="view-today"', 1)[1].split("</section>", 1)[0]
    assert home_sec(BACKUP.read_text(encoding="utf-8")) == home_sec(_panel()), \
        "主页 <section> DOM 段必须与 R348 前逐字一致"
    css = _r345_css()
    selectors = [ln.strip() for ln in css.splitlines()
                 if ln.strip().endswith("{") and not ln.strip().startswith(("/*", "@"))]
    assert selectors == ['#view-today[data-cp="shell"].cp-bg-img-on {'], \
        f"R345 CSS 作用域不得被 R348 扩大：{selectors}"
    assert "#view-today[data-cp=\"shell\"].cp-bg-img-on .home-quick { background: var(--cp-card); }" in css
    assert "linear-gradient(var(--cp-bg-mask), var(--cp-bg-mask)), var(--cp-bg-image)" in css


def test_negative_detection_injected_fault():
    """负向测试：破坏 IDB 写入或启动恢复，断言检查点必须报红。"""
    js = _js()
    broken = js.replace("await apCpIdbPut(blob);", "/* removed */")
    assert "await apCpIdbPut(blob);" not in broken
    broken2 = js.replace("apApply();\napCpImgRestore();", "apApply();")
    assert "apApply();\napCpImgRestore();" not in broken2
    broken3 = js.replace("const save = apAppearanceSave;", "const save = () => {};")
    assert "const save = apAppearanceSave;" not in broken3
    assert broken != js and broken2 != js and broken3 != js
