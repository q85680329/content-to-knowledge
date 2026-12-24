#!/usr/bin/env python3
"""R309 随笔关键词关联索引与分类合并/排序单测（只读，不写 vault）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_fleeting_keyword_index as bfki  # noqa: E402


def test_lexicon_hits_aliases_and_skips_code():
    lex = json.loads(bfki.LEXICON.read_text(encoding="utf-8"))
    body = "经销商的痛点是什么？为什么不打款？\n`经销商` 与 https://a.cn/经销商"
    hits = bfki.hit_keywords(body, lex)
    assert "经销商" in hits
    # 保护技术片段：代码块与 URL 中的词不产生额外命中
    assert bfki.hit_keywords(bfki.body_of("`经销商` https://a.cn/经销商"), lex) == []


def test_dealer_index_links_sales_report():
    lex = json.loads(bfki.LEXICON.read_text(encoding="utf-8"))
    text = bfki.build(lex)
    assert "### 经销商" in text
    assert "经销商五大痛点③：渠道不稳定" in text
    assert "销售进度表" in text
    assert "10-知识库/00-导航/销售进度表-说明" in text
    assert "不自动改写随笔" in text
    assert "<!-- AUTO: END -->" in text


def test_bases_all_primary_orders_desc():
    nav = bfki.VAULT / "10-知识库" / "00-导航"
    for p in sorted(nav.glob("*.base")):
        src = p.read_text(encoding="utf-8")
        assert "direction: DESC" in src, f"{p.name} 缺少 DESC 主排序"
        assert "order: [" not in src, f"{p.name} 仍有无方向简写 order"


def test_sales_workbook_relocated_with_index():
    d = bfki.VAULT / "10-知识库" / "04-工作资料" / "01-报表台账"
    assert (d / "销售进度表.xlsx").is_file()
    assert not (d / "销售进度表.md").exists()
    idx = (bfki.VAULT / "10-知识库" / "00-导航" / "销售进度表-说明.md").read_text(
        encoding="utf-8")
    assert "platform: wps" in idx and "档案类别: 报表台账" in idx
    assert "[[10-知识库/04-工作资料/01-报表台账/销售进度表.xlsx]]" in idx
    assert not (bfki.VAULT / "00-收件箱" / "销售进度表.xlsx").exists()


def test_material_gallery_merged_into_life():
    collect = bfki.VAULT / "10-知识库" / "01-收藏"
    assert not (collect / "素材与图集").exists()
    merged = [p for p in (collect / "生活与形象").glob("*.md")
              if "细分/素材与图集" in p.read_text(encoding="utf-8")]
    assert len(merged) == 4
    assert all('domain: "生活与形象"' in p.read_text(encoding="utf-8") for p in merged)


def test_plugin_manifests_fully_chinese():
    sys.path.insert(0, str(ROOT / "scripts" / "data"))
    from plugin_manifest_zh import PLUGIN_MANIFEST_ZH
    for pid, mapping in PLUGIN_MANIFEST_ZH.items():
        m = json.loads((bfki.VAULT / ".obsidian" / "plugins" / pid / "manifest.json").read_text(
            encoding="utf-8"))
        assert m["description"] == mapping["description"], pid
        assert "name" not in mapping or m["name"] == mapping["name"], pid
