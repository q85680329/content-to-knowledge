#!/usr/bin/env python
"""弹奏类证据不足免检（2026-12-18 用户拍板）的回归测试。

锁三件事：
1. 弹奏词面 + 证据不足 → ok（不进复核队列），note 带免检标记；
2. 非弹奏词面 + 证据不足 → 仍是 suspect（原防编造守卫不削弱）；
3. 词面判定走 core.performance_demo 单源，标题与话题两处都认。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pytest

import faithfulness_check as fc  # noqa: E402
from core.evidence import EvidencePack  # noqa: E402
from core.performance_demo import is_performance_demo  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """整个文件都不得真调 LLM。

    R269 补：本文件三个用例走的都是**规则分支**（证据不足 / 弹奏免检），
    本来就不该走到 LLM。此前没打桩，于是测试结果取决于本机 ollama
    是否在跑 —— 单元测试依赖外部服务是设计缺陷（与
    tests/test_faith_insufficient.py 同族问题）。
    这里用「真调就报错」的桩把这条依赖钉死：哪天规则分支意外走到
    LLM，测试立刻红，而不是等到某台没有 ollama 的机器上才暴露。
    """
    def _boom(*a, **kw):
        raise AssertionError("测试不得真调 LLM")
    monkeypatch.setattr(fc.schema_llm, "chat_json", _boom)


def _pack(title: str, *, speech: str = "", ocr: str = "",
          hashtags: str = "") -> EvidencePack:
    return EvidencePack(uid="probe", title=title, hashtags=hashtags,
                        asr_polished=speech, ocr_text=ocr, media_kind="video")


def test_play_noevidence_is_exempt():
    """吉他教学短视频：口播 28 字、画面文字 11 字，三条阈值都不达标。"""
    # OCR 不能用「吉他 教学 两根弦」这种短词并列——会被 ocr_label_items
    # 认成 ≥3 个标签而算「有可核验正文」，根本走不到免检分支。
    pack = _pack("#至少还有你电吉他版 #电吉他教学 #吉他 #今天你练琴了吗",
                 speech="两根弦教会催泪独奏呀", ocr="画面上是一段独奏演示")
    status, note = fc.check_pack(pack, "视频演示了如何用两根弦弹奏简单的 E-mo 声序。")
    assert status == "ok"
    assert note.startswith(fc.PLAY_FAITH_EXEMPT_NOTE)
    assert "电吉他" in note


def test_non_play_noevidence_is_insufficient():
    """非弹奏类证据不足 → 'insufficient'（证据不足），防编造守卫不削弱。

    【R262，2026-12-18】口径从 'suspect' 改为 'insufficient'：
    「没有可核验正文」与「摘要可能有编造」性质不同，前者不该占人工队列
    （进卷的 6 条全是这一类＝纯假待办）。但**防编造守卫不能削弱**——
    证据够的情况下仍必须判 suspect，本测试锁的正是「不够证据 ≠ 放行」。
    """
    pack = _pack("今日穿搭分享 #好物推荐", speech="好看", ocr="穿搭")
    status, note = fc.check_pack(pack, "博主推荐了三套春季穿搭。")
    assert status == "insufficient"
    assert note.startswith("正文无可核验内容")
    assert fc.PLAY_FAITH_EXEMPT_NOTE not in note
    # 关键：证据不足**不是放行**——绝不能是 ok
    assert status != "ok"


def test_play_exempt_uses_single_word_source():
    """词表只有 core.performance_demo.PLAY_WORDS 一份，标题与话题都认。"""
    assert fc.play_exempt(_pack("344集：起床练琴《至少还有你》电吉他教学#电吉他solo"))
    assert fc.play_exempt(EvidencePack(uid="t", title="随手拍",
                                       hashtags="#吉他教学 #指弹"))
    assert not fc.play_exempt(_pack("歌单推荐 十首好听的伴奏 #音乐"))
    # 与归卷判定链同一个纯函数
    assert fc.play_exempt(_pack("#电吉他solo")) == is_performance_demo("#电吉他solo")
