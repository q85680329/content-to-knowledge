#!/usr/bin/env python
"""通用 URL / 本地文本入口（P2）。

把网页文章或本地 md/txt/html 写进现有 catalog/transcripts 体系，
之后自动走摘要 → 忠实度抽检 → build_kb → ima 投递，不需要改抖音链路。

设计约束（避免给现有链路带出新问题）：
- 平台单独记为 web / file，uid 用 `platform:hash`，不与抖音条目冲突；
- 文本已结构化，跳过 LLM 纠错与 Whisper 幻觉检测（polish/halluc 直接置 ok/clean）；
- 手动导入的条目，keep_status 直接 keep，不再跑抖音专用的价值过滤
  （标记串取 core.decision_policy.USER_IMPORT_MARKER，判定链认下同一条声明）；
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
import json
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
from core.decision_policy import USER_IMPORT_MARKER  # noqa: E402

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


def _persist(uid: str, platform: str, native_id: str, title: str, author: str,
             source_url: str, text: str, args: argparse.Namespace,
             state_holder: dict | None = None, *, ctype: str = "text/plain",
             ocr_text: str = "", media_kind: str = "article") -> int:
    """所有通用来源共用的唯一落库链（Q184：写 items 只走 store.upsert_item）。

    从原 ingest() 抽出的落库段，单条 url/file 与多平台适配器走同一份代码，
    避免两套口径再次分叉。参数比原来多 ocr_text/media_kind：图片 OCR 提字
    需要同时进 items.ocr_text（供检索/进卷判定），但 media_kind 仍统一
    article（见 source_adapters 模块说明，Q188 守卫）。
    """
    note_dir = Path(args.note_dir)
    note_path = note_dir / f"{native_id}.md"

    print(f"来源：{platform}　{title}")
    print(f"标题：{title}")
    print(f"作者：{author or '（未知）'}　正文 {len(text)} 字　类型 {ctype}")
    print(f"uid：{uid}")
    if args.dry_run:
        # 【R199 2026-12-14】dry-run 也要连库查重（只读连接），否则「成功 N」
        # 把已入库条目也算进去——实测预览 386 vs 实跑新增 220，预览口径失真。
        # 只读打开；库不存在/打不开不阻塞预览（按新条目预判）。
        try:
            ro = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro",
                                 uri=True, timeout=30)
            try:
                exists = ro.execute(
                    "select 1 from items where uid = ?", (uid,)).fetchone()
            finally:
                ro.close()
        except sqlite3.Error:
            exists = None
        if exists:
            print("该来源已入库（dry-run 预判）→ 正式跑将跳过，不会覆盖已有摘要/纠错。")
            if state_holder is not None:
                state_holder["action"] = "skipped"
        else:
            print("--- 正文预览 ---")
            print(text[:300])
        print("--- dry-run：未写入任何文件 or 数据库 ---")
        if state_holder is not None and "action" not in state_holder:
            state_holder["action"] = "dry_run"
        return 0

    conn = sqlite3.connect(args.db, timeout=30)
    exists = conn.execute("select 1 from items where uid = ?", (uid,)).fetchone()
    if exists:
        conn.close()
        print("该来源已入库，跳过（不会覆盖已有摘要/纠错）。")
        if state_holder is not None:
            state_holder["action"] = "skipped"
        return 0

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    note_dir.mkdir(parents=True, exist_ok=True)
    note_path.write_text(
        make_note(uid, native_id, title, author, source_url, platform, text),
        encoding="utf-8",
    )
    try:
        # 【2026-12-14】写 items 只走 store.upsert_item 单一入口：
        # 原先手写 25 列 INSERT，其中 play_urls/play_urls_at/keyframe_status 等
        # 是生产库历史迁移加的列、SCHEMA 基础表没有 → 全新库部署直接失败
        # （pytest 新库实测 "no column named play_urls"）。upsert_item 只写
        # SCHEMA 核心 17 列，靠 store.connect 的迁移兼容，是采集/sync/rebuild
        # 共用的唯一写库入口，不再维护第二套列清单。
        store.upsert_item(conn, {
            "uid": uid, "platform": platform, "native_id": native_id,
            "title": title, "author": author, "observed_at": now,
            "source_url": source_url, "bucket": args.bucket or "未归类",
            "transcript_status": "ok", "transcript_len": len(text),
            "note_path": str(note_path), "source": f"generic-{platform}",
            "media_kind": media_kind, "image_urls": "", "ocr_text": ocr_text,
        })
        # 手动导入的条目：直接 keep，跳过抖音价值过滤。
        # keep_* 三列是生产库历史迁移列、基础 SCHEMA 没有（实测新库缺列），
        # 条件写入以兼容全新部署，不因为缺列让整条导入失败。
        # keep_reason 的标记串**唯一来源**是 core.decision_policy.USER_IMPORT_MARKER
        # ——判定链认下同一条声明（否则这批内容被打两遍，见 decision_policy 注释）。
        _item_cols = {r[1] for r in conn.execute("pragma table_info(items)")}
        if "keep_status" in _item_cols:
            conn.execute(
                "update items set keep_status='keep', keep_score=10, keep_reason=? where uid=?",
                (f"{USER_IMPORT_MARKER}，跳过抖音价值过滤", uid),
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
    if state_holder is not None:
        state_holder["action"] = "ingested"
    return 0


def ingest_doc(doc, args: argparse.Namespace, state_holder: dict | None = None) -> int:
    """落库一个已归一化的 SourceDoc（source_adapters.SourceDoc）。

    这是多平台适配器进入现有流水线的唯一入口：doc 已经带好
    platform/seed/text/ocr_text，本函数只做 uid 派生 + 调共用 _persist。
    """
    from source_adapters import MEDIA_KIND_GENERIC  # 值域单源在适配器模块

    text = doc.text
    if len(text) < args.min_chars:
        raise ValueError(f"正文只有 {len(text)} 字（低于 --min-chars {args.min_chars}），疑似抓取失败")
    title = derive(doc.title, text, args.title, "无标题")
    author = (args.author or doc.author).strip()
    media_kind = doc.media_kind or MEDIA_KIND_GENERIC
    if media_kind != MEDIA_KIND_GENERIC:
        # 显式拒绝新值：见 source_adapters 的 media_kind 约束与 Q188 守卫。
        raise ValueError(f"通用导入 media_kind 只允许 {MEDIA_KIND_GENERIC!r}，收到 {media_kind!r}")
    native_id = hashlib.sha256(doc.seed.encode("utf-8")).hexdigest()[:16]
    uid = f"{doc.platform}:{native_id}"
    return _persist(uid, doc.platform, native_id, title, author, doc.url, text,
                    args, state_holder, ctype="text/plain",
                    ocr_text=doc.ocr_text, media_kind=media_kind)


def ingest(args: argparse.Namespace, platform_override: str | None = None,
           state_holder: dict | None = None) -> int:
    """单条 url/file 入口。解析后交给共用 _persist，行为与原版完全一致。"""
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

    # 【P2 2026-12-14】批量导入可指定平台前缀（wechat/bookmark/xiaohongshu）。
    # 单条 url/file 不传此参数时行为完全不变；uid=platform:hash，平台不同天然隔离。
    if platform_override:
        platform = platform_override.strip() or platform

    if len(text) < args.min_chars:
        raise ValueError(f"正文只有 {len(text)} 字（低于 --min-chars {args.min_chars}），疑似抓取失败")

    title = derive(auto_title, text, args.title, "无标题")
    author = (args.author or author).strip()
    native_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    uid = f"{platform}:{native_id}"
    return _persist(uid, platform, native_id, title, author, source_url, text,
                    args, state_holder, ctype=ctype)


def ingest_batch(args: argparse.Namespace) -> int:
    """从 manifest.json 批量导入（P2 多平台归拢的批量入口）。

    manifest 是一个 JSON 数组，每条至少 kind + target，可选 platform/title/author/bucket：
      [
        {"kind":"file", "target":"导出/公众号/文章1.md", "platform":"wechat", "bucket":"AI与编程"},
        {"kind":"url",  "target":"https://...", "platform":"bookmark", "title":"..."}
      ]

    设计要点（沿用项目既有铁律）：
    - 逐条独立提交：一条坏（抓取失败/正文过短/重复）不影响其余，最后汇总成功/跳过/失败；
    - 复用单条 ingest()，不重写落库逻辑，避免两套口径；
    - --dry-run 全程只预览不写，出报告先给用户核对条数与标题。
    """
    manifest = Path(args.manifest).expanduser().resolve()
    if not manifest.is_file():
        raise ValueError(f"清单文件不存在：{manifest}")
    try:
        rows = json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"清单不是合法 JSON：{exc}") from exc
    if not isinstance(rows, list):
        raise ValueError("清单必须是 JSON 数组")

    ok = skipped = failed = 0
    failures: list[str] = []
    for idx, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            failed += 1
            failures.append(f"[{idx}] 不是对象：{row!r}")
            continue
        kind = str(row.get("kind", "")).strip()
        target = str(row.get("target", "")).strip()
        if kind not in ("url", "file") or not target:
            failed += 1
            failures.append(f"[{idx}] kind 必须是 url/file 且 target 非空：{row!r}")
            continue
        # 构造与单条子命令同形的 Namespace，复用 ingest()。
        item_args = argparse.Namespace(
            kind=kind, target=target,
            title=str(row.get("title", "") or ""),
            author=str(row.get("author", "") or ""),
            bucket=str(row.get("bucket", "") or ""),
            min_chars=args.min_chars, dry_run=args.dry_run,
            db=args.db, note_dir=args.note_dir,
        )
        platform = str(row.get("platform", "") or "").strip()
        print(f"\n=== [{idx}/{len(rows)}] {kind} {target}  platform={platform or '(按kind推导)'} ===")
        state: dict[str, str] = {}
        try:
            rc = ingest(item_args, platform_override=platform or None, state_holder=state)
            action = state.get("action", "ingested")
            if rc != 0:
                failed += 1
                failures.append(f"[{idx}] {target} 返回码 {rc}")
            elif action == "skipped":
                skipped += 1
            else:
                ok += 1  # dry-run 也是 action=ingested 的默认路径，计入预览成功数
        except (ValueError, urllib.error.URLError, OSError) as exc:
            failed += 1
            failures.append(f"[{idx}] {target}：{type(exc).__name__}: {exc}")
        except Exception as exc:  # 单条崩了不能拖垮整批
            failed += 1
            failures.append(f"[{idx}] {target}：未预期 {type(exc).__name__}: {exc}")

    print("\n=== 批量导入汇总 ===")
    print(f"总计 {len(rows)} 条｜成功 {ok}｜跳过 {skipped}｜失败 {failed}")
    if failures:
        print("失败明细：")
        for line in failures:
            print(f"  - {line}")
    if args.dry_run:
        print("（dry-run：以上均未真正写入）")
    return 0 if failed == 0 else 3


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

    pb = sub.add_parser("batch", help="从 manifest.json 批量导入（多平台归拢）")
    pb.add_argument("manifest", help="JSON 清单路径，数组，每条含 kind/target，可选 platform/title/author/bucket")
    pb.add_argument("--min-chars", type=int, default=120, help="正文最少字数，默认 120")
    pb.add_argument("--dry-run", action="store_true", help="只看不写，出报告先核对")
    pb.add_argument("--db", default=str(DB), help="数据库路径（调试用）")
    pb.add_argument("--note-dir", default=str(NOTE_DIR), help="笔记目录（调试用）")

    args = ap.parse_args()
    try:
        if args.kind == "batch":
            return ingest_batch(args)
        return ingest(args)
    except (ValueError, urllib.error.URLError, OSError) as exc:
        print(f"导入失败：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
