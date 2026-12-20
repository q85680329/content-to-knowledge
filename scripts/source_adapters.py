#!/usr/bin/env python
"""多平台来源适配器（P2 归拢）：把异构内容归一成 SourceDoc。

**为什么单独一层**
``ingest_generic.py`` 已把「文本 → catalog/transcripts」这件事做对且被
Q184 守卫锁住（单一写库入口 store.upsert_item、幂等、dry-run）。本模块只做
「各平台原始素材 → 干净文本 + 元数据」，不碰数据库、不写笔记文件，因此
不会给已验证的落库链带出新问题。调用方（ingest_sources）拿 SourceDoc 去
复用 ingest_generic 的落库函数。

**支持的来源**
- bookmark：Netscape 书签 HTML（Chrome/Firefox/Edge 导出），逐条拆成 URL；
- wechat：公众号文章。只处理**本地导出 md/txt**（在线抓正文要走 js_content
  容器专用解析，且平台反爬易变，见 wechat_from_html），需要用户提供素材；
- xhs：小红书笔记，只处理**本地导出 md/txt**（在线抓取需扫码 Cookie，
  参考 RedLink/xhs-extractor 的做法，不在本模块内做登录）；
- wps：WPS/本地办公文件（docx/xlsx/pdf/pptx/ofd/rtf/图片…），复用
  ingest_wps.py 已有的 14 种解析器；
- wechat_fav：微信「收藏」的 Moect 导出目录（data.json + Markdown/*.md），
  只读本地导出文件，不碰微信数据库/登录态；公众号文章正文优先取 md，
  缺失时回退 data.json 的 blocks（联网保存的正文挂在这里）；
- web / note / image：网页 URL、纯文字、单张图片。

**统一的 SourceDoc 字段**
  text        正文（喂给 ingest 的 min_chars / transcripts）
  title       标题
  author      作者
  url         来源 URL（书签/公众号用，幂等 seed 的稳定来源）
  platform    uid 前缀，平台间天然隔离
  media_kind  统一 "article"（见下方说明）
  seed        幂等 hash 的输入串（同来源重复导入得到同一 uid）

**media_kind 为什么统一 article（2026-12-14 的约束）**
本项目对 media_kind 的消费全是 ``== image`` / ``!= image`` / ``== video``
的隐式二分：article 若被当成 image 会进 download_albums 找图片地址、被当
video 会进关键帧队列；反过来新条目写成 image 但没 image_urls，会被
download_albums 反复拾取。用户主动导入的文本/图文材料已自带正文，不需要
再走 OCR/关键帧队列，所以统一写 article —— 这是**显式决定**而非默认值，
并由 Q188 守卫锁定，杜绝「靠巧合正确」。
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

# 所有通用导入统一 media_kind。不要在适配器里改成 image/video。
MEDIA_KIND_GENERIC = "article"

# 来源类型 → 默认 platform 前缀。uid = platform:hash(seed)，互相隔离。
PLATFORM_BY_KIND = {
    "bookmark": "bookmark",
    "wechat": "wechat",
    "xhs": "xiaohongshu",
    "wps": "wps",
    "wechat_fav": "wechatfav",  # 微信收藏，与公众号 wechat 分开命名空间
    "web": "web",
    "note": "note",
    "image": "image",
    "obsidian": "obsidian",  # Obsidian 收件箱手写笔记（R193）
    "report": "report",      # 公司数据报表 xlsx/csv（R195）
}


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 YAML frontmatter 的标量字段，返回 (字段字典, 去掉头部的正文)。

    不引第三方 YAML（沿用 _strip_frontmatter 的极简口径），新增支持
    id / bucket / source / tags / created 等收件箱字段。标量只取单行、
    去掉配对引号；数组/多行值保持原样字符串，交给调用方按需处理。
    """
    fields: dict[str, str] = {}
    if not text.startswith("---"):
        return fields, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return fields, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return fields, text
    for line in lines[1:end]:
        m = re.match(r"\s*([A-Za-z_][\w-]*)\s*[:：]\s*(.*?)\s*$", line)
        if not m:
            continue
        key, val = m.group(1).lower(), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        fields[key] = val
    return fields, "\n".join(lines[end + 1:]).strip()


