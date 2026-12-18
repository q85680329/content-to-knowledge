# -*- coding: utf-8 -*-
"""卡带折叠（core/loop_fold）的行为约束。

用户 2026-12-07 连贴三段 ASR 卡带稿（「每天每夜」×几百、「啊啊啊」×几十），
要求「把问题解决了」而不是只折叠。治理分两层：源头加 no_repeat_ngram_size
（新条目不再卡带）、存量重转（scripts/repair_transcripts.py）。这组测试守
第三层——渲染/摘要兜底折叠：它只在真卡带时生效，正常文本必须一字不动。
"""
from __future__ import annotations

from core.hallucination import (
    CHAR_REPEAT_N,
    LOOP_SCAN_MAX_CHARS,
    PHRASE_REPEAT_N,
    _phrase_loops,
    _scan_phrase_loops,
    detect_text,
)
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


def _oversized_loop_text() -> str:
    """刚好超闸门的一条约口播文本（用于边界测试，不是生产数据）。"""
    return "开头。" + "每天每夜" * (LOOP_SCAN_MAX_CHARS // 4 + 1) + "结尾。"


def test_oversized_text_skipped_by_default():
    """#2 闸门：超长文本默认跳过，避免 WPS 巨型文档拖死 vault 重建。"""
    text = _oversized_loop_text()
    assert len(text) > LOOP_SCAN_MAX_CHARS
    assert list(_phrase_loops(text)) == []


def test_oversized_text_fold_untouched():
    """闸门对渲染路径的效果：超长文本原样返回，不折叠、不写占位。"""
    text = _oversized_loop_text()
    out, notes = fold_loops(text)
    assert out == text and notes == []


def test_oversized_text_explicit_rescan_still_works():
    """#1 兜底：确有必要时显式补扫，循环仍能检出（不是把能力删掉）。"""
    text = _oversized_loop_text()
    hits = list(_scan_phrase_loops(text))
    assert hits and hits[0][0] == "每天每夜"
    assert hits[0][1] >= PHRASE_REPEAT_N


def test_oversized_text_detect_text_no_phrase_flag():
    """检测路径同样受闸门保护：超长 WPS 文档不因卡带规则误报 suspect。"""
    result = detect_text(_oversized_loop_text())
    assert not any("短语" in flag for flag in result.flags)


def test_below_gate_still_detected():
    """闸门下方真实口播照常折叠——零影响的底线。"""
    text = "开头。" + "每天每夜" * 50 + "结尾。"
    assert len(text) < LOOP_SCAN_MAX_CHARS
    assert [hit[0] for hit in _phrase_loops(text)] == ["每天每夜"]


# --- #1 方案 A：platform 分流（文档不跑 ASR 卡带规则）---

def test_wps_document_not_folded():
    """WPS 文档的表格/填空重复是正文，不是卡带——折叠等于内容破坏。"""
    text = "订货表" + "——" * 40 + "合计" + "____" * 30 + "元"
    out, notes = fold_loops(text, "wps")
    assert out == text and notes == []
    # 同一个文本按口播处理仍会折叠（证明不是规则本身失效）
    folded, fnotes = fold_loops(text)
    assert folded != text and fnotes


def test_wps_carrier_flags_skipped_and_blacklist_tracked():
    """文档跳过卡带规则；黑名单平台无关，R249 起也只留痕不判疑点。"""
    carrier = detect_text("说明" + "——" * 40 + "结束", "wps")
    assert carrier.status == "clean"
    assert not any("重复" in f for f in carrier.flags)
    assert any("文档类型" in s for s in carrier.skipped)

    # 黑名单命中与平台无关，wps 同样只留痕不判疑点（R249 永久化）
    boiler = detect_text("请不吝点赞 订阅 转发 打赏支持明镜与点点栏目", "wps")
    assert boiler.status == "clean" and boiler.flags == []
    assert any("幻觉句" in s for s in boiler.skipped)


def test_platform_none_and_speech_are_backward_compatible():
    """默认 None 与口播平台保持旧行为——老调用点零回归的底线。"""
    text = "开头。" + "每天每夜" * 50 + "结尾。"
    assert detect_text(text).flags == detect_text(text, None).flags
    assert detect_text(text, "douyin").flags == detect_text(text).flags
    for plat in ("douyin", "bilibili", "wechatfav"):
        out, notes = fold_loops(text, plat)
        assert out != text and notes


def test_skipped_only_in_note_not_status():
    """可追溯走 note.skipped，status 仍是 clean（不新增第三态冲击下游）。"""
    import json

    res = detect_text("表格" + "——" * 40, "wps")
    assert res.status == "clean"
    note = json.loads(res.note)
    assert note["flags"] == []
    assert note["skipped"] and "文档类型" in note["skipped"][0]
