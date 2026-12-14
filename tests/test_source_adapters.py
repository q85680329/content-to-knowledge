# -*- coding: utf-8 -*-
"""多平台来源适配器 + 统一入库链（P2 归拢）回归测试。

验收点（2026-12-14）：
- 8 类来源都能归一成 SourceDoc，platform 前缀隔离、seed 决定幂等 uid；
- 书签 HTML 按 URL 去重、folder 作分类；公众号 HTML 只取 js_content；
- WPS 目录展开跳过占位文件、复用既有解析器；图片 OCR 提字进 ocr_text；
- 所有来源经 ingest_generic.ingest_doc 落库，走 store.upsert_item 单源；
- media_kind 统一 article（Q188），重复导入幂等跳过，dry-run 全不写。
"""
import argparse
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclass 需要模块在 sys.modules 里解析前向引用
    spec.loader.exec_module(mod)
    return mod


sa = _load("source_adapters")
ig = _load("ingest_generic")
isrc = _load("ingest_sources")
from core.store import connect as db_connect  # noqa: E402

LONG = "这是一段用于测试的正文内容，足够长以通过最短字数门槛。" * 4


def _args(tmp_path: Path, db: Path, *, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        kind="generic", title="", author="", bucket="", min_chars=10,
        dry_run=dry_run, db=str(db), note_dir=str(tmp_path / "notes"),
    )


# ---------------- 适配器单测 ----------------

def test_bookmark_html_dedup_and_folder(tmp_path: Path):
    html = """<!DOCTYPE html><DL><p>
    <DT><H3>编程</H3><DL><p>
    <DT><A HREF="https://a.example/1">文章一</A>
    <DT><A HREF="https://a.example/1">重复的文章一</A>
    </DL><p><DT><H3>生活</H3><DL><p>
    <DT><A HREF="https://b.example/2">文章二</A>
    </DL><p></DL>"""
    p = tmp_path / "bookmarks.html"
    p.write_text(html, encoding="utf-8")
    items = sa.bookmark_items(p)
    assert len(items) == 2  # 重复 URL 去掉
    assert items[0]["folder"] == "编程"
    assert items[1]["folder"] == "生活"
    doc = sa.doc_from_bookmark(items[0])
    assert doc.platform == "bookmark" and doc.url == "https://a.example/1"
    assert doc.seed == "https://a.example/1"


def test_wechat_html_only_js_content(tmp_path: Path):
    html = """<html><head><title>公众号文章</title></head><body>
    <h1 id="activity-name">真正的标题</h1>
    <span id="js_author_name">作者甲</span>
    <div id="js_content"><p>这是正文第一段，包含足够多的字以便通过测试。</p><p>这是正文第二段。</p></div>
    <div class="recommend">推荐阅读：这些不该进来</div></body></html>"""
    p = tmp_path / "article.html"
    p.write_text(html, encoding="utf-8")
    doc = sa.wechat_from_html_file(p)
    assert doc.title == "真正的标题"
    assert doc.author == "作者甲"
    assert "正文第一段" in doc.text and "正文第二段" in doc.text
    assert "推荐阅读" not in doc.text
    assert doc.platform == "wechat"


def test_wechat_export_md_frontmatter(tmp_path: Path):
    p = tmp_path / "wechat.md"
    p.write_text("---\ntitle: 导出标题\nauthor: 导出作者\n---\n\n" + LONG, encoding="utf-8")
    doc = sa.doc_from_text_file(p, "wechat")
    assert doc.title == "导出标题" and doc.author == "导出作者"
    assert "导出标题" not in doc.text  # frontmatter 不混进正文
    assert doc.platform == "wechat"


def test_xhs_export_md(tmp_path: Path):
    p = tmp_path / "note.md"
    p.write_text("---\ntitle: 小红书笔记\n---\n\n" + LONG, encoding="utf-8")
    doc = sa.doc_from_text_file(p, "xhs")
    assert doc.title == "小红书笔记" and doc.platform == "xiaohongshu"


