#!/usr/bin/env python
"""通用 URL / 本地文本入口（P2）。

把网页文章或本地 md/txt/html 写进现有 catalog/transcripts 体系，
之后自动走摘要 → 忠实度抽检 → build_kb → ima 投递，不需要改抖音链路。

设计约束（避免给现有链路带出新问题）：
- 平台单独记为 web / file，uid 用 `platform:hash`，不与抖音条目冲突；
- 文本已结构化，跳过 LLM 纠错与 Whisper 幻觉检测（polish/halluc 直接置 ok/clean）；
- 用户主动导入，keep_status 直接 keep，不再跑抖音专用的价值过滤；
- media_kind=article，关键帧/OCR 队列不会拾取；
- 同一 URL / 同一文件内容重复导入会跳过，不覆盖已有摘要和纠错结果；
- --dry-run 只看不写。

用法：
  python scripts/ingest_generic.py url https://example.com/article --dry-run
  python scripts/ingest_generic.py file ./docs/note.md --bucket 知识与效率
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
NOTE_DIR = ROOT / "generic-kb"
MAX_BYTES = 2_000_000
TIMEOUT = 30
UA = "Mozilla/5.0 (compatible; DouyinKB-GenericIngest/1.0)"


class Extractor(HTMLParser):
    """只取正文，不取 script/style/导航噪声。"""

    SKIP = {"script", "style", "noscript", "svg", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.main_depth = 0
        self.in_title = False
        self.in_h1 = False
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.all_parts: list[str] = []
        self.main_parts: list[str] = []
        self.author = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip += 1
            return
        if tag in {"article", "main"}:
            self.main_depth += 1
        if tag == "title":
            self.in_title = True
        if tag == "h1":
            self.in_h1 = True
        if tag == "meta":
            d = {k.lower(): (v or "") for k, v in attrs}
            if d.get("name", "").lower() == "author" or d.get("property", "").lower() in {
                "article:author", "og:article:author"
            }:
                self.author = d.get("content", "").strip()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP and self.skip:
            self.skip -= 1
            return
        if tag in {"article", "main"} and self.main_depth:
            self.main_depth -= 1
        if tag == "title":
            self.in_title = False
        if tag == "h1":
            self.in_h1 = False

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        s = data.strip()
        if not s:
            return
        self.all_parts.append(s)
        if self.main_depth:
            self.main_parts.append(s)
        if self.in_title:
            self.title_parts.append(s)
        if self.in_h1:
            self.h1_parts.append(s)

    def text(self) -> str:
        # 有 article/main 就优先正文，短文章也别让导航/页脚混进来
        parts = self.main_parts if len("".join(self.main_parts)) >= 50 else self.all_parts
        out: list[str] = []
        for s in parts:
            line = re.sub(r"\s+", " ", s).strip()
            if not line:
                continue
            if out and out[-1] == line:
                continue
            out.append(line)
        return "\n".join(out)


def clean_text(raw: str) -> str:
    raw = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", x).strip() for x in raw.split("\n")]
    out: list[str] = []
    blank = 0
    for line in lines:
        if not line:
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        out.append(line)
    return "\n".join(out).strip()


def fetch_url(url: str) -> tuple[str, str, str, str]:
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("只支持 http/https 链接")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read(MAX_BYTES + 1)
        ctype = resp.headers.get("Content-Type", "")
    if len(raw) > MAX_BYTES:
        raise ValueError(f"网页超过 {MAX_BYTES // 1024 // 1024}MB，先本地裁剪后再导入")
    charset = "utf-8"
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    body = raw.decode(charset, errors="ignore")
    if "html" in ctype.lower() or "<html" in body[:2000].lower():
        ex = Extractor()
        ex.feed(body)
        title = " ".join(ex.title_parts) or " ".join(ex.h1_parts)
        return clean_text(ex.text()), title.strip(), ex.author.strip(), ctype
    return clean_text(body), "", "", ctype


def read_file(path: Path) -> tuple[str, str, str, str]:
    if not path.is_file():
        raise ValueError(f"文件不存在：{path}")
    if path.suffix.lower() not in {".md", ".txt", ".html", ".htm"}:
        raise ValueError("仅支持 .md / .txt / .html / .htm，其他格式请先转成文本")
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError(f"文件超过 {MAX_BYTES // 1024 // 1024}MB，请先拆分")
    body = raw.decode("utf-8", errors="ignore")
    if path.suffix.lower() in {".html", ".htm"}:
        ex = Extractor()
        ex.feed(body)
        title = " ".join(ex.title_parts) or " ".join(ex.h1_parts)
        return clean_text(ex.text()), title.strip(), ex.author.strip(), "text/html"
    return clean_text(body), "", "", "text/plain"


def derive(title: str, text: str, given: str, fallback: str) -> str:
    if given.strip():
        return given.strip()
    if title.strip():
        return title.strip().lstrip("#").strip()[:120]
    first = next((x for x in text.split("\n") if x.strip()), "")
    return first.lstrip("#").strip()[:120] if first else fallback[:120]


def make_note(uid: str, native_id: str, title: str, author: str,
              url: str, platform: str, text: str) -> str:
    desc = next((x for x in text.split("\n") if x.strip()), title)[:300]
    return "\n".join([
        "---",
        f'generic_id: "{native_id}"',
        f'title: "{title.replace(chr(34), chr(39))}"',
        f'author: "{author.replace(chr(34), chr(39))}"',
        f'source_url: "{url}"',
        f'observed_at: "{datetime.now(timezone.utc).isoformat(timespec="seconds")}"',
        "tags: []",
        f'source: "generic-{platform}"',
        "---",
        "",
        f"# {title}",
        "",
        "## 原始材料",
        "",
        "### 原始描述",
        "",
        desc,
        "",
        "## 正文",
        "",
        text,
        "",
        "## Source",
        "",
        url,
        "",
    ])


def ingest(args: argparse.Namespace) -> int:
    if args.kind == "url":
        text, auto_title, author, ctype = fetch_url(args.target)
        platform = "web"
        source_url = args.target
        seed = args.target
    else:
        path = Path(args.target).expanduser().resolve()
        text, auto_title, author, ctype = read_file(path)
        platform = "file"
        source_url = path.as_uri()
        seed = f"{path}|{text}"

    if len(text) < args.min_chars:
        raise ValueError(f"正文只有 {len(text)} 字（低于 --min-chars {args.min_chars}），疑似抓取失败")

    title = derive(auto_title, text, args.title, "无标题")
    author = (args.author or author).strip()
    native_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    uid = f"{platform}:{native_id}"
    note_dir = Path(args.note_dir)
    note_path = note_dir / f"{native_id}.md"

    print(f"来源：{platform}　{args.target}")
    print(f"标题：{title}")
    print(f"作者：{author or '（未知）'}　正文 {len(text)} 字　类型 {ctype}")
    print(f"uid：{uid}")
    if args.dry_run:
        print("--- 正文预览 ---")
        print(text[:300])
        print("--- dry-run：未写入任何文件 or 数据库 ---")
        return 0

    conn = sqlite3.connect(args.db, timeout=30)
    exists = conn.execute("select 1 from items where uid = ?", (uid,)).fetchone()
    if exists:
        conn.close()
        print("该来源已入库，跳过（不会覆盖已有摘要/纠错）。")
        return 0

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    note_dir.mkdir(parents=True, exist_ok=True)
    note_path.write_text(
        make_note(uid, native_id, title, author, source_url, platform, text),
        encoding="utf-8",
    )
    try:
        conn.execute(
            """insert into items
               (uid, platform, native_id, title, author, observed_at, source_url,
                bucket, transcript_status, transcript_len, note_path, source,
                first_seen, last_seen, media_kind, image_urls, ocr_text,
                image_ocr_status, cover_url, play_urls, play_urls_at,
                keyframe_status, keep_status, keep_score, keep_reason)
               values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, platform, native_id, title, author, now, source_url,
             args.bucket or "未归类", "ok", len(text), str(note_path),
             f"generic-{platform}", now, now, "article", "", "", "done", "",
             "", "", "", "keep", 10, "用户主动导入，跳过抖音价值过滤"),
        )
        store.save_transcript(
            conn, uid=uid, native_id=native_id, text=text, duration=0,
            model="generic-import", status="ok", halluc_status="clean",
            halluc_note="非 ASR 文本，跳过幻觉检测", platform=platform,
        )
        conn.execute(
            """update transcripts set polished=?, polish_status='ok',
               polish_model='generic-import', polish_note='原文已结构化，跳过 LLM 纠错'
               where uid=?""",
            (text, uid),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        note_path.unlink(missing_ok=True)
        conn.close()
        raise
    conn.close()
    print(f"已入库：{uid}；笔记：{note_path}")
    print("后续由守护自动摘要 → 抽检 → 进卷；本脚本不直接上传 ima。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="通用 URL / 本地文本入库")
    sub = ap.add_subparsers(dest="kind", required=True)
    for kind, help_text in (("url", "网页文章"), ("file", "本地 md/txt/html")):
        p = sub.add_parser(kind, help=help_text)
        p.add_argument("target", help="链接或本地路径")
        p.add_argument("--title", default="", help="覆盖标题")
        p.add_argument("--author", default="", help="覆盖作者")
        p.add_argument("--bucket", default="", help="指定分类，留空=未归类")
        p.add_argument("--min-chars", type=int, default=120, help="正文最少字数，默认 120")
        p.add_argument("--dry-run", action="store_true", help="只看不写")
        p.add_argument("--db", default=str(DB), help="数据库路径（调试用）")
        p.add_argument("--note-dir", default=str(NOTE_DIR), help="笔记目录（调试用）")
    args = ap.parse_args()
    try:
        return ingest(args)
    except (ValueError, urllib.error.URLError, OSError) as exc:
        print(f"导入失败：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
