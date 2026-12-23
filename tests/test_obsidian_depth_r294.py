"""R294（A1~A5 / K1~K4）：vault 布局与内容深度增强回归测试。

覆盖：
- A1 简报/工具清单双链（含 ima 投递前剥离、概念页不存在不链接的负向）
- A2 条目正文概念/工具正链（防悬空）
- A4/K2 概念页一句话共识与双向相邻概念
- K1 领域 MOC ≤30 条双链、type: moc
- K4 来源范围锚点（不编造逐条对应）
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_briefing as bb  # noqa: E402
import build_obsidian as bo  # noqa: E402
from core.vault_links import (  # noqa: E402
    concept_key, concept_names, strip_wikilinks, uid_to_no,
)


def _row():
    return {"uid": "bilibili:BV1", "title": "测试标题", "seq": 1,
            "source_url": "https://www.bilibili.com/video/BV1",
            "author": "作者", "decision_layer": "core",
            "decision_status": "keep", "media_kind": "video"}


def _extra():
    return {"summary": "一句话概括", "points": "要点甲|要点乙",
            "questions": ["问题甲"], "value": "适合谁", "chars": 120,
            "text": "这是口播原文的内容。", "evidence": "口播转录（已纠错）",
            "concepts": [{"term": "Agent", "def": "能自主调用工具的智能体"}],
            "tools": [{"name": "豆包", "use": "生成图片"}]}


# ── A1 ──────────────────────────────────────────────────────────────

def test_brief_item_line_links_by_uid_and_degrades():
    r = {"uid": "bilibili:BV1", "title": "测试标题", "author": "作者"}
    assert bb._brief_item_line(r, {"bilibili:BV1": "17-0001"}) == \
        "· [[17-0001|测试标题]]　—— 作者"
    assert bb._brief_item_line(r, {}) == "· 测试标题　—— 作者"


def test_brief_tool_link_only_existing_concept():
    cmap = {"agent": "Agent"}
    assert bb._brief_tool_link("agent", cmap) == "[[Agent]]"
    assert bb._brief_tool_link("不存在的工具", cmap) == "不存在的工具"


def test_enhance_tool_index_vault_and_clean_empty_bucket():
    cmap = {"豆包": "豆包"}
    src = "| 工具 | 提及条数 | 主要出现在 | 视频里用来做什么 |\n" \
          "|---|---|---|---|\n" \
          "| 豆包 | 65 | AI与编程（52）、（4） | 生成背景图 |\n"
    out = bo._enhance_tool_index_vault(src, cmap)
    assert "| [[豆包]] |" in out
    assert "（4）" not in out
    assert "AI与编程 |" in out


def test_strip_wikilinks_for_ima():
    assert strip_wikilinks("· [[17-0001|测试标题]]　[[Agent]]") == \
        "· 测试标题　Agent"


# ── A2 / K4 ─────────────────────────────────────────────────────────

def test_build_note_positive_links_and_no_dangling():
    cmap = {"agent": "Agent", "豆包": "豆包"}
    _f, full, _i = bo.build_note(
        _row(), _extra(), "11-0001", "AI与效率", {}, "ok", cmap)
    assert "- [[Agent]]：能自主调用工具的智能体" in full
    assert "| [[豆包]] | 生成图片 |" in full
    assert "> 依据：口播转录（已纠错） · 口播原文 120 字 · 画面文字" not in full
    assert "> 依据：口播转录（已纠错） · 口播原文 120 字（原文折叠于下文）" in full
    # 负向：cmap 为空时不产生悬空双链
    _f2, full2, _i2 = bo.build_note(
        _row(), _extra(), "11-0001", "AI与效率", {}, "ok", {})
    assert "[[Agent]]" not in full2
    assert "[[豆包]]" not in full2


# ── A4 / K2 ─────────────────────────────────────────────────────────

def test_consensus_definition_and_disagreement():
    best, sim = bo.consensus_definition(
        ["智能体可自主规划任务并调用工具", "智能体可自主规划任务并调用工具",
         "智能体可自主规划任务并调用很多工具", "一种聊天机器人"])
    assert "自主规划任务" in best and sim > 0.2

    agg = bo.aggregate_concepts([
        {"term": "MCP", "def": "模型上下文协议", "uid": "u1", "no": "11-0001",
         "domain": "AI与效率", "title": "标题甲"},
        {"term": "MCP", "def": "一种咖啡机品牌", "uid": "u2", "no": "11-0002",
         "domain": "AI与效率", "title": "标题乙"},
        {"term": "MCP", "def": "三维建模插件", "uid": "u3", "no": "11-0003",
         "domain": "AI与效率", "title": "标题丙"},
    ])
    _f, full = bo.render_concept_page("MCP", agg[concept_key("MCP")], {"MCP"})
    assert "## 一句话共识" in full
    assert "> [!warning] 定义存在分歧" in full


# ── K1 ──────────────────────────────────────────────────────────────

def test_write_domain_mocs_under_30_links(tmp_path, monkeypatch):
    monkeypatch.setattr(bo, "NAV", tmp_path)
    notes = [
        {"no": f"11-{i:04d}", "uid": f"u{i}", "title": f"标题{i}",
         "domain": "AI与效率", "platform": "douyin", "seq": i,
         "concepts": ["Agent"], "tools": [("豆包", "画图")]}
        for i in range(1, 41)
    ]
    doms = bo.write_domain_mocs(notes, {"agent": "Agent", "豆包": "豆包"})
    assert doms == ["AI与效率"]
    text = (tmp_path / "MOC" / "AI与效率·领域地图.md").read_text(encoding="utf-8")
    assert "type: moc" in text
    assert text.count("[[") <= 30
    assert "[[Agent]]" in text and "[[豆包]]" in text


# ── K5 / K6 / K7 ────────────────────────────────────────────────────

def test_k7_scene_of_conservative():
    # R296 按快消销售校准：销售相关性优先，保守取前 2；泛词不触发
    assert bo.scene_of("用WPS做销售报表和PPT汇报") == ["客户沟通", "报表提效"]
    assert bo.scene_of("快消门店陈列与铺货动销") == ["渠道动销"]
    assert bo.scene_of("今天天气不错") == []
    assert bo.scene_of("AI 提效工具合集") == []


def test_k5_card_renders_and_num_guard():
    from build_depth_cards import validate_card
    src = "用 Codex 分析视频，3 步搭好工作台"
    ok = validate_card(
        {"view": "用 Codex 3 步搭好工作台",
         "steps": ["发送视频链接给 Codex"], "boundary": "需授权电脑操作"}, src)
    assert ok and ok["view"]
    # 负向：原文没有的数字 999 → 整条拒收
    assert validate_card(
        {"view": "999 元搞定", "steps": [], "boundary": ""}, src) is None

    cards = {"bilibili:BV1": ok}
    _f, full, _i = bo.build_note(
        _row(), _extra(), "11-0001", "AI与效率", {}, "ok", {}, cards)
    assert "## 深度卡片" in full
    assert "**一句话观点**" in full


def test_k6_synthesis_num_guard():
    from build_synthesis import validate
    src = "豆包可以生成背景图，Codex 可以写代码"
    good = {"conclusion": "豆包适合生图，Codex 适合写代码",
            "compare": [{"option": "豆包", "fit": "生图", "avoid": "写代码"}],
            "steps": ["先用豆包生成背景图"]}
    assert validate(good, src) is not None
    bad = dict(good, conclusion="豆包 999 元")
    assert validate(bad, src) is None