def test_wps_dir_expands_and_skips_placeholder(tmp_path: Path):
    (tmp_path / "手册.md").write_text(LONG, encoding="utf-8")  # 目录里只放 md 模拟可解析
    (tmp_path / "占位.wpsonline").write_text("placeholder", encoding="utf-8")
    # 用假 parsers，把 .md 当文本，验证目录展开与占位跳过机制
    parsers = {".md": lambda p: p.read_text(encoding="utf-8")}
    docs = []
    for f in sorted(tmp_path.rglob("*")):
        if f.is_file() and f.suffix.lower() in parsers:
            docs.append(sa.doc_from_office_file(f, parsers=parsers))
    assert len(docs) == 1 and docs[0].platform == "wps"
    with pytest.raises(ValueError):
        sa.doc_from_office_file(tmp_path / "占位.wpsonline", parsers=parsers)


def test_note_and_platform_isolation():
    a = sa.doc_from_note(LONG, "笔记甲")
    b = sa.doc_from_note("另一段不同的随手记内容" * 4, "笔记乙")
    assert a.platform == b.platform == "note"
    assert a.seed != b.seed  # 不同文字 → 不同 uid


def test_image_ocr_uses_rapidocr(tmp_path: Path, monkeypatch):
    # 不真跑模型：monkeypatch RapidOCR 与 PIL.Image.open
    class FakeImg:
        def thumbnail(self, size): pass
    monkeypatch.setattr("PIL.Image.open", lambda p: FakeImg())
    class FakeOCR:
        def __call__(self, img):
            return [([0, 0, 1, 1], "识别出来的文字" * 6, 0.9)], None
    monkeypatch.setattr("rapidocr_onnxruntime.RapidOCR", FakeOCR)
    p = tmp_path / "shot.png"
    p.write_bytes(b"fake")
    doc = sa.doc_from_image(p)
    assert doc.platform == "image" and doc.ocr_text == doc.text
    assert "识别出来的文字" in doc.text


def test_media_kind_generic_constant():
    assert sa.MEDIA_KIND_GENERIC == "article"
    d = sa.doc_from_note(LONG)
    assert d.media_kind == "article"


# ---------------- 落库链集成 ----------------

def test_ingest_doc_persists_and_idempotent(tmp_path: Path):
    db = tmp_path / "catalog.sqlite3"
    with db_connect(db):
        pass
    doc = sa.doc_from_note(LONG, "测试笔记")
    doc.extra = {}
    args = _args(tmp_path, db)
    assert ig.ingest_doc(doc, args) == 0
    conn = sqlite3.connect(db)
    row = conn.execute("select uid, platform, media_kind, transcript_status from items").fetchone()
    assert row[1] == "note" and row[2] == "article" and row[3] == "ok"
    assert conn.execute("select count(*) from transcripts where uid=?", (row[0],)).fetchone()[0] == 1
    conn.close()
    state: dict = {}
    ig.ingest_doc(doc, args, state_holder=state)
    assert state["action"] == "skipped"


def test_ingest_doc_rejects_non_article_media_kind(tmp_path: Path):
    db = tmp_path / "catalog.sqlite3"
    with db_connect(db):
        pass
    doc = sa.doc_from_note(LONG)
    doc.media_kind = "image"
    with pytest.raises(ValueError, match="media_kind"):
        ig.ingest_doc(doc, _args(tmp_path, db))


def test_ingest_sources_manifest_dry_run(tmp_path: Path):
    (tmp_path / "note.txt").write_text(LONG, encoding="utf-8")
    (tmp_path / "bm.html").write_text(
        '<DL><p><DT><A HREF="https://x.example/1">书签甲</A></DL>', encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps([
        {"kind": "note", "text": LONG, "bucket": "随手记"},
        {"kind": "bookmark", "target": str(tmp_path / "bm.html")},
    ], ensure_ascii=False), encoding="utf-8")
    args = _args(tmp_path, tmp_path / "should_not_exist.sqlite3", dry_run=True)
    rc = isrc.ingest_sources(manifest, args)
    assert rc == 0
    assert not (tmp_path / "should_not_exist.sqlite3").exists()  # dry-run 不建库