@dataclass
class SourceDoc:
    """一个待入库的归一化文档。字段与 ingest_generic 的落库参数对齐。"""
    text: str
    title: str = ""
    author: str = ""
    url: str = ""
    platform: str = ""
    media_kind: str = MEDIA_KIND_GENERIC
    seed: str = ""
    extra: dict = field(default_factory=dict)
    # 正文以外的画面文字：图片 OCR 时把提字同时放进 text 与 ocr_text，
    # 让「搜得到」和「进卷判定」都有材料；其余来源留空。
    ocr_text: str = ""

    def __post_init__(self) -> None:
        if not self.platform:
            self.platform = "generic"
        if not self.seed:
            self.seed = self.url or self.text[:200] or self.title


# ---------------------------------------------------------------------------
# 文本文件（公众号导出 / 小红书导出 / 随手记）——共用
# ---------------------------------------------------------------------------
MD_EXTS = {".md", ".markdown", ".txt"}
WPS_TEXT_EXTS = MD_EXTS | {".html", ".htm"}


def read_text_file(path: Path) -> str:
    """读纯文本，容忍 BOM 与 GBK（公众号/小红书导出常见）。"""
    if not path.is_file():
        raise ValueError(f"文件不存在：{path}")
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _strip_frontmatter(text: str) -> tuple[str, str, str]:
    """取 YAML frontmatter 里的 title/author，正文去掉 frontmatter。

    公众号/小红书导出工具（RedLink、wechat-article-parser 等）普遍输出
    ``---\ntitle: ...\nauthor: ...\n---`` 头，这里用极简解析，不引第三方 YAML。
    """
    title = author = ""
    if not text.startswith("---"):
        return text, title, author
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return text, title, author
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return text, title, author
    for line in lines[1:end]:
        m = re.match(r"\s*(title|author|source_url)\s*[:：]\s*(.+?)\s*$", line, re.I)
        if not m:
            continue
        key, val = m.group(1).lower(), m.group(2).strip().strip('"\'')
        if key == "title":
            title = val
        elif key == "author":
            author = val
    return "\n".join(lines[end + 1:]).strip(), title, author


