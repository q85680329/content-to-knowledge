"""R37：Obsidian vault 生成器的回归护栏。

锁住本轮实际踩到的三个坑：
1. 文件名里的 # ^ [] 会让 Obsidian [[双链]] 断裂
2. points 的分隔符是 |（不是 ·），写错会把整段要点压成一个 bullet
3. 增量更新必须保留用户在 AUTO 区之外手写的内容
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402


def test_safe_name_strips_wikilink_separators():
    name = bo.safe_name("11-1594 AI股神它来了 #AI #Github [实测] ^abc")
    assert "#" not in name and "[" not in name and "]" not in name
    assert "^" not in name
    assert name.startswith("11-1594")


def test_points_delimiter_is_pipe():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "第一点|第二点|第三点", "summary": "摘要",
             "text": "", "ocr": "", "images": [], "concepts": [],
             "tools": [], "questions": [], "value": ""}
    _fname, full, _imgs = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "- 第一点" in full and "- 第二点" in full and "- 第三点" in full
    assert "第一点|第二点" not in full


def test_user_notes_survive_incremental_update(tmp_path):
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "甲|乙", "summary": "旧摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": ""}
    _fname, initial, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率", {}, "ok")
    path = tmp_path / "note.md"
    path.write_text(initial, encoding="utf-8")

    # 模拟用户在 Obsidian 里写的东西
    text = path.read_text(encoding="utf-8")
    text = text.replace(bo.USER_DEFAULT, "\n\n## 我的笔记\n\n我的私有结论：A 方案更好。\n")
    path.write_text(text, encoding="utf-8")

    extra["summary"] = "新摘要"
    _fname, updated, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert bo.write_user_preserved(path, updated)
    final = path.read_text(encoding="utf-8")
    assert "我的私有结论：A 方案更好。" in final
    assert "新摘要" in final
    assert "旧摘要" not in final


def test_concepts_are_term_def_dicts():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [{"term": "六步引导法", "def": "增加回顾与生成"}],
             "tools": [], "questions": [], "value": ""}
    _fname, full, _imgs = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "- 六步引导法：增加回顾与生成" in full


def test_related_uses_wikilink():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": "",
             "related": [{"no": "11-0002", "title": "另一条"}]}
    _fname, full, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率",
        {"11-0002": "11-0002 另一条"}, "ok")
    assert "[[11-0002 另一条|另一条]]" in full
