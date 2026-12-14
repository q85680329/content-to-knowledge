#!/usr/bin/env python
"""公众号文章正文自动补抓（导入链可选步骤）。

背景：Moect 导出公众号收藏时经常"未取得文章正文"，只剩标题+URL+提示。
本模块在**导入时**对这些条目请求公开文章页，用 source_adapters 已有的
``_Wechat正文Extractor`` 从 ``#js_content`` 取正文，把正文补进 SourceDoc。

**安全边界（Q191 守卫锁定）**
- 只请求 ``https://mp.weixin.qq.com`` 的公开文章 URL；不读微信库、不解密
  微信本地数据库、不用微信登录态/Cookie、不模拟客户端；
- 只有正文疑似缺失（含「未取得文章正文」提示，或长度 < min_chars）才抓；
  已有完整正文的条目绝不发起网络请求；
- 普通浏览器 UA + 超时 + 响应大小上限；重定向离开 mp.weixin.qq.com 直接拒绝；
- 抓不到（验证页/已删除/网络错误）保留原正文并只警告，绝不让导入失败；
- 批量抓取之间可配置 pause 限速；调用方 dry-run 时必须 enabled=False。

本模块只产出新的 SourceDoc，不写数据库、不碰四态/ima——落库仍走
ingest_generic.ingest_doc 单一入口。
"""
from __future__ import annotations

import sys
import time
import urllib.request
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import source_adapters as sa  # noqa: E402

MP_HOST = "mp.weixin.qq.com"
FAILURE_MARK = "未取得文章正文"
MIN_ENRICH_CHARS = 200      # 低于此长度视为"正文疑似不足"，尝试补抓
MIN_FETCHED_CHARS = 80      # 抓到的正文低于此长度视为失败（验证页/空壳）
# 公众号文章常把封面/插图做成内联 base64，HTML 可达数 MB；上限留足但要防失控。
MAX_HTML_BYTES = 32 * 1024 * 1024
DEFAULT_TIMEOUT = 12
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
ANTI_CRAWL_MARKS = ("当前环境异常", "环境异常，", "请在微信客户端打开", "去验证后重试")


def is_mp_url(url: str) -> bool:
    """只允许 https://mp.weixin.qq.com/...，不接受其它域名或协议。"""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() == MP_HOST


def needs_enrich(doc: sa.SourceDoc, min_chars: int = MIN_ENRICH_CHARS) -> bool:
    """是否值得联网补抓：仅微信收藏 + 公众号链接 + 正文疑似不足。"""
    if doc.platform != "wechatfav":
        return False
    if not is_mp_url(doc.url):
        return False
    body = str(doc.text or "").strip()
    if FAILURE_MARK in body:
        return True
    return len(body) < max(1, int(min_chars))


def fetch_article(url: str, *, opener=None, timeout: int = DEFAULT_TIMEOUT,
                  max_bytes: int = MAX_HTML_BYTES) -> tuple[str, str]:
    """抓公开文章页的 ``#js_content`` 正文，返回 (正文, 标题)。

    ``opener`` 仅用于测试注入；生产用标准库 urlopen。不带 Cookie、不模拟登录。
    """
    if not is_mp_url(url):
        raise ValueError(f"非公众号公开链接，拒绝联网：{url[:80]}")
    op = opener or urllib.request.urlopen
    req = urllib.request.Request(
        url,
        headers={"User-Agent": BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    with op(req, timeout=timeout) as resp:
        final_url = str(getattr(resp, "url", "") or "")
        if final_url and not is_mp_url(final_url):
            raise ValueError("重定向离开公众号域名，拒绝采用正文")
        raw = resp.read(max_bytes)
        if len(raw) >= max_bytes:
            raise ValueError("文章页过大，放弃补抓")
        ctype = str(resp.headers.get("Content-Type", "") if hasattr(resp, "headers") else "")
        charset = "utf-8"
        if "charset=" in ctype.lower():
            charset = ctype.lower().split("charset=", 1)[1].split(";", 1)[0].strip()
        html = raw.decode(charset, errors="ignore")

    ex = sa._Wechat正文Extractor()
    ex.feed(html)
    body = sa.clean_body(ex.text())
    if any(mark in body for mark in ANTI_CRAWL_MARKS):
        raise ValueError("文章页是验证/反爬页面，未取到正文")
    if len(body) < MIN_FETCHED_CHARS:
        raise ValueError(f"未取到有效正文（仅 {len(body)} 字）")
    return body, " ".join(ex.title_parts).strip()


def enrich_doc(doc: sa.SourceDoc, *, enabled: bool = True, opener=None,
               min_chars: int = MIN_ENRICH_CHARS, timeout: int = DEFAULT_TIMEOUT,
               pause: float = 0.0) -> tuple[sa.SourceDoc, dict]:
    """尝试补齐一条 SourceDoc 的正文；任何失败都保留原文，不让导入失败。

    返回 ``(doc_or_new_doc, info)``；info 含 attempted/ok/reason/before/after。
    """
    info = {"attempted": False, "ok": False, "reason": "未启用",
            "before": len(str(doc.text or ""))}
    if not enabled or not needs_enrich(doc, min_chars):
        return doc, info
    info["attempted"] = True
    if pause > 0:
        time.sleep(pause)  # 轻量限速：连续抓多篇文章时避免密集请求
    try:
        body, fetched_title = fetch_article(doc.url, opener=opener, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 网络/解析错误一律降级
        info["reason"] = f"{type(exc).__name__}: {exc}"[:160]
        info["after"] = info["before"]
        return doc, info
    title = str(doc.title or "").strip()
    if not title or title.startswith("微信收藏 "):
        title = fetched_title or title
    new_doc = replace(
        doc,
        text=body,
        title=title,
        extra={**dict(doc.extra or {}), "enriched_by": "mp_public_fetch"},
    )
    info.update(ok=True, reason="", after=len(body))
    return new_doc, info
