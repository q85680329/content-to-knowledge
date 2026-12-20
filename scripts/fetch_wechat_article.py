#!/usr/bin/env python
"""R274：公众号文章在线抓正文（绕过 base64 图片与 2MB 上限）。

【为什么需要它】
R200 定版的 iOS「存知识库」快捷指令第 3 步是「若输入是 URL → 用
『获取 URL 内容』取正文」。但项目的通用抓取器 `ingest_generic.fetch_url`
对公众号文章有两个硬伤（实测）：
  ① **2MB 上限**：公众号页面把图片以 base64 内联，单页常 4~5MB →
     `ValueError: 网页超过 1MB/2MB，先本地裁剪后再导入`。
  ② **通用提取器不认 `#js_content`**：公众号正文固定在
     `id="js_content"` 容器里，通用 article/main 选择器抓不到
     （`source_adapters` 的注释已写明这一点）。

而项目**早就有**专用的 `_Wechat正文Extractor`（只取 `#js_content`、
跳过 script/style/推荐区），只是它此前只用于**本地导出文件**
（`wechat_from_html_file`），在线抓取没接上。

本脚本把两者接起来：**下载 → 剥掉 base64 内联图片 → 用专用提取器取正文**。

【实测（2026-12-20）】
- 公众号页 4,172,028 字节 → 剥 base64 后 4,016,558 字节 → 正文 **3,511 字**
  （库内同一条 3,664 字，量级一致 → 抓取质量达标）。
- ⚠️ **不是所有链接都能抓**：失效文章返回 17,692 字节的**空白壳页**
  （既无 `js_content` 也无「环境异常」字样）——那是文章本身失效，
  不是被拦。抓不到就如实报错，让调用方决定跳过还是标 drop。

【与「环境异常」验证页的区别（重要）】
- 早期实测遇到的 `环境异常` 验证页（HTTP 200 但无 `#js_content`），
  与本文的「空白壳页」是**两种不同的失败**：
  - 验证页：`<html>` 里含「环境异常」「请在微信客户端打开」等字样；
  - 壳页：连这些字样都没有，正文容器也没有。
  本脚本会把两者都判为「抓不到」，但错误信息里会区分。

用法
----
    python scripts/fetch_wechat_article.py <url>              # 打印正文
    python scripts/fetch_wechat_article.py <url> --out FILE   # 写文件
    python scripts/fetch_wechat_article.py <url> --json        # 结构化输出
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from source_adapters import _Wechat正文Extractor  # noqa: E402

# 与项目既有抓取器同一套 UA（实测：UA 不是被拦的原因，
# 失效链接用任何 UA 都抓不到，有效链接用任何 UA 都能抓到）
UA = "Mozilla/5.0 (compatible; DouyinKB-GenericIngest/1.0)"

# 下载上限：公众号页含 base64 图片会到 4~5MB，这里给足
MAX_DOWNLOAD = 20_000_000

# base64 内联图片：data:image/xxx;base64,AAAA....
_B64_IMG_RE = re.compile(r"data:image/[^\"'\)\s]{100,}")

# 判「被拦」的特征字样（微信的验证页）
_BLOCK_MARKERS = ("环境异常", "请在微信客户端打开", "参数错误",
                  "去公众号", "该内容已被发布者删除")


def _strip_base64(html: str) -> str:
    """剥掉 base64 内联图片（它们占页面体积的绝大部分，且不是正文）。"""
    return _B64_IMG_RE.sub("", html)


def _classify_failure(html: str) -> str:
    """判断失败类型，返回中文说明。"""
    for m in _BLOCK_MARKERS:
        if m in html:
            return f"被微信拦截（{m}）"
    if "id=\"js_content\"" not in html and "js_content" not in html:
        return "页面无正文容器（文章可能已失效/被删，返回空白壳页）"
    return "未知失败"


def extract(html: str) -> tuple[str, str]:
    """从 HTML 提取公众号正文。返回 (正文, 失败原因)；成功时失败原因为空串。"""
    stripped = _strip_base64(html)
    ex = _Wechat正文Extractor()
    try:
        ex.feed(stripped)
    except Exception as exc:  # noqa: BLE001
        return "", f"解析异常：{type(exc).__name__}: {exc}"
    text = "".join(getattr(ex, "parts", []) or [])
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 50:
        return "", _classify_failure(html)
    return text, ""


_TITLE_ANY_RE = re.compile(
    r'<h[1-6][^>]*id=["\']activity-name["\'][^>]*>(.*?)</h[1-6]>', re.S)
_TITLE_FALLBACK_RE = re.compile(r"<h[1-6][^>]*>(.*?)</h[1-6]>", re.S)


def extract_title(html: str) -> str:
    """取公众号文章的真实标题。

    实测形态（2026-12-20）：`<h1 class="rich_media_title " id="activity-name">`
    内嵌 `<span class="js_title_inner">标题文字</span>`。
    → 正则必须允许 `id` 前有别的属性、标题内可能再套一层标签。
    """
    for pat in (_TITLE_ANY_RE, _TITLE_FALLBACK_RE):
        m = pat.search(html or "")
        if not m:
            continue
        t = re.sub(r"<[^>]+>", "", m.group(1))
        t = (t.replace("&amp;", "&").replace("&lt;", "<")
              .replace("&gt;", ">").replace("&quot;", '"')
              .replace("&nbsp;", " "))
        t = re.sub(r"\s+", " ", t).strip()
        if t:
            return t
    return ""


def fetch_with_title(url: str, timeout: int = 60, retries: int = 2) -> tuple[str, str, str]:
    """下载并提取，返回 (正文, 标题, 失败原因)。

    【为什么要重试】实测公众号页常 4~5MB（base64 内联图），
    偶发 `IncompleteRead: 4093086 bytes read, 20110 more expected`
    ——**连接在传输中断**，同一链接重试即完整读到（实测 4,211,893 字节）。
    → 判为网络抖动而非链接失效，重试即可。
    """
    if not url.lower().startswith(("http://", "https://")):
        return "", "", "只支持 http/https 链接"

    last_err = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(MAX_DOWNLOAD + 1)
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            return "", "", f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return "", "", last_err
        break
    else:  # pragma: no cover - 循环内已 return
        return "", "", last_err

    if len(raw) > MAX_DOWNLOAD:
        return "", "", f"页面超过 {MAX_DOWNLOAD // 1000000}MB"
    charset = "utf-8"
    m = re.search(r"charset=([\w\-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    try:
        html = raw.decode(charset, errors="ignore")
    except LookupError:
        html = raw.decode("utf-8", errors="ignore")
    text, err = extract(html)
    if err:
        return "", "", err
    return text, extract_title(html), ""


def fetch(url: str, timeout: int = 60) -> tuple[str, str]:
    """下载并提取。返回 (正文, 失败原因)。"""
    if not url.lower().startswith(("http://", "https://")):
        return "", "只支持 http/https 链接"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_DOWNLOAD + 1)
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return "", f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return "", f"{type(exc).__name__}: {exc}"
    if len(raw) > MAX_DOWNLOAD:
        return "", f"页面超过 {MAX_DOWNLOAD // 1000000}MB"
    # charset 判定
    charset = "utf-8"
    m = re.search(r"charset=([\w\-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    try:
        html = raw.decode(charset, errors="ignore")
    except LookupError:
        html = raw.decode("utf-8", errors="ignore")
    return extract(html)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="公众号文章在线抓正文")
    ap.add_argument("url", help="公众号文章链接")
    ap.add_argument("--out", help="输出文件（默认打印到 stdout）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--min-chars", type=int, default=50,
                    help="低于此字数视为抓取失败（默认 50）")
    args = ap.parse_args(argv)

    text, err = fetch(args.url)
    if err or len(text) < args.min_chars:
        msg = err or f"正文仅 {len(text)} 字，低于 {args.min_chars}"
        if args.json:
            print(json.dumps({"ok": False, "error": msg,
                              "chars": len(text)}, ensure_ascii=False))
        else:
            print(f"✗ 抓取失败：{msg}")
        return 1

    if args.out:
        from pathlib import Path
        Path(args.out).write_text(text, encoding="utf-8")
    if args.json:
        print(json.dumps({"ok": True, "chars": len(text),
                          "text": text}, ensure_ascii=False))
    elif not args.out:
        print(text)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
