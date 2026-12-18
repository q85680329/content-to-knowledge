"""P2：Excel 公式错误值过滤（core.concept_filter 单源）。

背景：WPS 报表的公式错误值被 LLM 当成概念词抽取，概念索引里出现
`[[#DIV/0!]]` 之类的死链。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import concept_filter as cf  # noqa: E402


def test_is_excel_error_detects_known_values():
    for t in ["#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#N/A", "#NUM!", "#NULL!"]:
        assert cf.is_excel_error(t), t


def test_is_excel_error_case_insensitive():
    assert cf.is_excel_error("#div/0!")
    assert cf.is_excel_error("#n/a")


def test_is_excel_error_detects_unknown_pattern():
    # 兜底正则：形如 #XXXX! 的新错误码
    assert cf.is_excel_error("#FOOBAR!")
    assert cf.is_excel_error("#NEWERR?")


def test_is_excel_error_rejects_normal_terms():
    for t in ["库存", "Agent", "MCP", "#hashtag", "#", "", "C#", "R#"]:
        assert not cf.is_excel_error(t), t


def test_filter_concepts_removes_error_dicts_keeps_rest():
    cs = [{"term": "#DIV/0!", "def": "x"},
          {"term": "库存", "def": "仓库里的货"},
          {"term": "#VALUE!", "def": "y"}]
    out = cf.filter_concepts(cs)
    assert [c["term"] for c in out] == ["库存"]


def test_filter_concepts_handles_strings_and_garbage():
    out = cf.filter_concepts(["#REF!", "Agent", 123, None])
    assert out == ["Agent", 123, None]


def test_filter_concepts_empty_input():
    assert cf.filter_concepts(None) == []
    assert cf.filter_concepts([]) == []


def test_filter_concept_terms():
    assert cf.filter_concept_terms(["#DIV/0!", "库存", "#VALUE!"]) == ["库存"]