def test_ingest_sources_batch_writes_all_platforms(tmp_path: Path):
    db = tmp_path / "catalog.sqlite3"
    with db_connect(db):
        pass
    (tmp_path / "wx.md").write_text("---\ntitle: 公众号\n---\n\n" + LONG, encoding="utf-8")
    (tmp_path / "xhs.md").write_text("---\ntitle: 小红书\n---\n\n" + LONG + "补", encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps([
        {"kind": "wechat", "target": str(tmp_path / "wx.md")},
        {"kind": "xhs", "target": str(tmp_path / "xhs.md")},
        {"kind": "note", "text": LONG + "另外一个"},
    ], ensure_ascii=False), encoding="utf-8")
    args = _args(tmp_path, db)
    assert isrc.ingest_sources(manifest, args) == 0
    conn = sqlite3.connect(db)
    platforms = {r[0] for r in conn.execute("select distinct platform from items")}
    conn.close()
    assert platforms == {"wechat", "xiaohongshu", "note"}


# ---------------- 微信收藏（Moect 导出）----------------

def _make_wxfav_export(tmp_path: Path) -> Path:
    """造一个 Moect 收藏导出的最小目录（对齐真实 data.json / md 结构）。"""
    ex = tmp_path / "收藏导出"
    md_dir = ex / "Markdown"
    md_dir.mkdir(parents=True)
    # 逐条 md：Moect 自造的元数据行 + 正文
    (md_dir / "100_如何本地提纯知识.md").write_text(
        "# 如何本地提纯知识\n\n"
        "收藏类型：链接 / 文章\n来源：科技号\n\n"
        "原链接：<https://mp.weixin.qq.com/s/abc>\n\n"
        + LONG + "\n",
        encoding="utf-8",
    )
    (md_dir / "101_一段随手记.md").write_text(
        "# 一段随手记\n\n收藏类型：文本\n来源：文件传输助手\n\n" + LONG + "补充内容\n",
        encoding="utf-8",
    )
    data = {"name": "测试 · 收藏", "items": [
        {"id": "100", "title": "如何本地提纯知识", "type": 5,
         "type_name": "链接 / 文章", "source": "科技号",
         "link": "https://mp.weixin.qq.com/s/abc",
         "markdown": "Markdown/100_如何本地提纯知识.md", "text": LONG},
        {"id": "101", "title": "一段随手记", "type": 1,
         "type_name": "文本", "source": "文件传输助手",
         "link": "", "markdown": "Markdown/101_一段随手记.md", "text": LONG},
    ]}
    (ex / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return ex


def test_wxfav_items_and_doc_strips_metadata(tmp_path: Path):
    ex = _make_wxfav_export(tmp_path)
    items = sa.wechat_fav_items(ex)
    assert len(items) == 2
    doc = sa.doc_from_wechat_favorite(items[0], ex)
    assert doc.platform == "wechatfav"
    assert doc.title == "如何本地提纯知识"
    assert doc.author == "科技号"
    assert doc.url == "https://mp.weixin.qq.com/s/abc"
    assert doc.seed == "wxfav:100"  # 稳定幂等
    assert "收藏类型" not in doc.text and "原链接" not in doc.text  # 元数据行被剥掉
    assert LONG.strip() in doc.text
    assert doc.media_kind == "article"


def test_wxfav_stable_seed_across_reexport(tmp_path: Path):
    ex = _make_wxfav_export(tmp_path)
    a = sa.doc_from_wechat_favorite(sa.wechat_fav_items(ex)[0], ex)
    b = sa.doc_from_wechat_favorite(sa.wechat_fav_items(ex)[0], ex)
    assert a.seed == b.seed  # 同 id 重复导出 → 同一 uid → 幂等


def test_wxfav_rejects_bad_export_and_path_traversal(tmp_path: Path):
    bad = tmp_path / "空导出"
    bad.mkdir()
    with pytest.raises(ValueError, match="data.json"):
        sa.wechat_fav_items(bad)
    ex = _make_wxfav_export(tmp_path)
    evil = {"id": "999", "title": "越界", "markdown": "../outside.md", "text": LONG}
    with pytest.raises(ValueError, match="越出导出目录"):
        sa.doc_from_wechat_favorite(evil, ex)


def test_wxfav_falls_back_to_text_field(tmp_path: Path):
    ex = _make_wxfav_export(tmp_path)
    # markdown 指向不存在的文件 → 回退 item['text']
    item = {"id": "200", "title": "无md", "text": LONG,
            "markdown": "Markdown/不存在.md", "link": ""}
    doc = sa.doc_from_wechat_favorite(item, ex)
    assert LONG.strip() in doc.text and doc.title == "无md"


def test_wxfav_public_article_body_from_blocks(tmp_path: Path):
    """公众号文章（type=5）正文挂在 blocks：md/text 皆空时也要取到正文。

    对齐 Moect core/favorites.py::export_favorites —— 勾选联网保存后
    ``item['blocks'].extend(article)``。只导出了 data.json 或 md 仅标题时，
    blocks 是公众号正文的唯一来源；notice 提示不应当成正文。
    """
    ex = _make_wxfav_export(tmp_path)
    item = {
        "id": "300", "title": "一篇公众号文章", "type": 5,
        "type_name": "链接 / 文章", "source": "某公众号",
        "link": "https://mp.weixin.qq.com/s/abc300", "markdown": "",
        "text": "",
        "blocks": [
            {"kind": "text", "text": LONG},
            {"kind": "text", "text": "第一段小标题", "children": [
                {"kind": "text", "text": "嵌套的正文段落"},
            ]},
            {"kind": "notice", "notice": "未勾选联网保存正文"},
        ],
    }
    doc = sa.doc_from_wechat_favorite(item, ex)
    assert doc.title == "一篇公众号文章"
    assert doc.seed == "wxfav:300"
    assert doc.url == "https://mp.weixin.qq.com/s/abc300"
    assert LONG.strip() in doc.text
    assert "嵌套的正文段落" in doc.text
    assert "未勾选联网保存正文" not in doc.text  # notice 不是正文
    assert doc.media_kind == "article"


def test_wxfav_md_wins_over_blocks(tmp_path: Path):
    """md 有正文时优先用 md，不被 blocks 覆盖（保持既有行为）。"""
    ex = _make_wxfav_export(tmp_path)
    item = {
        "id": "301", "title": "how-to", "markdown": "Markdown/100_如何本地提纯知识.md",
        "text": "", "blocks": [{"kind": "text", "text": "blocks里的另一段"}],
    }
    doc = sa.doc_from_wechat_favorite(item, ex)
    assert LONG.strip() in doc.text
    assert "blocks里的另一段" not in doc.text


def test_ingest_sources_wxfav_end_to_end(tmp_path: Path):
    ex = _make_wxfav_export(tmp_path)
    db = tmp_path / "catalog.sqlite3"
    with db_connect(db):
        pass
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps([
        {"kind": "wechat_fav", "target": str(ex)},
    ], ensure_ascii=False), encoding="utf-8")
    args = _args(tmp_path, db)
    assert isrc.ingest_sources(manifest, args) == 0
    conn = sqlite3.connect(db)
    rows = conn.execute("select uid, platform, media_kind from items").fetchall()
    assert len(rows) == 2
    assert all(r[1] == "wechatfav" and r[2] == "article" for r in rows)
    conn.close()
    # 二次导入幂等：全部跳过
    state_args = _args(tmp_path, db)
    assert isrc.ingest_sources(manifest, state_args) == 0
    conn = sqlite3.connect(db)
    assert conn.execute("select count(*) from items").fetchone()[0] == 2  # 没新增
    conn.close()
