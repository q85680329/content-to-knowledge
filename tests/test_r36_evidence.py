"""R36：证据充分性判据必须看 L1 原文，不能看 L2 有损导读。

回归背景（2026-12-08 反向抽查抓到）：
库里 09427248910074（core/keep）有 1064 字 OCR，内容是完整的
「声音突然变小怎么办」教程，但 ocr_lead 的「在最后一个句末标点收尾」
规则在开头的「怎么办？？？」处截断，只剩 11 字 → 低于 20 字门槛
→ 整条被判无可核验正文，摘要被隐去。163 项自检全绿却没发现，
因为自检只查「阈值两端相等」，查不出「判据用错了层」。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.evidence import (  # noqa: E402
    MIN_OCR_EVIDENCE,
    MIN_SPEECH_CHARS,
    has_verifiable_body,
    ocr_evidence_chars,
)
from core.hallucination import effective_chars  # noqa: E402
from core.textutil import ocr_lead  # noqa: E402


# 复现截断形态：标题问号在前，后面是超过 limit=160 的无标点教程步骤
_TUTORIAL_STEPS = (
    "1.找到系统桌面右下角喇叭 打开声音设置 打开音量合成器 "
    "点击声音设置 空间音效关闭 选择输出设备 声音控制面板 声音问题疑难解答"
)
TUTORIAL_OCR = (
    "[图 01.jpg]\n感觉声音突然变小 怎么办？？？\n" + _TUTORIAL_STEPS * 4
)


def test_l1_evidence_survives_lead_truncation():
    """L2 导读被问号截断到 11 字，但 L1 证据仍有 200+ 字。"""
    lead_chars = effective_chars(ocr_lead(TUTORIAL_OCR))
    evidence_chars = ocr_evidence_chars(TUTORIAL_OCR)
    assert lead_chars < MIN_OCR_EVIDENCE, "样本没触发截断，测试失去意义"
    assert evidence_chars >= MIN_OCR_EVIDENCE
    assert evidence_chars > lead_chars * 5


def test_has_verifiable_body_uses_l1_not_l2():
    assert has_verifiable_body(0, TUTORIAL_OCR)
    assert not has_verifiable_body(MIN_SPEECH_CHARS - 1, "")


def test_watermark_and_gibberish_are_not_evidence():
    """水印/乱码在 L1 也不算证据——放宽不能放到把噪音当正文。"""
    for ocr in (
        "[图 01.jpg]\nM\nSpotify\n[图 02.jpg]\nSOCCER HERO\nCR7 2019",
        "[图 01.jpg]\nVARleD\nVAleD\nVARJeD",
        "[图 01.jpg]\nBy_Zer0_67\nTO\n[图 02.jpg]\nBy_Zero_67\nPHOTO",
        "",
    ):
        assert ocr_evidence_chars(ocr) < MIN_OCR_EVIDENCE, ocr
        assert not has_verifiable_body(0, ocr)


def test_speech_threshold_shared():
    assert has_verifiable_body(MIN_SPEECH_CHARS, "")
    assert not has_verifiable_body(MIN_SPEECH_CHARS - 1, "")
