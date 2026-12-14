"""R193/R194/R195：Obsidian 收件箱 / 手机速记 / 数据报表 三种新输入的回归测试。

全部用内存临时目录 + 副本库，绝不碰生产库；不联网。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import source_adapters as sa  # noqa: E402


def test_parse_frontmatter_all_fields():
    text = (
        "---\nid: note-42\ntitle: 我的随手记\nauthor: 牛奶\nbucket: 办公与演示\n"
        "tags: PPT, 演示\nsource: https://example.com/a\ncreated: 2026-12-14\n---\n\n"
        "正文第一行\n正文第二行"
    )
    fields, body = sa.parse_frontmatter(text)
    assert fields["id"] == "note-42"
    assert fields["bucket"] == "办公与演示"
    assert fields["tags"] == "PPT, 演示"
    assert body == "正文第一行\n正文第二行"


def test_parse_frontmatter_no_header_passthrough():
    fields, body = sa.parse_frontmatter("普通文本，没有 frontmatter。")
    assert fields == {}
    assert body.startswith("普通文本")


def test_parse_frontmatter_quoted_values():
    fields, body = sa.parse_frontmatter('---\ntitle: "带引号的标题"\n---\n正文')
    assert fields["title"] == "带引号的标题"
    assert body == "正文"


def test_obsidian_doc_stable_seed_from_id(tmp_path):
    note = tmp_path / "some-file.md"
    note.write_text(
        "---\nid: stable-abc\nbucket: 随手记\ntags: a,b\n---\n Obsidian 里写的一段足够长的笔记正文，用来通过最短字数校验。",
        encoding="utf-8",
    )
    d = sa.doc_from_obsidian_file(note, root=tmp_path)
    assert d.platform == "obsidian"
    assert d.seed == "obsidian:stable-abc"
    assert d.title == "some-file"
    assert d.extra["bucket"] == "随手记"
    assert d.extra["tags"] == ["a", "b"]


def test_obsidian_doc_seed_falls_back_to_relative_path(tmp_path):
    note = tmp_path / "sub" / "hello.md"
    note.parent.mkdir()
    note.write_text("没有 frontmatter 的正文内容，足够长足够长足够长。", encoding="utf-8")
    d = sa.doc_from_obsidian_file(note, root=tmp_path)
    assert d.seed.startswith("obsidian:") and d.seed.endswith("hello.md")


def test_obsidian_doc_rejects_empty(tmp_path):
    note = tmp_path / "empty.md"
    note.write_text("---\ntitle: 空\n---\n", encoding="utf-8")
    with pytest.raises(ValueError, match="正文为空"):
        sa.doc_from_obsidian_file(note)


def test_report_doc_uses_report_namespace(tmp_path):
    report = tmp_path / "2026销售.xlsx"
    report.write_bytes(b"placeholder")  # 用假解析器，验证扩展名/路径分派与命名空间
    d = sa.doc_from_report_file(report, parsers={
        ".xlsx": lambda p: "| 月 | 额 |\n|---|---|\n| 1 | 100 |"
    })
    assert d.platform == "report"
    assert d.seed == f"report:{report.resolve()}"
    assert "| 月 | 额 |" in d.text


def test_report_doc_rejects_unsupported(tmp_path):
    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    with pytest.raises(ValueError, match="仅支持"):
        sa.doc_from_report_file(f)


def test_platform_namespaces_isolated():
    assert sa.PLATFORM_BY_KIND["obsidian"] != sa.PLATFORM_BY_KIND["note"]
    assert sa.PLATFORM_BY_KIND["report"] != sa.PLATFORM_BY_KIND["wps"]
    assert sa.MEDIA_KIND_GENERIC == "article"


def test_obsidian_and_report_do_not_touch_ima(tmp_path):
    """新输入只产出 SourceDoc，不写库、不碰 ima —— 落库统一走 ingest_doc。"""
    note = tmp_path / "n.md"
    note.write_text("一段足够长足够长的正文用于测试。", encoding="utf-8")
    d = sa.doc_from_obsidian_file(note, root=tmp_path)
    assert d.media_kind == "article"
    assert not hasattr(d, "ima")


def test_quick_note_writes_to_given_db_and_is_idempotent(tmp_path, monkeypatch):
    """R194：速记用 client_id 稳定幂等，写进指定副本库，绝不碰生产库。"""
    from core.store import connect as db_connect

    db = tmp_path / "cat.sqlite3"
    with db_connect(db):
        pass
    notes = tmp_path / "notes"

    # console_server 在生产环境是脚本直跑，这里用 importlib 从绝对路径加载。
    import importlib.util
    spec = importlib.util.spec_from_file_location("console_server_qn", ROOT / "scripts" / "console_server.py")
    cs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cs)

    r1 = cs.quick_note(
        "这是速记内容，足够长以便通过最短字数校验。",
        bucket="随手记", client_id="dev-e2e-1",
        db=str(db), note_dir=str(notes),
    )
    assert r1["ok"] is True
    r2 = cs.quick_note(
        "这是速记内容，足够长以便通过最短字数校验。",
        bucket="随手记", client_id="dev-e2e-1",
        db=str(db), note_dir=str(notes),
    )
    assert r2["action"] == "skipped"  # 同一 client_id 不建重复条目

    conn = sqlite3.connect(db)
    n = conn.execute("select count(*) from items where platform='note'").fetchone()[0]
    conn.close()
    assert n == 1


def test_quick_note_rejects_short_text(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("console_server_qn2", ROOT / "scripts" / "console_server.py")
    cs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cs)
    with pytest.raises(Exception, match="太短"):
        cs.quick_note("短", db=str(tmp_path / "x.sqlite3"), note_dir=str(tmp_path / "n"))
