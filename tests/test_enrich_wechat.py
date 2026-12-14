# -*- coding: utf-8 -*-
"""公众号正文自动补抓（Q191）回归测试。

验收点：
- 只请求 https://mp.weixin.qq.com，拒绝其它域名/协议/跨站重定向；
- 请求不带 Cookie/登录态；只对微信收藏的失败或过短正文联网；
- 从 #js_content 提取正文，验证页/空壳判为失败；
- 失败保留原正文不让导入失败；dry-run(enabled=False) 不联网。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ew = _load("enrich_wechat")
sa = _load("source_adapters")

BODY = ("这是一段用于测试的公众号正文内容，足够长以通过有效性校验。" * 10)
HTML = ("<html><head><h1 id=\"activity-name\">测试文章标题</h1></head><body>"
        f"<div id=\"js_content\"><p>{BODY}</p><p>第二段补充说明。</p></div>"
        "<script>这段脚本内容不应被抓进正文</script></body></html>")
MP_URL = "https://mp.weixin.qq.com/s/abc123"


class _Resp:
    def __init__(self, html: str, url: str = MP_URL, charset: str = "utf-8"):
        self.url = url
        self._raw = html.encode(charset)
        self.headers = {"Content-Type": f"text/html; charset={charset}"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self._raw if n is None or n < 0 else self._raw[:n]


def _opener(resp=None, seen=None):
    def op(req, timeout=None):
        if seen is not None:
            seen.append((req.full_url, dict(req.headers), timeout))
        if isinstance(resp, Exception):
            raise resp
        return resp if resp is not None else _Resp(HTML)
    return op


def _doc(text=BODY, url=MP_URL, platform="wechatfav"):
    return sa.SourceDoc(text=text, title="微信收藏 123", url=url,
                        platform=platform, seed="wxfav:123")


# ---------------- 域名白名单 ----------------

def test_is_mp_url_only_https_public_host():
    assert ew.is_mp_url(MP_URL)
    assert not ew.is_mp_url("http://mp.weixin.qq.com/s/abc")
    assert not ew.is_mp_url("https://evil.example.com/s/abc")
    assert not ew.is_mp_url("https://mp.weixin.qq.com.evil.com/s/abc")
    assert not ew.is_mp_url("")


def test_fetch_article_rejects_non_mp_url_without_network():
    seen = []
    with pytest.raises(ValueError, match="非公众号公开链接"):
        ew.fetch_article("https://evil.example.com/x", opener=_opener(seen=seen))
    assert seen == []


def test_fetch_article_rejects_cross_site_redirect():
    with pytest.raises(ValueError, match="重定向离开公众号域名"):
        ew.fetch_article(MP_URL, opener=_opener(_Resp(HTML, "https://evil.example.com/x")))


# ---------------- 正文提取 ----------------

def test_fetch_article_extracts_js_content_and_no_cookie():
    seen = []
    body, title = ew.fetch_article(MP_URL, opener=_opener(seen=seen))
    assert "测试文章标题" == title
    assert "用于测试的公众号正文" in body
    assert "脚本内容不应" not in body
    assert len(seen) == 1
    assert seen[0][0] == MP_URL
    assert all(k.lower() != "cookie" for k in seen[0][1])


def test_fetch_article_rejects_anti_crawl_page():
    html = "<html><body><div id=\"js_content\">当前环境异常，请去验证后重试" + ("x" * 100) + "</div></body></html>"
    with pytest.raises(ValueError, match="验证"):
        ew.fetch_article(MP_URL, opener=_opener(_Resp(html)))


def test_fetch_article_rejects_empty_shell():
    with pytest.raises(ValueError, match="未取到有效正文"):
        ew.fetch_article(MP_URL, opener=_opener(_Resp("<html><body>无正文</body></html>")))


# ---------------- 触发条件与失败降级 ----------------

def test_needs_enrich_only_wechatfav_short_or_failed_body():
    assert ew.needs_enrich(_doc("未取得文章正文，已保留原链接。" + MP_URL))
    assert ew.needs_enrich(_doc("太短")) is True
    assert ew.needs_enrich(_doc(BODY)) is False
    assert ew.needs_enrich(_doc("太短", platform="web")) is False
    assert ew.needs_enrich(_doc("太短", url="https://example.com/a")) is False


def test_enrich_doc_success_returns_new_doc_with_marker():
    doc = _doc("未取得文章正文，已保留原链接。" + MP_URL)
    new, info = ew.enrich_doc(doc, opener=_opener(), pause=0)
    assert info["attempted"] and info["ok"]
    assert info["before"] < info["after"]
    assert "用于测试的公众号正文" in new.text
    assert new.extra["enriched_by"] == "mp_public_fetch"
    assert new.title == "测试文章标题"
    assert doc.text.startswith("未取得文章正文")  # 原对象不改


def test_enrich_doc_network_failure_keeps_original():
    doc = _doc("未取得文章正文，已保留原链接。" + MP_URL)
    new, info = ew.enrich_doc(doc, opener=_opener(OSError("network down")), pause=0)
    assert info["attempted"] and not info["ok"]
    assert "network down" in info["reason"]
    assert new is doc
    assert new.text == doc.text


def test_enrich_doc_disabled_never_opens_network():
    seen = []
    doc = _doc("太短")
    new, info = ew.enrich_doc(doc, enabled=False, opener=_opener(seen=seen), pause=0)
    assert not info["attempted"]
    assert new is doc
    assert seen == []


def test_enrich_doc_skips_long_body_without_request():
    seen = []
    doc = _doc(BODY)
    new, info = ew.enrich_doc(doc, opener=_opener(seen=seen), pause=0)
    assert not info["attempted"]
    assert new is doc
    assert seen == []
