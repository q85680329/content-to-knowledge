"""Q74：版本号/产品名「精确化编造」机械回溯的单元测试。

三个真实事故做用例锚点（LLM 质检全部漏报，2026-12-10 人工抽查发现）：
  ① WorkBuddy 8.0   ② GLM5 → GLM-4.5   ③ 达芬奇 FILMSTUDIO / remove.bg
同时守住已知合法形态不误报：标题自带版本号、ASR 噪声大写词、证据里
分写的连字符名（GLM 4.5）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.evidence import EvidencePack  # noqa: E402
from faithfulness_check import fabricated_tokens  # noqa: E402


def _claims(pack: EvidencePack, summary: str) -> list[str]:
    return [v["claim"] for v in fabricated_tokens(pack, summary)]


def _one(claim_contains: str, claims: list[str]) -> bool:
    return any(claim_contains in c for c in claims)


def test_workbuddy_80_fabricated():
    """口播只说 WorkBuddy，摘要精确化出 8.0 → 必须报。"""
    pack = EvidencePack(uid="t1", title="新工具发布",
                        asr_polished="今天给大家介绍 WorkBuddy 这款工具，非常好用")
    claims = _claims(pack, "WorkBuddy 发布了 8.0 版本，功能更强")
    assert _one("8.0", claims), claims


def test_version_in_evidence_ok():
    """证据里确实有 8.0 → 不报。"""
    pack = EvidencePack(uid="t2", title="",
                        asr_polished="WorkBuddy 8.0 发布了，功能更强")
    assert _claims(pack, "WorkBuddy 8.0 发布") == []


def test_glm5_to_glm45():
    """GLM5（粗略）→ GLM-4.5（精确化小版本）→ 必须报 4.5。"""
    pack = EvidencePack(uid="t3", title="",
                        asr_polished="这个模型是 GLM5，性能很强")
    claims = _claims(pack, "GLM-4.5 的性能表现")
    assert _one("4.5", claims), claims


def test_hosted_version_spaced_in_evidence_ok():
    """证据写作 GLM 4.5（分写），摘要 GLM-4.5 → 版本号应命中，不报。"""
    pack = EvidencePack(uid="t4", title="",
                        asr_polished="模型是 GLM 4.5 版本")
    assert _claims(pack, "GLM-4.5 表现不错") == []


def test_remove_bg_dotted_name():
    """remove.bg 是证据里没有的点分产品名 → 报；证据有 → 不报。"""
    pack = EvidencePack(uid="t5", title="在线抠图工具",
                        asr_polished="这个网站可以一键抠图，还有压缩图片功能")
    claims = _claims(pack, "用 remove.bg 可以一键抠图")
    assert _one("remove.bg", claims), claims

    pack2 = EvidencePack(uid="t6", title="",
                         asr_polished="推荐 remove.bg 这个网站")
    assert _claims(pack2, "remove.bg 一键抠图") == []


def test_filmstudio_merged_name():
    """证据里只有 FILM 和 Studio 分开出现，摘要合并成 FILMSTUDIO → 报。"""
    pack = EvidencePack(uid="t7", title="达芬奇调色",
                        asr_polished="达芬奇这款软件的 film 模式和 studio 模式")
    claims = _claims(pack, "达芬奇 FILMSTUDIO 的调色流程")
    assert _one("FILMSTUDIO", claims), claims


def test_caps_word_in_title_ok():
    """全大写词在标题里 → 不报（OOTD 这类四字以下也不进正则）。"""
    pack = EvidencePack(uid="t8", title="GUNSNROSE 经典翻弹",
                        asr_polished="弹一段枪花的歌")
    assert _claims(pack, "GUNSNROSE 的经典旋律") == []


def test_title_version_ok():
    """版本号来自标题（用户手写、可靠）→ 不报。"""
    pack = EvidencePack(uid="t9", title="夏日搭配2.0",
                        asr_polished="今天分享夏季穿搭")
    assert _claims(pack, "夏日搭配 2.0 的思路") == []


def test_short_summary_and_no_evidence():
    """极短摘要 / 无证据 → 直接跳过，不产出违规。"""
    pack = EvidencePack(uid="t10", title="", asr_polished="")
    assert fabricated_tokens(pack, "WorkBuddy 8.0 发布了更强的功能") == []
    pack2 = EvidencePack(uid="t11", title="t", asr_polished="x" * 60)
    assert fabricated_tokens(pack2, "短") == []


def test_fullwidth_and_thousands_ok():
    """全角数字与千分位逗号归一后命中 → 不报。"""
    pack = EvidencePack(uid="t12", title="",
                        asr_polished="销量达到 １.５ 万份，共 1,500 件")
    claims = _claims(pack, "销量 1.5 万份，共 1500 件")
    assert not _one("1.5", claims) and not _one("1500", claims), claims


# ── R259：ASR 换行切词 → 跨行精确拼接（2026-12-18）─────────────────────
# 真实事故：bilibili:BV1yU4y157zN 口播原文是
#     「…控制前面的WS
#       2812的这个灯板显示声音的频谱…」
# 摘要写「控制 WS2812 灯板显示频谱」完全有据，却因换行被立
# fabricated_entity。下面同时钉住「该放行的放行」与「真编造仍被抓」。


def test_cross_line_split_name_ok():
    """证据里 WS 与 2812 被换行切开 → 视为有据，不报。"""
    pack = EvidencePack(uid="t13", title="桌面像素音频灯",
                        asr_polished="通过程序控制前面的WS\n2812的这个灯板显示声音的频谱")
    claims = _claims(pack, "控制 WS2812 灯板显示频谱")
    assert not _one("WS2812", claims), claims


def test_cross_line_crlf_split_name_ok():
    """CRLF 换行同样要能拼上（R259 修的第一个 bug）。"""
    pack = EvidencePack(uid="t14", title="",
                        asr_polished="控制前面的WS\r\n2812的灯板")
    assert _claims(pack, "控制 WS2812 灯板") == []


def test_cross_line_keeps_case_sensitive():
    """跨行拼接**保留大小写**：FILM\\nStudio 不能拼成 FILMSTUDIO，仍要报。"""
    pack = EvidencePack(uid="t15", title="达芬奇调色",
                        asr_polished="达芬奇有 FILM\nStudio 两个模式")
    claims = _claims(pack, "达芬奇 FILMSTUDIO 的流程")
    assert _one("FILMSTUDIO", claims), claims


def test_cross_line_same_case_is_evidence():
    """同大小写跨行（FILM\\nSTUDIO）算有据 → 不报。"""
    pack = EvidencePack(uid="t16", title="",
                        asr_polished="软件有 FILM\nSTUDIO 两个模式")
    assert _claims(pack, "达芬奇 FILMSTUDIO 流程") == []


def test_cross_line_non_adjacent_not_matched():
    """不相邻的两行拼不成 → 不放行（避免过度匹配）。"""
    pack = EvidencePack(uid="t17", title="",
                        asr_polished="前面是WS\n中间隔了一句\n2812在这里")
    claims = _claims(pack, "控制 WS2812 灯板")
    assert _one("WS2812", claims), claims


def test_cross_line_no_evidence_still_reported():
    """证据里根本没有该词 → 仍要报。"""
    pack = EvidencePack(uid="t18", title="",
                        asr_polished="今天讲讲怎么用这个灯板")
    claims = _claims(pack, "控制 WS2812 灯板显示频谱")
    assert _one("WS2812", claims), claims
