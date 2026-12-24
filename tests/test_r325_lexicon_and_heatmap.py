#!/usr/bin/env python3
"""R325 随笔词典扩充 + 26 周活跃热力图只读回归测试。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_fleeting_keyword_index as bfki  # noqa: E402
import console_server as cs  # noqa: E402


NEW_TERMS = ("露露", "饮料", "痛点", "工作总结", "市场下滑", "话语权", "业务代表", "大连市场")


def test_lexicon_expanded_and_every_new_term_grounded():
    """新增词条必须来自随笔原文，且每个都有关联收藏或工作资料，不造空壳。"""
    lex = json.loads(bfki.LEXICON.read_text(encoding="utf-8"))
    journal = bfki.VAULT / "01-随笔" / "2026-12-23 - 在失败中找出问题.md"
    body = bfki.body_of(journal.read_text(encoding="utf-8"))
    hits = bfki.hit_keywords(body, lex)
    for kw in NEW_TERMS:
        assert kw in lex and kw in hits, kw
        cfg = lex[kw]
        assert cfg.get("domain") == "商业与职场", kw
        notes = bfki.related_notes(kw, cfg)
        docs = [bfki.VAULT / rel for rel in (cfg.get("workdocs") or [])
                if (bfki.VAULT / rel).is_file()]
        assert notes or docs, f"{kw} 无任何真实关联目标"
    assert len([k for k in lex if not k.startswith("_")]) == 15


def test_generated_index_lists_all_terms():
    text = bfki.build(json.loads(bfki.LEXICON.read_text(encoding="utf-8")))
    for kw in NEW_TERMS:
        assert f"| {kw} | 1 | 商业与职场 |" in text, kw
    assert "<!-- AUTO: END -->" in text


def test_trend_page_supports_26_weeks():
    """后端只读接口放宽到 182 天；182 天 new_items 合计与 items 总数同源。"""
    import sqlite3
    r = cs.trend_page(days=182)
    assert r["days"] == 182 and len(r["rows"]) == 182
    with sqlite3.connect(f"file:{cs.DB}?mode=ro", uri=True) as conn:
        total = conn.execute("select count(*) from items").fetchone()[0]
    assert sum(x["new_items"] for x in r["rows"]) == total
    assert cs.trend_page(days=999)["days"] == 182


def test_console_heatmap_wired_without_touching_home_focus():
    html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert 'id="heatmapBox"' in html
    assert "function heatmapSVG(rows)" in html
    assert "'/api/trend?days=182'" in html
    # R312 主页焦点构图不动：热力图位于体检页，不抢主页单一焦点
    assert "#view-today .home-hero .focus-trend" in html
    assert 'id="view-health"' in html
