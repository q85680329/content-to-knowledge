# -*- coding: utf-8 -*-
"""卡带折叠（core/loop_fold）的行为约束。

用户 2026-12-07 连贴三段 ASR 卡带稿（「每天每夜」×几百、「啊啊啊」×几十），
要求「把问题解决了」而不是只折叠。治理分两层：源头加 no_repeat_ngram_size
（新条目不再卡带）、存量重转（scripts/repair_transcripts.py）。这组测试守
第三层——渲染/摘要兜底折叠：它只在真卡带时生效，正常文本必须一字不动。
"""
from __future__ import annotations

from core.hallucination import CHAR_REPEAT_N, PHRASE_REPEAT_N
from core.loop_fold import fold_loops


def test_normal_text_untouched():
    """正常说话不能被动：这是「零影响」承诺的底线。"""
    text = "今天讲三件事：先看数据结构，再做压力测试，最后复盘失败案例。"
    out, notes = fold_loops(text)
    assert out == text
    assert notes == []


def test_phrase_loop_folded():
    text = "开头。" + "每天每夜" * 50 + "结尾还有内容。"
    out, notes = fold_loops(text)
    assert "每天每夜每天每夜" not in out, "连续重复必须被折叠"
    assert "开头。" in out and "结尾还有内容。" in out, "前后正文要保留"
    assert "卡带" in out and "已省略" in out
    assert len(notes) == 1


def test_char_loop_folded():
    text = "唱到这里" + "啊" * 40 + "然后结束。"
    out, _ = fold_loops(text)
    assert "啊" * CHAR_REPEAT_N not in out
    assert "唱到这里" in out and "然后结束。" in out


def test_below_threshold_kept():
    """5 次重复是正常强调（副歌、口吃），不该被折叠。"""
    text = "他说" + "真的" * (PHRASE_REPEAT_N - 1) + "很好。"
    out, notes = fold_loops(text)
    assert out == text
    assert notes == []


def test_adjacent_loops_each_once():
    """两处相邻卡带各标一次，不重复堆叠、不丢失位置顺序。"""
    text = "甲" + "我记得。" * 30 + "中间。" + "Five O'clock" * 20 + "乙"
    out, notes = fold_loops(text)
    assert len(notes) == 2
    assert out.index("甲") < out.index("中间。") < out.index("乙")
    assert out.count("卡带") == 2


def test_empty_and_none_safe():
    assert fold_loops("") == ("", [])
