#!/usr/bin/env python
"""R35：无可核验正文的卷内呈现、OCR 碎片导读、预览页窄屏渲染。

背景（2026-12-08 实测）：存量里还有 55 条 faith=ok 的假摘要——正文剔除
ASR 幻觉句后不足 40 字，摘要全靠标题编；旧卷层只看 faith 状态，把它们
当事实渲染。另有 9 条纯 ASCII 的 OCR 乱码被当成「讲了什么」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.textutil import ocr_lead  # noqa: E402


def test_ocr_lead_drops_ascii_fragments():
    frag = ("[图 01.jpg]\nGAOHES\nf.d.scran\nDrug's\n0:001\n"
            "Yun-Sen\ntd.scrah")
    assert ocr_lead(frag) == ""
    assert ocr_lead("DJT NEWYORK") == ""
    assert ocr_lead("8 DunZI UJ") == ""


def test_ocr_lead_keeps_readable_english_and_chinese():
    en = ("?Eno Since 2013 Original design from ENO studio "
          "Beads for fun. High quality. Love life.")
    assert ocr_lead(en) != ""
    zh = "[图 01.jpg]\n选对壁纸\n三步设置\n清晰度优先\n分辨率 4K"
    assert "选对壁纸" in ocr_lead(zh)


def _row():
    return {
        "title": "出了山海关就别回头 #说唱",
        "author": "某作者",
        "tags": ["说唱", "东北"],
        "native_id": "7324640248674241827",
        "collected": "",
    }


def _extra(**kw):
    base = {
        "source_url": "https://example.com/v/1",
        "text": "", "chars": 0, "media_kind": "video",
        "ocr": "", "images": [], "cover_url": "",
        "summary": "视频标题为「出了山海关就别回头」，作者为不二 Double D。",
        "points": "说唱音乐|逃离东北", "value": "适合喜欢说唱的人",
        "questions": ["这首歌是谁唱的？"], "concepts": [], "tools": [],
        "evidence": "口播转录（已纠错）",
        "related": [{"title": "另一条", "no": "12-0001"}],
        "no_verifiable_body": False,
    }
    base.update(kw)
    return base


def test_render_entry_without_verifiable_body_drops_derived_fields():
    from build_kb import render_entry

    body = render_entry("30-0001", _row(), _extra(no_verifiable_body=True))
    assert "无可核验正文" in body
    assert "不宜当事实引用" in body
    assert "讲了什么" not in body
    assert "要点" not in body
    assert "可能问到" not in body
    assert "适合谁" not in body
    assert "相关条目" not in body
    assert "不二 Double D" not in body        # 假结论、假摘要都不该出现
    assert "出了山海关" in body               # 标题仍保留
    assert "30-0001" in body


def test_render_entry_with_body_still_shows_summary():
    from build_kb import render_entry

    # R45：引导块给首句结论，「讲了什么」只渲染剩余句（去重）。
    # 单句摘要的剩余句为空 → 整块不出现，不留空标题。
    two = _extra(no_verifiable_body=False)
    two["summary"] = ("视频标题为「出了山海关就别回头」，作者为不二 Double D。"
                      "全曲以说唱讲述离开东北的经历。")
    body = render_entry("11-0001", _row(), two)
    assert "讲了什么" in body
    assert "全曲以说唱讲述" in body          # 剩余句在
    assert body.count("不二 Double D") == 1  # 首句只出现一次（去重生效）
    assert "无可核验正文" not in body

    single = render_entry("11-0001", _row(), _extra(no_verifiable_body=False))
    assert "讲了什么" not in single           # 单句摘要不留空标题
    assert "不二 Double D" in single           # 首句仍在引导块里


def test_preview_tables_are_wrapped_for_narrow_screens():
    import build_preview

    html = build_preview.md_to_html("| 项 | 值 |\n|---|---|\n| 作者 | 某人 |\n")
    assert '<div class="tw"><table>' in html
    assert "</table></div>" in html
    assert "@media (max-width:760px)" in build_preview.CSS
    assert ".doc .tw" in build_preview.CSS


def test_abstain_summary_is_self_consistent():
    p = ROOT / "output" / "abstain-selfcheck.json"
    if not p.exists():
        return
    s = json.loads(p.read_text(encoding="utf-8"))["summary"]
    assert (s["A_history_recheck"] + s["B_index_only"]
            + s["C_needs_human"] == s["total"])
    # 【2026-12-18 修】原断言 `C < total` 在弃权层清零后（total=0、C=0）
    # 变成 `0 < 0` 恒假 → 误报。空集不是「所有条目都要人工」，是「没有条目
    # 要人工」：先要 C<=total；total>0 时才要求 C<total。
    assert s["C_needs_human"] <= s["total"]
    if s["total"] > 0:
        assert s["C_needs_human"] < s["total"]
