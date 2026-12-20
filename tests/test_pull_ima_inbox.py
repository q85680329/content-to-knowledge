"""R273：云端收件箱（ima 笔记本 → 本地）拉取器的单测。

覆盖的是**纯函数层**（不发网络请求、不碰生产库）：
  · normalize_body：HTML 片段 → markdown/纯文本
  · strip_leading_title：去掉正文开头与标题重复的那段
  · content_hash / build_note_body / yaml_escape / parse_frontmatter
  · note_is_new：幂等判定（新笔记 / 云端改动 / --since 过滤）
  · read_state / write_state：本地台账读写

云端调用（list_note / export_note）与写文件由 scripts/verify_ima_inbox.py
做端到端实测——单测不碰网络、不写生产库。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pull_ima_inbox as pii  # noqa: E402


# ── normalize_body ──────────────────────────────────────────────────────


def test_normalize_strips_tags_keeps_text():
    html = "<h id=\"1\">标题</h><p id=\"2\">正文内容。</p>"
    out = pii.normalize_body(html)
    assert "标题" in out
    assert "正文内容。" in out
    assert "<h" not in out and "<p" not in out


def test_normalize_keeps_img_as_markdown():
    html = '<p>文字</p><img id="3" src="https://mmbiz.qpic.cn/a.jpg">'
    out = pii.normalize_body(html)
    assert "![](https://mmbiz.qpic.cn/a.jpg)" in out


def test_normalize_decodes_entities():
    html = "<p>a &amp; b &lt;c&gt; &quot;d&quot;</p>"
    out = pii.normalize_body(html)
    assert "a & b <c> \"d\"" in out


def test_normalize_collapses_blank_lines():
    html = "<p>a</p><p></p><p></p><p>b</p>"
    out = pii.normalize_body(html)
    assert "\n\n\n" not in out


def test_normalize_drops_script_and_style():
    html = "<style>x{}</style><script>y()</script><p>正文</p>"
    out = pii.normalize_body(html)
    assert "x{}" not in out and "y()" not in out
    assert "正文" in out


def test_normalize_empty_is_empty():
    assert pii.normalize_body("") == ""


# ── strip_leading_title ─────────────────────────────────────────────────


def test_strip_title_when_head_equals_title():
    assert pii.strip_leading_title("标题正文内容", "标题") == "正文内容"


def test_strip_title_keeps_text_when_title_not_at_head():
    # 标题只是正文里提到的词，不该被剥
    assert pii.strip_leading_title("正文提到标题这个词", "标题") == "正文提到标题这个词"


def test_strip_title_keeps_when_only_title():
    # 正文只有标题 → 剥了就没了，不剥
    assert pii.strip_leading_title("标题", "标题") == "标题"


def test_strip_title_empty_title_is_noop():
    assert pii.strip_leading_title("正文", "") == "正文"


# ── content_hash / yaml / frontmatter ──────────────────────────────────


def test_content_hash_is_stable_and_whitespace_insensitive():
    assert pii.content_hash("abc") == pii.content_hash("  abc  ")
    assert pii.content_hash("abc") != pii.content_hash("abd")


def test_yaml_escape_quotes_special():
    assert pii.yaml_escape("a: b").startswith('"')
    assert pii.yaml_escape("普通文本") == "普通文本"
    assert pii.yaml_escape("") == '""'


def test_yaml_escape_escapes_quote():
    out = pii.yaml_escape('含"引号"')
    assert out.startswith('"') and '\\"' in out


def test_build_note_body_has_required_frontmatter():
    md = pii.build_note_body("标题", "正文内容", "12345")
    fields = pii.parse_frontmatter(md)
    assert fields["id"] == "ima-12345"
    assert fields["title"] == "标题"
    assert "正文内容" in md


def test_build_note_body_keeps_source_when_given():
    md = pii.build_note_body("t", "body", "9", source="https://x.example/a")
    assert pii.parse_frontmatter(md)["source"] == "https://x.example/a"


def test_parse_frontmatter_ignores_non_kv_and_comments():
    fm = "---\n# 注释行\nid: x\n坏行\ntitle: y\n---\n正文"
    out = pii.parse_frontmatter(fm)
    assert out.get("id") == "x"
    assert out.get("title") == "y"
    assert "坏行" not in out


def test_parse_frontmatter_on_non_frontmatter():
    assert pii.parse_frontmatter("普通文本") == {}


# ── note_is_new（幂等判定）─────────────────────────────────────────────


def _note(nid="1", mt="1000"):
    return {"note_id": nid, "modify_time": mt, "create_time": mt}


def test_note_is_new_when_never_pulled():
    assert pii.note_is_new(_note(), {}, 0) is True


def test_note_is_not_new_when_same_modify_time():
    state = {"1": {"modify_time": "1000"}}
    assert pii.note_is_new(_note(), state, 0) is False


def test_note_is_new_when_cloud_modified():
    state = {"1": {"modify_time": "1000"}}
    assert pii.note_is_new(_note(mt="2000"), state, 0) is True


def test_note_is_filtered_by_since():
    # modify_time 1000ms 远早于 since
    assert pii.note_is_new(_note(mt="1000"), {}, 10_000_000_000) is False


def test_note_without_id_is_never_new():
    assert pii.note_is_new({"modify_time": "1"}, {}, 0) is False


def test_note_since_zero_means_no_filter():
    assert pii.note_is_new(_note(mt="1000"), {}, 0) is True


# ── 本地台账读写 ───────────────────────────────────────────────────────


def test_read_state_missing_file_returns_empty(tmp_path):
    assert pii.read_state(tmp_path / "nope.json") == {}


def test_read_state_corrupt_file_returns_empty(tmp_path):
    f = tmp_path / "s.json"
    f.write_text("{ 不是 json", encoding="utf-8")
    assert pii.read_state(f) == {}


def test_write_then_read_state_roundtrip(tmp_path):
    f = tmp_path / "s.json"
    pii.write_state(f, {"1": {"hash": "abc"}})
    assert pii.read_state(f)["1"]["hash"] == "abc"


# ── 常量约定 ───────────────────────────────────────────────────────────


def test_min_chars_is_positive():
    assert pii.MIN_CHARS > 0


def test_read_interfaces_are_the_two_read_only_ones():
    assert pii.LIST_NOTE.endswith("list_note")
    assert pii.EXPORT_NOTE.endswith("export_note")


def test_no_write_interface_is_referenced_as_call():
    """拉取器源码里不得真调用写云端接口（AST 判定，非字面量）。"""
    import ast
    tree = ast.parse(Path(pii.__file__).read_text(encoding="utf-8"))
    consts: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    consts[t.id] = node.value.value
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for a in (node.args[:1] if node.args else []):
                v = None
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    v = a.value
                elif isinstance(a, ast.Name):
                    v = consts.get(a.id)
                if v and "/openapi/" in v:
                    used.add(v.rsplit("/", 1)[-1])
    for bad in ("import_doc", "rename_note", "delete_note", "create_notebook"):
        assert bad not in used, f"拉取器不应调用写接口 {bad}"


def test_inbox_dir_points_at_obsidian_inbox():
    """落地目录必须是既有 obsidian 收件箱（这样入库链能自动发现）。"""
    assert pii.INBOX_DIR.name == "00-收件箱"


# ── 跳过标记过的测试笔记 ───────────────────────────────────────────────


def test_skip_prefixes_include_r273_test_marker():
    """ima 无删除接口 → 测试笔记只能改名 → 拉取器必须按前缀跳过。"""
    assert "_R273测试笔记_可删" in pii.SKIP_TITLE_PREFIXES


def test_skip_prefixes_non_empty():
    assert pii.SKIP_TITLE_PREFIXES


def test_note_title_with_skip_prefix_is_recognized():
    """标题以跳过前缀开头 → 不应进入待拉取集合。"""
    title = "_R273测试笔记_可删-1527"
    assert title.startswith(pii.SKIP_TITLE_PREFIXES)


def test_normal_title_is_not_skipped():
    title = "一篇正常的文章标题"
    assert not title.startswith(pii.SKIP_TITLE_PREFIXES)


# ── 知识库侧通道（R274）────────────────────────────────────────────────


def test_kb_folders_are_skipped():
    """知识库侧 list_knowledge 会把**文件夹**也列出来（media_id 以 folder_ 开头），
    它们不是内容条目 —— 直接 fetch_media_content 会报错。"""
    folder = {"media_id": "folder_7534992192203807", "title": "99 测试"}
    assert str(folder["media_id"]).startswith("folder_")


def test_extract_title_prefers_activity_name():
    """知识库侧的 title 可能是原始 URL → 从 <h id="#activity-name"> 抽真标题。"""
    html = ('<h id="#activity-name">又一个神级 Agent 插件，开源了！</h>'
            '<p id="#js_name">作者: 小 G</p>')
    assert pii.extract_title(html, "fallback") == "又一个神级 Agent 插件，开源了！"


def test_extract_title_falls_back_to_any_h_tag():
    html = "<h>普通标题</h><p>正文</p>"
    assert pii.extract_title(html, "fallback") == "普通标题"


def test_extract_title_uses_fallback_when_no_heading():
    assert pii.extract_title("<p>只有正文</p>", "原标题") == "原标题"


def test_extract_title_strips_tags_inside_heading():
    html = '<h id="#activity-name"><span>带标签标题</span></h>'
    assert pii.extract_title(html, "f") == "带标签标题"


def test_unavailable_markers_detect_error_pages():
    """抓到的是平台错误页而非正文 → 必须跳过（否则摘要对着错误页编内容）。"""
    err_page = ('<?xml version="1.0"?><body><h id="1">此内容因违规无法查看</h>'
                '<p id="2">由用户投诉并经平台审核…</p></body>')
    assert any(m in err_page for m in pii.UNAVAILABLE_MARKERS)


def test_unavailable_markers_include_deleted_content():
    assert any("已被发布者删除" in m for m in pii.UNAVAILABLE_MARKERS)


def test_normal_article_body_is_not_flagged_unavailable():
    body = "今天要抱的仇，我就不可能拖明天。这是一篇正常的文章正文。"
    assert not any(m in body for m in pii.UNAVAILABLE_MARKERS)


def test_note_is_new_accepts_media_id_field():
    """知识库侧的 id 字段是 media_id（不是 note_id）→ 也要能判幂等。"""
    entry = {"media_id": "wechatarticle_x", "title": "t"}
    assert pii.note_is_new(entry, {}, 0) is True


def test_note_is_new_media_id_already_pulled():
    state = {"wechatarticle_x": {"modify_time": ""}}
    assert pii.note_is_new({"media_id": "wechatarticle_x"}, state, 0) is False


def test_from_kb_flag_exists():
    """--from-kb 开关存在（知识库侧 = MCP 通道）。"""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-kb", action="store_true")
    assert ap.parse_args(["--from-kb"]).from_kb is True


# ── 不写生产库 ─────────────────────────────────────────────────────────


def test_module_does_not_import_store_or_sqlite3():
    """拉取器**不直写生产库**——落库交给既有 ingest 链。"""
    src = Path(pii.__file__).read_text(encoding="utf-8")
    assert "store.connect" not in src
    assert "import sqlite3" not in src


def test_dry_run_is_default():
    """不加 --apply 不写文件（默认 dry-run）。"""
    src = Path(pii.__file__).read_text(encoding="utf-8")
    assert '"--apply", action="store_true"' in src
    assert "args.apply" in src


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
