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

import faithfulness_check as fc  # noqa: E402
from core.evidence import EvidencePack  # noqa: E402
from core.performance_demo import is_performance_demo  # noqa: E402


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


def test_non_play_noevidence_still_suspect():
    """非弹奏类证据不足照旧判 suspect，防编造守卫不能被这次豁免削弱。"""
    pack = _pack("今日穿搭分享 #好物推荐", speech="好看", ocr="穿搭")
    status, note = fc.check_pack(pack, "博主推荐了三套春季穿搭。")
    assert status == "suspect"
    assert note.startswith("正文无可核验内容")
    assert fc.PLAY_FAITH_EXEMPT_NOTE not in note


def test_play_exempt_uses_single_word_source():
    """词表只有 core.performance_demo.PLAY_WORDS 一份，标题与话题都认。"""
    assert fc.play_exempt(_pack("344集：起床练琴《至少还有你》电吉他教学#电吉他solo"))
    assert fc.play_exempt(EvidencePack(uid="t", title="随手拍",
                                       hashtags="#吉他教学 #指弹"))
    assert not fc.play_exempt(_pack("歌单推荐 十首好听的伴奏 #音乐"))
    # 与归卷判定链同一个纯函数
    assert fc.play_exempt(_pack("#电吉他solo")) == is_performance_demo("#电吉他solo")
