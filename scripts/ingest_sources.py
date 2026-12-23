#!/usr/bin/env python
"""多平台来源统一入库 CLI（P2 归拢）。

把书签 / 公众号 / 小红书 / WPS / 网页 / 文字 / 图片各自解析成 SourceDoc，
再统一交给 ingest_generic.ingest_doc 落库——共用那一条写库链（Q184/Q188），
不给任何平台开第二套 INSERT。

**输入**：manifest.json（UTF-8 数组），每条至少有 kind + target：
  [
    {"kind":"bookmark", "target":"导出/书签.html"},          # 整份书签拆成多条
    {"kind":"wechat",   "target":"导出/文章.html"},          # 公众号「另存为」HTML
    {"kind":"xhs",      "target":"导出/笔记.md"},            # 小红书导出 md
    {"kind":"wps",      "target":"D:/WPS云盘/资料/手册.pdf"},# 单个办公文件
    {"kind":"wechat_fav","target":"文档/Moect/exports/收藏导出"},  # Moect 收藏导出目录
    {"kind":"web",      "target":"https://example.com/a"},
    {"kind":"note",     "text":"随手记的一小段知识"},        # 直接给文字
    {"kind":"image",    "target":"截图/图1.png"}             # OCR 提字（目录也支持）
  ]

  可选字段：title / author / bucket / url（覆盖）、fetch_bookmarks（书签逐条抓正文，
  默认 false，只存标题+URL）。

  也支持"目录展开"：kind=wps / image 且 target 是目录时，递归解析目录里所有支持格式
  （wps 复用 ingest_wps 的 PARSERS，image 逐张 RapidOCR 提字）。占位文件自动跳过。

**铁律**：--dry-run 全程只预览不写、不联网；逐条错误隔离；同一来源重复导入幂等跳过；
不碰 ima（投递仍为 0）；media_kind 统一 article。
微信收藏里 Moect 未抓到正文的公众号文章，导入时默认只请求公开文章页补抓正文
（无 Cookie/不碰微信库，--no-enrich 可关）；抓不到则保留原正文。

用法：
  python scripts/ingest_sources.py manifest.json --dry-run
  python scripts/ingest_sources.py manifest.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import enrich_wechat as ew  # noqa: E402
import ingest_generic as ig  # noqa: E402
import source_adapters as sa  # noqa: E402
import tag_topics  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
NOTE_DIR = ROOT / "generic-kb"

KINDS = ("bookmark", "wechat", "wechat_fav", "xhs", "wps", "web", "note", "image",
         "obsidian", "report")

# Obsidian 收件箱：扫描目录里的 .md/.txt，按 frontmatter 生成清单条目。
OBSIDIAN_MD_EXTS = {".md", ".markdown", ".txt"}
# wps 目录展开时复用 ingest_wps 解析器，按扩展名白名单过滤。
WPS_DIR_EXTS = {".docx", ".xlsx", ".xls", ".pptx", ".pdf", ".html", ".htm",
                ".ofd", ".doc", ".png", ".jpg", ".jpeg", ".zip", ".csv", ".rtf"}
# image 目录展开的扩展名白名单（与 collect_inputs.IMAGE_EXTS 同集合）。
IMAGE_DIR_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def _args_for(args: argparse.Namespace, row: dict) -> argparse.Namespace:
    """构造与 ingest_generic 子命令同形的 Namespace（逐条可覆盖标题/作者/分类）。"""
    return argparse.Namespace(
        kind="generic",  # ingest_doc 不看 kind，仅为兼容旧签名
        title=str(row.get("title", "") or ""),
        author=str(row.get("author", "") or ""),
        bucket=str(row.get("bucket", "") or ""),
        min_chars=args.min_chars, dry_run=args.dry_run,
        db=args.db, note_dir=args.note_dir,
    )


def _docs_for_row(row: dict, parsers: dict | None) -> list[sa.SourceDoc]:
    """一条 manifest 记录 → 一个或多个待入库文档。"""
    kind = row["kind"]
    target = str(row.get("target", "") or "").strip()
    title_override = str(row.get("title", "") or "").strip()
    url_override = str(row.get("url", "") or "").strip()

    if kind == "note":
        text = str(row.get("text", "") or "")
        return [sa.doc_from_note(text, title_override)]

    if kind == "web":
        if not url_override and not target:
            raise ValueError("web 需要 target 或 url")
        doc = sa.doc_from_url(url_override or target)
        if title_override:
            doc.title = title_override
        return [doc]

    if not target:
        raise ValueError(f"{kind} 需要 target")
    path = Path(target).expanduser().resolve()

    if kind == "bookmark":
        items = sa.bookmark_items(path)
        if not items:
            raise ValueError(f"书签里没有可用的 http(s) 链接：{path}")
        fetch = sa.doc_from_url if row.get("fetch_bookmarks") else None
        docs = [sa.doc_from_bookmark(it, fetch=fetch) for it in items]
        for d in docs:
            d.extra["folder"] = d.extra.get("folder", "")
        return docs

    if kind == "wechat":
        if path.suffix.lower() in {".html", ".htm"}:
            return [sa.wechat_from_html_file(path)]
        return [sa.doc_from_text_file(path, "wechat", url=url_override)]

    if kind == "wechat_fav":
        # Moect 收藏导出目录：data.json + Markdown/*.md，整目录拆成多条。
        # 只读导出文件，不碰微信数据库/登录态；逐条 id 稳定 → 幂等。
        items = sa.wechat_fav_items(path)
        if not items:
            raise ValueError(f"收藏导出里没有条目：{path}")
        docs = []
        for it in items:
            try:
                docs.append(sa.doc_from_wechat_favorite(it, path))
            except ValueError as exc:
                print(f"  [跳过收藏条目] {it.get('title','?')}：{exc}")
        if not docs:
            raise ValueError(f"收藏导出里没有可入库正文的条目：{path}")
        return docs

    if kind == "xhs":
        return [sa.doc_from_text_file(path, "xhs", url=url_override)]

    if kind == "image":
        # 手机百度网盘同步空间的「图片」目录直接作为 target 传入（collect_inputs 口径），
        # 必须逐张展开，不能把目录当单图传给 doc_from_image。
        if path.is_dir():
            files = sorted(p for p in path.rglob("*")
                           if p.is_file() and p.suffix.lower() in IMAGE_DIR_EXTS
                           and not p.name.startswith("."))
            if not files:
                raise ValueError(f"目录里没有可解析的图片：{path}")
            docs = []
            for f in files:
                try:
                    docs.append(sa.doc_from_image(f))
                except (ValueError, OSError) as exc:
                    print(f"  [跳过图片] {f.name}：{exc}")
            return docs
        return [sa.doc_from_image(path)]

    if kind == "wps":
        if path.is_dir():
            files = sorted(p for p in path.rglob("*")
                           if p.is_file() and p.suffix.lower() in WPS_DIR_EXTS)
            if not files:
                raise ValueError(f"目录里没有可解析的办公文件：{path}")
            docs = []
            for f in files:
                try:
                    docs.append(sa.doc_from_office_file(f, parsers=parsers))
                except (ValueError, OSError) as exc:
                    print(f"  [跳过办公文件] {f.name}：{exc}")
            return docs
        return [sa.doc_from_office_file(path, parsers=parsers)]

    if kind == "obsidian":
        # 收件箱目录：递归 .md/.txt；单文件也支持。root 用相对路径做稳定 seed。
        files = ([path] if path.is_file() else sorted(
            p for p in path.rglob("*")
            if p.is_file() and p.suffix.lower() in sa.MD_EXTS and not p.name.startswith(".")))
        if not files:
            raise ValueError(f"Obsidian 收件箱没有 .md/.txt 笔记：{path}")
        root = path if path.is_dir() else path.parent
        docs = []
        for f in files:
            try:
                docs.append(sa.doc_from_obsidian_file(f, root=root))
            except (ValueError, OSError) as exc:
                print(f"  [跳过 Obsidian 笔记] {f.name}：{exc}")
        if not docs:
            raise ValueError(f"Obsidian 收件箱无可入库笔记：{path}")
        return docs

    if kind == "report":
        # 报表目录：递归 xlsx/xls/csv；单文件也支持。
        files = ([path] if path.is_file() else sorted(
            p for p in path.rglob("*")
            if p.is_file() and p.suffix.lower() in {".xlsx", ".xls", ".csv"}
            and not p.name.startswith("~$")))
        if not files:
            raise ValueError(f"没有可解析的报表（xlsx/xls/csv）：{path}")
        rp = sa._load_wps_parsers()
        docs = []
        for f in files:
            try:
                docs.append(sa.doc_from_report_file(f, parsers=rp))
            except (ValueError, OSError) as exc:
                print(f"  [跳过报表] {f.name}：{exc}")
        if not docs:
            raise ValueError(f"没有可入库的报表：{path}")
        return docs

    raise ValueError(f"未知 kind：{kind}")


def ingest_sources(manifest_path: Path, args: argparse.Namespace) -> int:
    manifest = manifest_path.expanduser().resolve()
    if not manifest.is_file():
        raise ValueError(f"清单文件不存在：{manifest}")
    try:
        rows = json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"清单不是合法 JSON：{exc}") from exc
    if not isinstance(rows, list):
        raise ValueError("清单必须是 JSON 数组")

    parsers: dict[str, Callable] | None = None
    if any(str(r.get("kind", "")) == "wps" for r in rows if isinstance(r, dict)):
        parsers = sa._load_wps_parsers()

    # 分类标注连接：dry_run 用内存库（tag_one 在 dry_run 下只算不写，仍给个合法连接）。
    import sqlite3
    tag_conn = sqlite3.connect(":memory:" if args.dry_run else args.db, timeout=30)
    tag_conn.row_factory = sqlite3.Row

    ok = skipped = failed = 0
    failures: list[str] = []
    for idx, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            failed += 1
            failures.append(f"[{idx}] 不是对象：{row!r}")
            continue
        kind = str(row.get("kind", "")).strip()
        if kind not in KINDS:
            failed += 1
            failures.append(f"[{idx}] kind 必须是 {'/'.join(KINDS)}，收到 {kind!r}")
            continue
        label = row.get("target") or row.get("text", "")[:30] or "(空)"
        print(f"\n=== [{idx}/{len(rows)}] {kind} {label} ===")
        item_args = _args_for(args, row)
        try:
            docs = _docs_for_row(row, parsers)
        except Exception as exc:  # 解析失败：单条隔离
            failed += 1
            failures.append(f"[{idx}] 解析 {label}：{type(exc).__name__}: {exc}")
            continue
        for j, doc in enumerate(docs):
            state: dict[str, str] = {}
            try:
                # Obsidian 笔记 frontmatter 的 bucket/tags 是逐条的，覆盖行级默认。
                fm_bucket = str((doc.extra.get("bucket") or "").strip())
                if fm_bucket and not str(row.get("bucket", "") or "").strip():
                    item_args.bucket = fm_bucket
                # 正文自动补抓：只对「微信收藏 + 公众号链接 + 正文疑似不足」联网，
                # dry-run 绝不联网；失败保留原正文，不影响入库（Q191）。
                enrich_on = (not args.dry_run) and (not getattr(args, "no_enrich", False)) \
                    and bool(row.get("enrich_body", True))
                doc, enr = ew.enrich_doc(
                    doc, enabled=enrich_on,
                    pause=getattr(args, "enrich_pause", 0.35),
                    timeout=getattr(args, "enrich_timeout", ew.DEFAULT_TIMEOUT),
                )
                if enr.get("ok"):
                    print(f"    正文补抓：{enr['before']}→{enr['after']} 字")
                elif enr.get("attempted"):
                    print(f"    正文补抓失败（保留原正文）：{enr['reason']}")
                rc = ig.ingest_doc(doc, item_args, state_holder=state)
                action = state.get("action", "ingested")
                if rc != 0:
                    failed += 1
                    failures.append(f"[{idx}.{j+1}] {doc.title} 返回码 {rc}")
                    continue
                # 分类标注（R32）：落库成功后按规则写 topic_entries + intent_source。
                # uid 与 ingest_doc 同源：platform:sha256(seed)[:16]；不碰四态/ima。
                # dry_run 只预览不写；skipped 条目也补标（幂等覆盖，修历史无分类）。
                # 标注是附加能力：失败只警告，绝不让一条导入判失败。
                uid = f"{doc.platform}:{hashlib.sha256(doc.seed.encode('utf-8')).hexdigest()[:16]}"
                try:
                    tag_res = tag_topics.tag_one(
                        tag_conn, uid, doc.title, doc.text,
                        dry_run=bool(args.dry_run),
                    )
                    if tag_res.get("topic"):
                        print(f"    分类：{tag_res['topic']}")
                except Exception as tag_exc:  # noqa: BLE001
                    print(f"    [分类跳过] {type(tag_exc).__name__}: {tag_exc}")
                if action == "skipped":
                    skipped += 1
                else:
                    ok += 1
            except Exception as exc:  # 单条崩溃不拖垮整批
                failed += 1
                failures.append(f"[{idx}.{j+1}] {doc.title}：{type(exc).__name__}: {exc}")

    tag_conn.close()

    # A17 增量打标：新入库条目默认 decision_status 为空，会落进 Q19「未分流」黑洞。
    # 守护本会自动跑这一步，但手动/脚本导入不该依赖守护——导入成功后立即补打，
    # 用同一个 --db 避免串库；只处理未打标条目，不覆盖存量判定。
    if ok > 0 and not args.dry_run:
        try:
            import subprocess
            rc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "shadow_decision.py"),
                 "--apply", "--only-unmarked", "--db", args.db],
                capture_output=True, text=True, timeout=900,
            )
            tail = (rc.stdout or "").strip().split("\n")[-1] if rc.stdout else ""
            print(f"\nA17 增量打标：{'OK' if rc.returncode == 0 else '失败'} {tail}")
            if rc.returncode != 0:
                print(f"  （打标失败不影响导入；守护会补跑。stderr: {(rc.stderr or '')[:120]}）")
        except Exception as exc:  # noqa: BLE001 打标是附加步骤
            print(f"\nA17 增量打标跳过（守护会补跑）：{type(exc).__name__}: {exc}")

    print("\n=== 多平台导入汇总 ===")
    if args.dry_run:
        # R199：dry-run 汇总改三段式口径——「将新增」才对应实跑的成功数。
        print(f"总计 {len(rows)} 条记录｜**将新增 {ok}**｜已存在跳过 {skipped}｜"
              f"失败 {failed}（dry-run 已连库查重，口径与实跑一致）")
    else:
        print(f"总计 {len(rows)} 条记录｜成功 {ok}｜跳过 {skipped}｜失败 {failed}")
    if failures:
        print("失败明细：")
        for line in failures:
            print(f"  - {line}")
    if args.dry_run:
        print("（dry-run：以上均未真正写入）")
    return 0 if failed == 0 else 3


def main() -> int:
    ap = argparse.ArgumentParser(description="多平台来源统一入库（书签/公众号/小红书/WPS/网页/文字/图片）")
    ap.add_argument("manifest", help="JSON 清单路径（UTF-8 数组）")
    ap.add_argument("--min-chars", type=int, default=30,
                    help="正文最少字数，默认 30（比抖音低：导出材料常较短）")
    ap.add_argument("--dry-run", action="store_true", help="只看不写，先核对条数与标题（也不联网补抓）")
    ap.add_argument("--no-enrich", action="store_true",
                    help="关闭公众号正文自动补抓（只对微信收藏的短正文/失败正文联网）")
    ap.add_argument("--enrich-pause", type=float, default=0.35,
                    help="连续补抓的间隔秒数，默认 0.35（限速）")
    ap.add_argument("--enrich-timeout", type=int, default=ew.DEFAULT_TIMEOUT,
                    help="单篇补抓超时秒数，默认 12")
    ap.add_argument("--db", default=str(DB), help="数据库路径（调试用）")
    ap.add_argument("--note-dir", default=str(NOTE_DIR), help="笔记目录（调试用）")
    args = ap.parse_args()
    try:
        return ingest_sources(Path(args.manifest), args)
    except (ValueError, urllib.error.URLError, OSError) as exc:
        print(f"导入失败：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
