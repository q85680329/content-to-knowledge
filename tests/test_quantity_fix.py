"""G9 数量词邻近字抖动纠回（core/quantity_fix.py）回归测试。

全部用例来自 2026-12-07 的真实数据：
  标题「GitHub 狂揽 16 万星」→ ASR「16 万新」→ LLM 纠错稿「16 万个新」。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.quantity_fix import (  # noqa: E402
    fix_quantity_near_homophone,
    near_homophone,
    title_quantity_anchors,
)


def test_nasal_homophone_only():
    assert near_homophone("星", "新")     # xing / xin
    assert near_homophone("粉", "份")     # fen / fen（同音异调）
    assert not near_homophone("星", "人")


def test_fix_bare_wrong_char():
    body = "吉他正狂揽 16 万新的开源项目"
    fixed, fixes = fix_quantity_near_homophone("GitHub 狂揽 16 万星的开源项目", body)
    assert fixed == "吉他正狂揽 16 万星的开源项目"
    assert fixes == ["16万新→16万星"]


def test_fix_with_extra_ge():
    """LLM 纠错时会自己补「个」把句子改通顺：16 万新 → 16 万个新。"""
    body = "吉他正狂揽 16 万个新的开源项目"
    fixed, fixes = fix_quantity_near_homophone("GitHub 狂揽 16 万星的开源项目", body)
    assert fixed == "吉他正狂揽 16 万星的开源项目"
    assert fixes and fixes[0].startswith("16万")


def test_keep_measure_word():
    """「10 万份」本来就是正确量词，不能纠成「10 万粉」。"""
    body = "这个 10 万份的资料"
    fixed, fixes = fix_quantity_near_homophone("10 万粉的博主", body)
    assert fixed == body
    assert fixes == []


def test_keep_correct_text():
    body = "狂揽 16 万颗星的开源项目"
    fixed, fixes = fix_quantity_near_homophone("GitHub 狂揽 16 万星的开源项目", body)
    assert fixed == body
    assert fixes == []


def test_no_quantity_in_title():
    fixed, fixes = fix_quantity_near_homophone("没有数量词的标题", "16 万新")
    assert fixed == "16 万新"
    assert fixes == []


def test_anchors_only_measure_words():
    assert title_quantity_anchors("GitHub 狂揽 16 万星") == {"16": "星"}
    # 「16 万个新的」在标题里不会被当成量词锚（个 是通用量词但非单位字）
    assert title_quantity_anchors("九三大阅兵") == {}


def test_empty_inputs():
    assert fix_quantity_near_homophone("", "16 万新") == ("16 万新", [])
    assert fix_quantity_near_homophone("16 万星", "") == ("", [])
