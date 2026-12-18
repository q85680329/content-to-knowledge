# -*- coding: utf-8 -*-
"""回归测试：「用户主动导入」豁免（2026-12-18 修 P9 弃权层真缺陷）。

**缺陷**：导入侧（ingest_generic / bilibili_import）写
``keep_reason='用户主动导入，跳过抖音价值过滤'`` 并直接 keep，
但判定链没有对应的豁免分支，又用 ``classify_reason()`` 的软推销词
把这些条目重新判掉一次。

**实测后果**：全库 PROMO_SOFT 92 条中 **76 条是误判**（用户自己导入的
业务数据），真·抖音带货条目只有 16 条。误伤最重的是大连办事处的
考核细则 / 稽查费用明细 / 活动执行分配 / 经销商出库清单等——共 75 条 WPS
全部停在弃权层，不进主卷 = 检索不到。

**豁免边界（必须锁死）**：
  ① 只跳推销门——证据门、游戏门照旧；
  ② 只认 ``keep_reason`` 里的标记——普通抖音带货条目绝不能被放过；
  ③ 标记串唯一来源是 ``core.decision_policy.USER_IMPORT_MARKER``。
"""
import pytest

from core import decision_policy as dp


def _row(**kw):
    """一条用户导入的业务数据：正文有促销核销单里的业务术语。"""
    base = dict(
        title="大连办事处稽查费用明细2024.2",
        ocr_text="",
        # 核销单里的业务术语：「团购/折扣/特价」在这里是费用科目，不是带货话术
        transcript_text=(
            "本月团购费用核销明细，含导购工资、陈列费、折扣核销与特价促销投入。" * 40
        ),
        summary="大连办事处2024年2月促销费用明细，含导购工资与陈列费数据。",
        keep_status="keep",
        keep_score=10,
        keep_reason=f"{dp.USER_IMPORT_MARKER}，跳过抖音价值过滤",
        transcript_status="ok",
        media_kind="article",
        image_urls="",
        cover_url="",
        bucket="",
    )
    base.update(kw)
    return base


def test_user_import_exempts_promo_gate():
    """核心用例：同样的正文，用户导入的进主卷，抖音带货的仍被推销门拦下。"""
    d = dp.decide(_row())
    assert d.layer == dp.LAYER_CORE, (
        f"用户主动导入的业务数据应进主卷，实际 {d.layer}/{d.status} {d.reason_codes}"
    )
    assert d.status == dp.STATUS_KEEP
    assert dp.R_PROMO_SOFT not in d.reason_codes
    assert dp.R_NO_KNOWLEDGE_SIGNAL not in d.reason_codes


def test_non_import_promo_still_blocked():
    """反向用例：**没有**导入标记的同款正文仍被推销门拦下（豁免不许扩大）。

    keep_score 给 10（与导入侧同值），确保不会被「模型未评分」先拦下——
    本用例要验的是推销门，不是评分门。
    """
    d = dp.decide(_row(keep_status="keep", keep_score=10, keep_reason=""))
    assert d.layer == dp.LAYER_REVIEW, (
        f"普通条目不该因本次修复被放行，实际 {d.layer}/{d.status}"
    )
    assert dp.R_PROMO_SOFT in d.reason_codes


def test_user_import_still_obeys_evidence_gate():
    """豁免只跳推销门：没证据的用户导入条目照样弃权（不制造空壳）。"""
    d = dp.decide(_row(
        title="某办公软件合集", transcript_text="", summary="",
        transcript_status="not_requested", media_kind="article",
    ))
    assert d.layer == dp.LAYER_REVIEW
    assert dp.R_NO_EVIDENCE in d.reason_codes


def test_user_import_still_obeys_game_gate():
    """豁免只跳推销门：游戏玩法照样排除（用户自己导入也不例外）。"""
    d = dp.decide(_row(
        title="原神深渊满级配队教学：手把手教你每期怎么打",
        transcript_text=(
            "本期深渊教学：卡莱塔大招循环，配队思路与手法讲解，逐帧演示如何通关。" * 30
        ),
    ))
    assert d.layer == dp.LAYER_EXCLUDED, (
        f"游戏玩法应照旧排除，实际 {d.layer}/{d.status}"
    )
    assert dp.R_GAME_PLAY_GUIDE in d.reason_codes


def test_marker_is_single_source():
    """导入脚本写标记串、判定链读标记串——必须引用同一个常量。

    只查**代码行**（剥掉注释与 docstring）——文档里描述这个标记是正常的，
    真正要防的是「代码里又写了一遍字面量」导致两处漂移。
    """
    import inspect
    import io
    import tokenize

    from scripts import bilibili_import, ingest_generic

    def code_only(src: str) -> str:
        out = []
        prev_type = tokenize.INDENT
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.type == tokenize.STRING and prev_type in (
                tokenize.INDENT, tokenize.NEWLINE, tokenize.NL
            ):
                continue  # docstring
            out.append(tok.string)
            if tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                                tokenize.DEDENT):
                prev_type = tok.type
        return " ".join(out)

    for mod in (ingest_generic, bilibili_import):
        src = inspect.getsource(mod)
        code = code_only(src)
        assert "USER_IMPORT_MARKER" in code, (
            f"{mod.__name__} 未引用常量，会与判定链漂移"
        )
        assert dp.USER_IMPORT_MARKER not in code, (
            f"{mod.__name__} 仍有硬编码的标记串字面量"
        )


def test_is_user_imported_helper():
    """豁免判据是纯函数，边界清楚。"""
    assert dp.is_user_imported("用户主动导入，跳过抖音价值过滤") is True
    assert dp.is_user_imported("用户主动导入") is True
    assert dp.is_user_imported("手机复核丢弃") is False
    assert dp.is_user_imported("") is False
    assert dp.is_user_imported(None) is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