def clean_body(text: str) -> str:
    """统一压缩空行与行尾空白，不改写内容本身。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for line in text.split("\n"):
        out.append(re.sub(r"[ \t]+", " ", line).rstrip())
    return "\n".join(out).strip()


def doc_from_text_file(path: Path, kind: str, *, url: str = "") -> SourceDoc:
    """公众号 / 小红书 / 随手记的本地导出文件 → SourceDoc。"""
    ext = path.suffix.lower()
    if ext not in WPS_TEXT_EXTS:
        raise ValueError(f"{kind} 仅接 .md/.txt/.html，收到 {ext or '(无扩展名)'}")
    text = read_text_file(path)
    if ext in {".html", ".htm"}:
        from bs4 import BeautifulSoup
        text = BeautifulSoup(text, "html.parser").get_text("\n", strip=True)
    body, title, author = _strip_frontmatter(text)
    body = clean_body(body)
    if not title:
        title = path.stem
    platform = PLATFORM_BY_KIND[kind]
    return SourceDoc(
        text=body, title=title, author=author,
        url=url or path.resolve().as_uri(),
        platform=platform, seed=url or str(path.resolve()),
    )


# ---------------------------------------------------------------------------
# 网页 URL
# ---------------------------------------------------------------------------
def doc_from_url(url: str) -> SourceDoc:
    """抓网页正文 → web SourceDoc。

    【R274】公众号文章走**专用通道**：通用 `fetch_url` 有两个硬伤（实测）——
      ① 公众号页把图片以 base64 内联，单页常 4~5MB → 撞 MAX_BYTES 上限
         （`ValueError: 网页超过 1MB/2MB`）；
      ② 通用提取器不认 `#js_content`，公众号正文固定在那个容器里。
    → 故对 mp.weixin.qq.com 走 `fetch_wechat_article`（剥 base64 + 专用提取器），
    实测 4.17MB 的页面能稳定取出 3,511 字干净正文。
    非公众号链接仍走原通用通道（行为不变）。
    """
    if "mp.weixin.qq.com" in (url or ""):
        from fetch_wechat_article import fetch_with_title as _wx_fetch
        text, wx_title, err = _wx_fetch(url)
        if text:
            title = wx_title or urlparse(url).netloc or url[:80]
            return SourceDoc(text=clean_body(text), title=title,
                             author="", url=url,
                             platform=PLATFORM_BY_KIND["web"], seed=url)
        raise ValueError(f"公众号文章抓取失败：{err}")

    from ingest_generic import fetch_url
    text, title, author, _ctype = fetch_url(url)
    text = clean_body(text)
    if not title:
        title = urlparse(url).netloc or url[:80]
    return SourceDoc(text=text, title=title.strip(), author=author.strip(),
                     url=url, platform=PLATFORM_BY_KIND["web"], seed=url)


# ---------------------------------------------------------------------------
# 微信公众号：本地导出的 HTML → 正文（js_content 容器）
# ---------------------------------------------------------------------------
class _Wechat正文Extractor(HTMLParser):
    """只取公众号 ``#js_content`` 内的正文，跳过脚本/样式/推荐区。

    参考开源实践（wechat-article-parser / openJiuwen WeChatArticleParser）：
    公众号正文固定在 ``id="js_content"`` 容器，通用 article/main 选择器抓不到，
    必须从该容器取。这里用标准库，避免为一条来源引入新依赖。
    """
    SKIP = {"script", "style", "noscript", "svg", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.skip = 0
        self.in_content = False
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.in_title = False
        self.author = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_d = {k.lower(): (v or "") for k, v in attrs}
        if attrs_d.get("id") == "js_content":
            self.in_content = True
            self.depth = 1
            return
        if attrs_d.get("id") == "activity-name":
            self.in_title = True
        if attrs_d.get("id") in {"js_author_name", "author_name"}:
            self.in_title = "author"
        if attrs_d.get("name", "").lower() == "author":
            self.author = attrs_d.get("content", "").strip()
        if tag in self.SKIP:
            self.skip += 1
        elif self.in_content:
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip:
            self.skip -= 1
            return
        if self.in_content:
            self.depth -= 1
            if self.depth <= 0:
                self.in_content = False
        if tag == "h1" or (tag == "span" and self.in_title == "author"):
            self.in_title = False

    def handle_data(self, data: str) -> None:
        s = data.strip()
        if not s or self.skip:
            return
        if self.in_content:
            self.parts.append(s)
        if self.in_title == "author" and not self.author:
            self.author = s
        elif self.in_title is True:
            self.title_parts.append(s)

    def text(self) -> str:
        out: list[str] = []
        for s in self.parts:
            line = re.sub(r"\s+", " ", s).strip()
            if line and (not out or out[-1] != line):
                out.append(line)
        return "\n".join(out)


def wechat_from_html_file(path: Path) -> SourceDoc:
    """用户把公众号文章「另存为 HTML」后的解析入口。"""
    if path.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("公众号 HTML 需 .html/.htm；md/txt 请用 wechat 的普通文件入口")
    raw = read_text_file(path)
    ex = _Wechat正文Extractor()
    ex.feed(raw)
    body = clean_body(ex.text())
    title = " ".join(ex.title_parts).strip() or path.stem
    return SourceDoc(text=body, title=title, author=ex.author.strip(),
                     url=path.resolve().as_uri(), platform=PLATFORM_BY_KIND["wechat"],
                     seed=str(path.resolve()))


# ---------------------------------------------------------------------------
# WPS / 办公文件：复用 ingest_wps.py 的 14 种解析器
# ---------------------------------------------------------------------------
def _load_wps_parsers() -> dict[str, Callable[[Path], str]]:
    import importlib.util
    spec = importlib.util.spec_from_file_location("ingest_wps", ROOT / "scripts" / "ingest_wps.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return dict(mod.PARSERS)  # type: ignore[attr-defined]


def doc_from_office_file(path: Path, *, parsers: dict[str, Callable[[Path], str]] | None = None) -> SourceDoc:
    """WPS 云盘/本地办公文件 → SourceDoc（解析失败会抛异常，由调用方隔离）。"""
    ext = path.suffix.lower()
    if parsers is None:
        parsers = _load_wps_parsers()
    parse = parsers.get(ext)
    if parse is None:
        if ext in {".wpsonline", ".khi", ".ini"}:
            raise ValueError(f"{ext} 是云端占位文件（本地无正文），跳过")
        raise ValueError(f"暂不支持的办公格式：{ext or '(无扩展名)'}")
    text = clean_body(parse(path))
    body, fm_title, _author = _strip_frontmatter(text)
    if body.strip():
        text = body.strip()
    if not text or text.startswith("["):
        # 解析器用 [xxx] 标记「解析失败/为空」，不把它当正文入库。
        raise ValueError(f"办公文件无可入库正文：{text[:80]}")
    return SourceDoc(text=text, title=fm_title or path.stem,
                     url=path.resolve().as_uri(), platform=PLATFORM_BY_KIND["wps"],
                     seed=str(path.resolve()))


# ---------------------------------------------------------------------------
# 书签 HTML（Netscape 格式）
# ---------------------------------------------------------------------------
class _BookmarkParser(HTMLParser):
    """解析 Netscape 书签：把每个 <A HREF> 连同所在文件夹 H3 拆出来。

    只做结构解析，不抓网页正文（抓取交给 web 适配器逐条做，避免一次导入
    卡在某一个慢站点）。文件夹路径作为 bucket 建议，交由调用方决定。
    """
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.items: list[dict[str, str]] = []
        self.in_h3 = False
        self.h3_buf: list[str] = []
        self.cur_href = ""
        self.cur_text: list[str] = []
        self.in_a = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h3":
            self.in_h3 = True
            self.h3_buf = []
        elif tag == "a":
            d = {k.lower(): (v or "") for k, v in attrs}
            href = d.get("href", "").strip()
            if href.lower().startswith(("http://", "https://")):
                self.in_a = True
                self.cur_href = href
                self.cur_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3" and self.in_h3:
            name = "".join(self.h3_buf).strip()
            if name:
                self.stack.append(name)
            self.in_h3 = False
        elif tag == "dl" and self.stack:
            self.stack.pop()
        elif tag == "a" and self.in_a:
            title = re.sub(r"\s+", " ", "".join(self.cur_text)).strip()
            self.items.append({"url": self.cur_href, "title": title,
                               "folder": "/".join(self.stack)})
            self.in_a = False
            self.cur_href = ""

    def handle_data(self, data: str) -> None:
        if self.in_h3:
            self.h3_buf.append(data)
        elif self.in_a:
            self.cur_text.append(data)


def bookmark_items(path: Path) -> list[dict[str, str]]:
    """Netscape 书签 HTML → [{url,title,folder}]，按 URL 去重（首次优先）。"""
    raw = read_text_file(path)
    ex = _BookmarkParser()
    ex.feed(raw)
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for it in ex.items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out


def doc_from_bookmark(item: dict[str, str], *, fetch: Callable[[str], SourceDoc] | None = None) -> SourceDoc:
    """单条书签 → SourceDoc。

    默认只用书签自身的 title/url 作正文（够短、幂等、零网络）；调用方若传
    fetch，则改用它抓正文（会慢，逐条隔离）。
    """
    url = item["url"]
    if fetch is not None:
        return fetch(url)
    title = item.get("title") or urlparse(url).netloc
    folder = item.get("folder", "")
    text = "\n".join(x for x in (title, url, folder) if x)
    return SourceDoc(text=text, title=title, url=url,
                     platform=PLATFORM_BY_KIND["bookmark"], seed=url,
                     extra={"folder": folder})


# ---------------------------------------------------------------------------
# 微信收藏（Moect 导出目录）：data.json + Markdown/*.md
# ---------------------------------------------------------------------------
# 事实依据（Moect v1.3.3 core/favorites.py，GPL-3.0）：
#   export_favorites 写出 data.json = {"items":[ {...}, ... ]}，每条含
#   id/title/type/type_name/source/link/text/blocks/markdown；markdown 值是
#   "Markdown/{id}_{title}.md" 相对路径；逐条 md 形如：
#     # 标题\n\n收藏类型：链接 / 文章\n来源：xxx\n\n原链接：<url>\n\n正文…
#   公众号正文若导出时勾选，会作为额外 block 附在 item['blocks'];
#   微信收藏 id（fav_db_item.local_id）在同一账号内稳定 → 天然幂等 seed。
# 本适配器只读导出目录里的这两个文件，不解密、不联网、不碰微信库。
WXFAV_MD_META_RE = re.compile(r"^(收藏类型|来源|原链接)[：:]")


def wechat_fav_items(export_dir: Path) -> list[dict]:
    """Moect 收藏导出目录 → item 列表（读 data.json 的结构化元数据）。

    返回每条的原始 dict（含 id/title/source/link/markdown/text/type_name），
    由 doc_from_wechat_favorite 转成 SourceDoc。找不到 data.json 会明确报错。
    """
    if not export_dir.is_dir():
        raise ValueError(f"微信收藏导出目录不存在：{export_dir}")
    data_path = export_dir / "data.json"
    if not data_path.is_file():
        raise ValueError(f"导出目录缺少 data.json：{export_dir}")
    try:
        data = json.loads(data_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"data.json 解析失败：{exc}") from exc
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("data.json 没有 items 数组（可能不是 Moect 收藏导出）")
    return [it for it in items if isinstance(it, dict)]


def _wxfav_markdown_body(md_path: Path) -> tuple[str, str, str]:
    """读 Moect 逐条 md，剥掉它自造的元数据行，返回 (正文, 标题, 来源)。

    同时兼容 YAML frontmatter（部分二次导出工具会加），不改写正文内容。
    """
    raw = read_text_file(md_path)
    # 先吃掉可能的 YAML frontmatter
    body, fm_title, fm_author = _strip_frontmatter(raw)
    title = fm_title
    source = fm_author
    kept: list[str] = []
    for line in body.split("\n"):
        s = line.strip()
        if s.startswith("# ") and not title:
            title = s[2:].strip()
            continue
        if s.startswith("原链接："):
            continue  # URL 走 item['link']，避免正文被 <...> 包住
        m = WXFAV_MD_META_RE.match(s)
        if m:
            key = m.group(1)
            val = s.split("：", 1)[-1].split(":", 1)[-1].strip()
            if key == "来源" and not source:
                source = val
            continue  # 收藏类型/来源行不是正文
        kept.append(line)
    return clean_body("\n".join(kept)), title, source


def _wxfav_blocks_text(blocks) -> str:
    """从 Moect data.json 的 blocks 递归提取正文（公众号联网正文的兜底来源）。

    依据 Moect core/favorites.py::export_favorites：公众号文章（type=5，
    ``mp.weixin.qq.com``）勾选「联网保存正文」后，正文经
    ``item['blocks'].extend(article)`` 挂到 blocks；逐条 md 也是由这些 block
    拼出来的。正常导出时 md 已含正文，但若只拷了 data.json、或 md 为空/缺失，
    blocks 就是正文的唯一来源。这里只取 text/title 字段、跳过 notice 提示，
    只读导出文件里的结构化字段，不碰微信库。
    """
    parts: list[str] = []

    def walk(nodes) -> None:
        if not isinstance(nodes, list):
            return
        for block in nodes:
            if not isinstance(block, dict):
                continue
            for key in ("title", "text"):
                val = block.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
            walk(block.get("children"))

    walk(blocks)
    return "\n".join(parts)


def doc_from_wechat_favorite(item: dict, export_dir: Path) -> SourceDoc:
    """Moect 收藏单条 → SourceDoc。

    - 正文优先级：md 文件 → item['text'] → item['blocks'] 递归文本。
      公众号文章勾选「联网保存正文」时正文挂在 blocks，前两者为空也不丢；
    - 幂等 seed 用微信收藏 id（账号内稳定），同收藏重复导出仍是同一 uid；
    - 原链接来自 item['link']；标题/来源优先 md，回退 item 字段；
    - md 相对路径做了目录穿越校验，只读导出目录内的文件。
    """
    fid = str(item.get("id", "") or "").strip()
    if not fid:
        raise ValueError("收藏条目缺 id，无法生成稳定 uid")
    rel = str(item.get("markdown", "") or "").strip()
    text = ""
    title = str(item.get("title", "") or "").strip()
    source = str(item.get("source", "") or "").strip()
    if rel:
        md_path = (export_dir / rel).resolve()
        if not md_path.is_relative_to(export_dir.resolve()):
            raise ValueError(f"markdown 路径越出导出目录：{rel}")
        if md_path.is_file():
            text, md_title, md_source = _wxfav_markdown_body(md_path)
            title = md_title or title
            source = md_source or source
    if not text:
        # md 缺失/为空时回退结构化 text 字段
        text = clean_body(str(item.get("text", "") or ""))
    if not text:
        # 公众号文章正文挂在 blocks（勾选联网保存时）：md/text 都空则从这里取，
        # 避免「只导出了 data.json」或「md 仅标题」时丢正文。
        text = clean_body(_wxfav_blocks_text(item.get("blocks")))
    if not text:
        raise ValueError(f"收藏 {fid} 无正文（导出时可勾选联网保存公众号正文）")
    link = str(item.get("link", "") or "").strip()
    return SourceDoc(
        text=text, title=title or f"微信收藏 {fid}", author=source,
        url=link, platform=PLATFORM_BY_KIND["wechat_fav"],
        seed=f"wxfav:{fid}",  # 稳定幂等；与 web/wechat 命名空间分开
        extra={"fav_id": fid, "type_name": str(item.get("type_name", "") or "")},
    )


# ---------------------------------------------------------------------------
# Obsidian 收件箱笔记 / 公司数据报表（R193 / R195）
# ---------------------------------------------------------------------------
def doc_from_obsidian_file(path: Path, *, root: Path | None = None) -> SourceDoc:
    """Obsidian 手写 .md → SourceDoc。

    frontmatter 约定（都可选）：
      id: 稳定标识 → seed=obsidian:<id>；不填则用相对路径。
      title / author / bucket / source：常规覆盖字段。
      tags: 逗号分隔标签，写入 extra['tags'] 供主题标注参考。
    """
    if path.suffix.lower() not in MD_EXTS:
        raise ValueError(f"Obsidian 笔记需 .md/.txt，收到 {path.suffix or '(无)'}")
    text = read_text_file(path)
    fields, body = parse_frontmatter(text)
    body = clean_body(body)
    if not body:
        raise ValueError("Obsidian 笔记正文为空")
    ident = (fields.get("id") or "").strip()
    if not ident:
        try:
            ident = str(path.relative_to(root)) if root else str(path.resolve())
        except ValueError:
            ident = str(path.resolve())
    tags = [t.strip() for t in re.split(r"[,，]", fields.get("tags", "")) if t.strip()]
    return SourceDoc(
        text=body,
        title=(fields.get("title") or "").strip() or path.stem,
        author=(fields.get("author") or "").strip(),
        url=(fields.get("source") or fields.get("url") or "").strip() or path.resolve().as_uri(),
        platform=PLATFORM_BY_KIND["obsidian"],
        seed=f"obsidian:{ident}",
        extra={"bucket": (fields.get("bucket") or "").strip(), "tags": tags},
    )


def doc_from_report_file(path: Path, *, parsers: dict | None = None) -> SourceDoc:
    """公司数据报表 xlsx/xls/csv → SourceDoc（R195）。

    表格结构化解析复用 ingest_wps 的 PARSERS（已是 Markdown 表格），
    platform/report 独立命名空间，避免和云端 WPS 收藏混淆。
    """
    ext = path.suffix.lower()
    if ext not in {".xlsx", ".xls", ".csv"}:
        raise ValueError(f"报表仅支持 xlsx/xls/csv，收到 {ext or '(无)'}")
    if parsers is None:
        parsers = _load_wps_parsers()
    parse = parsers.get(ext)
    if parse is None:
        raise ValueError(f"报表解析器缺失：{ext}")
    text = clean_body(parse(path))
    if not text or text.startswith("["):
        raise ValueError(f"报表无可入库内容：{text[:80]}")
    return SourceDoc(
        text=text, title=path.stem,
        url=path.resolve().as_uri(),
        platform=PLATFORM_BY_KIND["report"],
        seed=f"report:{path.resolve()}",
    )


# ---------------------------------------------------------------------------
# 纯文字 / 单张图片
# ---------------------------------------------------------------------------
def doc_from_note(text: str, title: str = "") -> SourceDoc:
    text = clean_body(text)
    if not text:
        raise ValueError("文字为空")
    return SourceDoc(text=text, title=title or text.split("\n", 1)[0][:80],
                     platform=PLATFORM_BY_KIND["note"], seed=text[:500])


def doc_from_image(path: Path) -> SourceDoc:
    """单张图片 → RapidOCR 提字。提字同时进 text 与 ocr_text。"""
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR
    if not path.is_file():
        raise ValueError(f"图片不存在：{path}")
    img = Image.open(path)
    img.thumbnail((2400, 2400))
    result, _ = RapidOCR()(img)
    if not result:
        raise ValueError("图片未识别到文字")
    lines = [str(line[1]).strip() for line in result if len(line) > 1]
    text = clean_body("\n".join(x for x in lines if x))
    if len(text) < 2:
        raise ValueError("图片 OCR 结果过短")
    return SourceDoc(text=text, title=path.stem, ocr_text=text,
                     url=path.resolve().as_uri(), platform=PLATFORM_BY_KIND["image"],
                     seed=str(path.resolve()))
