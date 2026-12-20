"""R274：公众号文章在线抓正文（fetch_wechat_article）+ web 通道接入。

覆盖纯函数层（不发网络请求）：
  · _strip_base64：剥掉 base64 内联图片
  · extract：HTML → 正文（复用项目既有的 _Wechat正文Extractor）
  · extract_title：从 <h1 id="activity-name"> 取真实标题
  · _classify_failure：区分「被微信拦」与「文章失效空白壳页」
  · doc_from_url 对公众号走专用通道的判定

端到端（真实抓取）由 scripts/verify_ima_inbox.py 之外的实跑验证覆盖：
本文件只保证判据与纯函数不回归。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_wechat_article as fwa  # noqa: E402


# ── base64 剥离 ───────────────────────────────────────────────────────


def test_strip_base64_removes_inline_images():
    html = '<p>正文</p><img src="data:image/png;base64,AAAA' + "B" * 300 + '">'
    out = fwa._strip_base64(html)
    assert "base64" not in out
    assert "<p>正文</p>" in out


def test_strip_base64_keeps_normal_images():
    html = '<img src="https://mmbiz.qpic.cn/a.jpg">'
    assert "mmbiz.qpic.cn" in fwa._strip_base64(html)


def test_strip_base64_keeps_short_data_uri():
    """短 data URI 不是 base64 图（可能是内联 svg），不该被误删。"""
    html = '<img src="data:image/svg+xml;utf8,<svg/>">'
    assert "svg" in fwa._strip_base64(html)


# ── 正文提取 ──────────────────────────────────────────────────────────


def test_extract_returns_body_from_js_content():
    html = ('<h1 class="rich_media_title " id="activity-name">标题</h1>'
            '<div id="js_content"><p>第一段正文内容，足够长以通过五十字的下限校验，'
            '这里再补一些字让它更长，确保提取器认为这是有效的正文内容。</p>'
            '<p>第二段。</p></div>')
    text, err = fwa.extract(html)
    assert err == ""
    assert "第一段正文内容" in text


def test_extract_reports_failure_when_too_short():
    html = '<div id="js_content"><p>太短</p></div>'
    text, err = fwa.extract(html)
    assert text == ""
    assert err


def test_extract_failure_mentions_shell_page():
    """失效文章返回空白壳页 → 错误信息要说清「文章可能已失效」。"""
    html = "<html><head><title></title></head><body><div></div></body></html>"
    _text, err = fwa.extract(html)
    assert "失效" in err or "无正文容器" in err


# ── 标题提取 ──────────────────────────────────────────────────────────


def test_extract_title_from_activity_name_with_class_before_id():
    """实测形态：`<h1 class="rich_media_title " id="activity-name">`。

    正则若要求 id 紧跟 <h 会漏掉 → 标题退化成域名。
    """
    html = ('<h1 class="rich_media_title " id="activity-name">\n'
            '<span class="js_title_inner">真实标题文字</span></h1>')
    assert fwa.extract_title(html) == "真实标题文字"


def test_extract_title_strips_inner_span():
    html = '<h1 id="activity-name"><span>嵌套标题</span></h1>'
    assert fwa.extract_title(html) == "嵌套标题"


def test_extract_title_decodes_entities():
    html = '<h1 id="activity-name">A &amp; B &lt;C&gt;</h1>'
    assert fwa.extract_title(html) == "A & B <C>"


def test_extract_title_fallback_to_any_heading():
    html = "<h2>普通标题</h2>"
    assert fwa.extract_title(html) == "普通标题"


def test_extract_title_empty_when_no_heading():
    assert fwa.extract_title("<p>没有标题</p>") == ""


# ── 失败分类 ──────────────────────────────────────────────────────────


def test_classify_blocked_page():
    html = "<html><body>环境异常，请在微信客户端打开</body></html>"
    assert "拦截" in fwa._classify_failure(html)


def test_classify_shell_page():
    html = "<html><body></body></html>"
    msg = fwa._classify_failure(html)
    assert "失效" in msg or "无正文容器" in msg


# ── web 通道接入 ──────────────────────────────────────────────────────


def test_doc_from_url_routes_wechat_to_special_path():
    """公众号链接必须走专用通道（通用通道撞 2MB 上限 + 不认 js_content）。"""
    import inspect
    from source_adapters import doc_from_url
    src = inspect.getsource(doc_from_url)
    assert "mp.weixin.qq.com" in src
    assert "fetch_wechat_article" in src


def test_doc_from_url_keeps_generic_path_for_other_urls():
    """非公众号链接仍走原通用通道（行为不变）。"""
    import inspect
    from source_adapters import doc_from_url
    src = inspect.getsource(doc_from_url)
    assert "from ingest_generic import fetch_url" in src


def test_max_download_is_large_enough_for_wechat_pages():
    """实测公众号页 4.17MB（base64 内联图）→ 下载上限必须够。"""
    assert fwa.MAX_DOWNLOAD >= 5_000_000


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
