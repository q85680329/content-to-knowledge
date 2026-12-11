"""R70 标签清单证据（2026-12-11）：词表形态的 L1 画面文字按条数判证据。

背景：弹奏教学字幕是一列技巧名（「勾弦、揉弦、切音扫弦」），有效字 8~15，
过不了 20 字散文门槛，于是弹奏演示类内容结构性判「无可核验正文」。
标签清单是「文字」段的 L1 真实画面文字——与 R56 关掉的「画面」段模型叙述
性质不同，后者仍然不算证据（见 test_narration_still_not_evidence）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.evidence import (
    MIN_LABEL_ITEMS,
    has_verifiable_body,
    ocr_label_items,
)


def kf(visual: str, onscreen: str) -> str:
    """规范 [关键帧] 两段格式（与 generate_video_keyframes 输出同构）。"""
    return f"[关键帧] 1)「画面」：{visual}\n2)「文字」：{onscreen}"


def test_guitar_technique_labels_pass():
    # 弹奏教学字幕一列技巧名：散文有效字 8 < 20，但 3 个标签就是证据
    ocr = kf("男声讲解并演示左手技巧", "勾弦、揉弦、切音扫弦")
    assert ocr_label_items(ocr) == ["勾弦", "揉弦", "切音扫弦"]
    assert has_verifiable_body(0, ocr)


def test_numbered_labels_pass():
    # 编号前缀剥掉：「2.无头滑音」→「无头滑音」
    ocr = kf("展示按弦动作变化", "2.无头滑音 12.推弦 23.打弦")
    assert ocr_label_items(ocr) == ["无头滑音", "推弦", "打弦"]
    assert has_verifiable_body(0, ocr)


def test_dedupe_kills_repeated_watermark():
    # 重复水印去重后只剩 1 个，不够清单门槛
    ocr = kf("双手编绳特写", "@杰克绳结 @杰克绳结 @杰克绳结")
    assert ocr_label_items(ocr) == ["杰克绳结"]
    assert not has_verifiable_body(0, ocr)


def test_pure_ascii_and_single_cjk_not_labels():
    ocr = kf("球鞋特写", "NIKE H & TRAIN W")
    assert ocr_label_items(ocr) == []
    assert not has_verifiable_body(0, ocr)


def test_fewer_than_three_labels_not_evidence():
    ocr = kf("一个人弹电吉他", "还弹什么吉他")
    assert ocr_label_items(ocr) == ["还弹什么吉他"]
    assert not has_verifiable_body(0, ocr)   # 1 个标签不够
    assert MIN_LABEL_ITEMS == 3


def test_narration_still_not_evidence():
    # R56 不回潮：「画面」段的模型叙述永远不算证据
    ocr = kf("一个男人在沙发上弹奏昂贵的电吉他并讲解各种技巧", "无")
    assert ocr_label_items(ocr) == []
    assert not has_verifiable_body(0, ocr)


def test_speech_and_prose_ocr_still_win():
    # 原有两条通道不受影响
    assert has_verifiable_body(40, "")
    assert has_verifiable_body(0, "右侧栏显示 GPU 温度 62 度，风扇转速正常")
