"""R306：表格结构单一口径 + 输出层技术片段保护（2026-12-23）"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def test_check_text_valid_table_and_wikilink_pipe():
    import check_vault_tables as cvt
    md = (
        "| 工具 | 提及条数 | 代表条目 |\n"
        "|---|---:|---|\n"
        "| Obsidian | 8 | [[11-3184|Obsidian个人知识库]]、[[11-4172|另一篇]] |\n"
    )
    n, errs = cvt.check_text(md, "demo.md")
    assert n == 1 and errs == []


def test_check_text_detects_col_mismatch_and_bad_separator():
    import check_vault_tables as cvt
    bad_cols = "| A | B |\n|---|---|\n| 1 | 2 | 3 |\n"
    n, errs = cvt.check_text(bad_cols, "bad.md")
    assert n == 1 and any(x["kind"] == "md_col_mismatch" for x in errs)

    bad_sep = "| A | B |\n| -- | 不是分隔 |\n| 1 | 2 |\n"
    _, errs2 = cvt.check_text(bad_sep, "bad2.md")
    assert any(x["kind"] == "md_bad_separator" for x in errs2)


def test_check_text_ignores_fences_and_ocr_noise():
    import check_vault_tables as cvt
    md = "```text\n||\n| a | b |\n```\n\n||\n> <\n"
    n, errs = cvt.check_text(md, "ocr.md")
    assert n == 0 and errs == []


def test_check_text_html_table_rules():
    import check_vault_tables as cvt
    ok = "<table>\n<tr><td>1</td></tr>\n</table>\n"
    assert cvt.check_text(ok, "ok.md")[1] == []
    bad = "<table>\n<tr><td>1</td>\n</table>\n"
    assert any(x["kind"] == "html_unclosed" for x in cvt.check_text(bad, "bad.md")[1])
    blank = "<table>\n<tr><td>1</td></tr>\n\n</table>\n"
    assert any(x["kind"] == "html_blank_inside" for x in cvt.check_text(blank, "blank.md")[1])


def test_protect_technical_spans_roundtrip():
    from core.vault_links import protect_technical_spans, restore_technical_spans
    s = "见 `a|b` 与 https://a.cn/x?a=1,2 及 foo(3.14, 2.71)，还有 $x=1,2$ 与 3.14；"
    masked, spans = protect_technical_spans(s)
    assert len(spans) == 5
    assert restore_technical_spans(masked, spans) == s
    assert ";" not in masked and "。" not in masked


def test_tidy_use_text_protects_span_while_cleaning_punctuation():
    import build_obsidian as bo
    out = bo._tidy_use_text("用 foo(3.14, 2.71) 处理；；见 https://a.cn；。；", 68)
    assert "foo(3.14, 2.71)" in out
    assert "https://a.cn" in out
    assert "；；" not in out


def test_vault_health_render_has_five_metrics():
    import vault_health_report as vhr
    scan = {"isolated": 30, "dangling": 0, "cdn_images": 12, "raw": ""}
    concepts = {"total": 78, "dup_count": 0, "dup": {},
                "missing_def_count": 0, "missing_def": []}
    sources = {"total": 4001, "bad_source": []}
    tables = {"files": 4194, "tables": 1006, "issues": []}
    md = vhr.render("2026-12-23 21:09", scan, concepts, sources, tables)
    assert "五项核心指标" in md
    assert "| 表格结构 | 0 |" in md
    assert "4194 篇 md / 1006 张表格结构合法" in md
