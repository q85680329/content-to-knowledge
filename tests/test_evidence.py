"""忠实度证据包与 p4 判定口径的单元测试（2026-12-07）。

覆盖四类实测问题：
  1. 证据源不完整（图文条目的原文在画面文字里，判定只看口播）
  2. 判定截断（模型只看到前 N 字，把没看到当成「原文没有」）
  3. 职责越界（ASR 错字被摘要照抄，反被判「摘要编造」）
  4. 遗漏算违规（摘要省略细节被判不忠实）
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from core import evidence as ev
from core.evidence import EvidencePack
from core.near_match import adjudicate, extract_terms

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "faithfulness_check_mod", ROOT / "scripts" / "faithfulness_check.py")
fc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fc)


def test_judge_sees_all_evidence_sources():
    pack = EvidencePack(
        uid="u1", title="世界电影十佳 #电影",
        asr_polished="释迦个人的观点", asr_raw="是家个人的观点",
        ocr_text="画面：北京电影学院教授苏牧在红色座椅上",
    )
    text = ev.render_for_judge(pack)
    assert "证据 1" in text and "标题" in text
    assert "证据 2" in text and "口播纠错稿" in text
    assert "证据 3" in text and "原始" in text
    assert "证据 4" in text and "画面文字" in text
    assert "苏牧" in text


def test_judge_sees_ocr_when_no_transcript():
    """图文条目：没有口播，原文就是画面文字，必须进判定。"""
    pack = EvidencePack(uid="u2", title="TOP10 skill 榜单",
                        ocr_text="Remotion 官方维护，覆盖最全面 3.4k stars")
    text = ev.render_for_judge(pack)
    assert "Remotion" in text
    assert "证据 4" in text


def test_truncation_is_declared():
    pack = EvidencePack(uid="u3", title="长文", asr_polished="字" * 20000)
    text = ev.render_for_judge(pack)
    # 必须显式告知「未展示部分不算原文没有」，否则模型会把后半段判成编造
    assert "未展示部分不算" in text


def test_noise_ocr_is_compacted():
    rows = "\n".join(["H2", "29", "G7", "A12"] * 40)
    pack = EvidencePack(uid="u4", title="拼豆图纸", ocr_text=rows)
    assert pack.ocr_is_noise is True
    text = ev.render_for_judge(pack)
    assert "行编号/单字略" in text
    assert text.count("H2") < 5


def test_fingerprint_tracks_content_change():
    a = EvidencePack(uid="u5", title="t", asr_polished="原文 A")
    b = EvidencePack(uid="u5", title="t", asr_polished="原文 B")
    assert ev.fingerprint(a) != ev.fingerprint(b)
    assert len(ev.fingerprint(a)) == 12


def test_full_source_includes_ocr_and_title():
    pack = EvidencePack(uid="u6", title="标题名", asr_polished="口播",
                        ocr_text="画面文字")
    src = ev.full_source(pack)
    assert "标题名" in src and "口播" in src and "画面文字" in src


def test_omission_is_not_infidelity():
    ok, basis = adjudicate("原文第一点第二点", "摘要未提及原文的第二点",
                           ignore_omission=True)
    assert ok is True and "遗漏" in basis
    # 旧口径保留：默认仍然交给人工
    old, _ = adjudicate("原文第一点第二点", "摘要未提及原文的第二点")
    assert old is False


def test_summary_copied_asr_error_is_cleared():
    """摘要照抄原文错字（释迦个人）不是编造——原文逐字就有。"""
    pack = EvidencePack(uid="u7", title="世界电影十佳",
                        asr_polished="本世纪的世界电影，释迦个人的观点啊。")
    summary = "视频列举了释迦个人对本世纪世界电影的十部推荐作品。"
    result = {"violations": [{"claim": "摘要写「释迦个人」，原文没有这个实体",
                              "type": "fabricated_entity"}]}
    status, note = fc._merge_verdict(result, pack, summary)
    assert status == "ok"
    assert "规则回溯放行" in note


def test_model_guess_inside_claim_is_ignored():
    """模型在 claim 里夹带自己的猜测（应为《心灵奇旅》），不能被拿去检索。"""
    pack = EvidencePack(uid="u8", title="世界电影十佳",
                        asr_polished="多灵之马、鲸鱼马戏团、香水")
    summary = "列举了《多灵之马》《鲸鱼马戏团》《香水》。"
    result = {"violations": [{
        "claim": "《多灵之马》是 ASR 误识，应为《心灵奇旅》",
        "type": "fabricated_entity"}]}
    status, _ = fc._merge_verdict(result, pack, summary)
    assert status == "ok"


def test_soft_violations_do_not_isolate():
    pack = EvidencePack(uid="u9", title="12 个技巧", asr_polished="下波 上波 勾弦")
    result = {"violations": [{"claim": "摘要说七项技巧", "type": "fabricated_number"},
                             {"claim": "摘要补了原文没有的细节",
                              "type": "unsupported_detail"}]}
    status, note = fc._merge_verdict(result, pack, "列举了七项技巧")
    assert status == "ok"
    assert "提示（不隔离）" in note


def test_distortion_cannot_be_cleared_by_word_overlap():
    """「原文提过《香水》」不代表「原文推荐《香水》」，词面命中不能放行。"""
    pack = EvidencePack(uid="u10", title="电影十佳", asr_polished="香水、鲸鱼马戏团")
    result = {"violations": [{"claim": "摘要说推荐《香水》，原文明确说不推荐",
                              "type": "distortion"}]}
    status, _ = fc._merge_verdict(result, pack, "推荐《香水》")
    assert status == "suspect"


def test_title_number_conflict_isolates():
    pack = EvidencePack(uid="u11",
                        title="GitHub 上这 20 个累计 50 万 Star 的开源工具",
                        asr_polished="这里有这 2 个回应工具")
    status, note = fc._merge_verdict({"violations": []}, pack,
                                     "介绍 GitHub 上 2 个回应工具")
    assert status == "suspect"
    assert "title_conflict" in note


def test_title_quantity_word_not_misreported():
    pack = EvidencePack(uid="u12", title="本世纪的世界电影十佳",
                        asr_polished="多灵之马、鲸鱼马戏团")
    status, _ = fc._merge_verdict({"violations": []}, pack, "列举了十部推荐作品")
    assert status == "ok"


def test_book_title_marks_are_extracted():
    terms = extract_terms("摘要中提到的《多灵之马》《鲸鱼马戏团》为 ASR 误识")
    assert "多灵之马" in terms and "鲸鱼马戏团" in terms


def test_atomic_fact_fallbacks_still_work():
    """Q62 既有能力不能被 p4 破坏：Cloud→Claude 这类拼写近似仍放行。"""
    ok, basis = adjudicate("用 cloud 模型写代码", "编造具体名字：Claude")
    assert ok is True and "Claude" in basis


def test_decision_fingerprint_tracks_every_verdict_input():
    """R55：判定读到的字段变了，指纹必须变，否则结论静默过期。

    实测证据：52 条 reason_codes 是 KNOWLEDGE_PRESENT 却 keep_score=-1——
    按现行规则 ② 会拦成 UNSCORED、根本到不了 ⑥，说明判定时有分、之后被
    改回 -1，而指纹没变所以从没重判。
    """
    from core.forms import decision_fingerprint as df

    base = {
        "title": "吉他教学", "ocr_text": "[关键帧] 文字：TAB",
        "transcript_text": "x" * 60, "polished": "", "keyframe_status": "done",
        "summary": "讲了指法", "keep_status": "drop", "keep_score": 3,
        "keep_reason": "规则:推销", "media_kind": "video",
        "image_urls": "", "cover_url": "",
    }
    f0 = df(base)
    assert f0.count("|") == 2          # 指纹 12 + kf + 8 位尾哈希

    for key, val in (
        ("summary", "讲了别的"),          # 知识信号来自 summary
        ("keep_score", -1),              # ② UNSCORED
        ("keep_status", "keep"),         # ⑤ 历史 drop
        ("keep_reason", "LLM异常"),       # ② 拒答/异常
        ("media_kind", "image"),         # 形态判定
        ("cover_url", "http://x/1.jpg"),  # 素材层 has_media
    ):
        assert df({**base, key: val}) != f0, f"改 {key} 必须换指纹"

    # 判定不读的字段不该影响指纹，否则每次分类变化都白重判一遍
    assert df({**base, "author": "张三", "bucket": "音乐"}) == f0

    # 同样内容不同 dict 顺序 → 指纹稳定（不能靠插入顺序）
    shuffled = {k: base[k] for k in reversed(list(base))}
    assert df(shuffled) == f0
