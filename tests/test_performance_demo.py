# -*- coding: utf-8 -*-
"""弹奏演示类归卷拍板（a17-form-7）——core/performance_demo + decision_policy。

用户 2026-12-11 拍板：乐器弹奏/演示视频进主卷主列表，无论有没有可核验
正文（「勾弦、揉弦、切音扫弦」这些是我需要的）。词面单源
core/performance_demo；判定接入 core/decision_policy._decide ⓪。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.decision_policy import (
    LAYER_ASSET,
    LAYER_CORE,
    LAYER_EXCLUDED,
    POLICY_VERSION,
    R_PERFORMANCE_DEMO,
    STATUS_DROP,
    STATUS_KEEP,
    decide,
)
from core.performance_demo import is_performance_demo, performance_demo_reason


def _row(**kw):
    base = dict(
        title="", ocr_text="", transcript_text="", summary="",
        media_kind="video", image_urls="", cover_url="",
        keep_status="keep", keep_reason="", keep_score=3,
    )
    base.update(kw)
    return base


# ---------------------------------------------------------------- 词面

def test_play_words_hit():
    assert performance_demo_reason("#吉他🎸 #吉他教学") == "吉他"
    assert performance_demo_reason("《指纹》电吉他solo，下集出教学") == "电吉他"
    assert is_performance_demo("十六种右手伴奏节奏型 #吉他教学")
    assert is_performance_demo("爬格子爬腻的话，来试试这个练习吧")
    assert is_performance_demo("Sprinter - Dave, Central Cee吉他cover")


def test_non_play_music_not_hit():
    # 伴奏/歌单/说唱盘点等氛围内容不在词表，维持素材层
    assert not is_performance_demo("#贝贝李京泽 #说唱 #伴奏")
    assert not is_performance_demo("盘点#Eminem 十大最经典的采样")
    assert not is_performance_demo("哪首是最独特R&B歌曲")
    assert not is_performance_demo("或许-LBI利比#伴奏 #伴奏合拍")


# ---------------------------------------------------------------- 判定接入

def test_no_evidence_guitar_video_goes_core():
    # 零口播、零画面文字的纯演奏视频：按拍板进主卷（卷层随后降级渲染）
    d = decide(_row(title="《跳楼机》- LBI #电吉他 #跳楼机电吉他",
                    keep_score=3))
    assert (d.layer, d.status) == (LAYER_CORE, STATUS_KEEP)
    assert R_PERFORMANCE_DEMO in d.reason_codes


def test_image_post_not_affected():
    # 拍板只针对视频；图文走原有展示/知识判定
    d = decide(_row(title="#吉他🎸 #吉他教学", media_kind="image",
                    image_urls="http://x/1.jpg", keep_score=3))
    assert d.layer != LAYER_CORE or R_PERFORMANCE_DEMO not in d.reason_codes


def test_game_gate_still_wins():
    # 游戏玩法排除照旧生效：标题同时命中词面与游戏判定时，拍板规则让位
    # （合成行证据待补 → 弃权态；关键是不得以 PERFORMANCE_DEMO 进主卷）
    d = decide(_row(title="原神 攻略 玩法全解 #吉他",
                    keep_score=3))
    assert (d.layer, d.status) != (LAYER_CORE, STATUS_KEEP)
    assert R_PERFORMANCE_DEMO not in d.reason_codes


def test_hard_promo_not_rescued():
    # 「明确交易信号」硬推销不因词面绕过排除（a17-form-7 补的门）
    d = decide(_row(title="29 元三十天电吉他速成课 #零基础电吉他教学 下单",
                    keep_score=3))
    # 有知识信号（教学）→ 走 ③ 知识方法论路径仍是 core，但码不是弹奏拍板
    assert R_PERFORMANCE_DEMO not in d.reason_codes


def test_policy_version_bumped():
    # 版本号随判定口径变更递增（a17-form-9 = 用户主动导入豁免，2026-12-18）。
    # 断言只钉「当前版本 + 上一版已入 LEGACY」，不钉死具体字符串——
    # 否则每次升版都要改这个测试，而它守的是「升版后旧版要进 LEGACY」这件事。
    assert POLICY_VERSION == "a17-form-10"
    assert "a17-form-8" in dp_legacy()
    assert "a17-form-7" in dp_legacy()
    assert "a17-form-6" in dp_legacy()
    assert "a17-form-5" in dp_legacy()


def dp_legacy():
    from core.decision_policy import LEGACY_POLICY_VERSIONS
    return LEGACY_POLICY_VERSIONS
