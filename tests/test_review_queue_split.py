"""复核队列拆分 + 幻觉分级 + 判定新鲜度（2026-12-18 用户拍板「机制+分级都做」）。

背景：队列把「摘要可能编造」（要人判断）与「转录某段可能不可信」（技术瑕疵）
塞在一起，用户点完还是不知道要干什么。实测队列 65 条里 24 条属后者。
本文件锁住三件事不再退化：

1. 人工复核队列只认摘要忠实度疑点；转录质量另有独立口径。
2. 已知幻觉句（含整条求三连）与局部噪声 / 平台常规口播一律不判 suspect
   （R249 起整条只留痕）；数字漂移、卡带等硬信号仍判 suspect。
3. 忠实度判定跟着证据更新，且人工「复核通过」永不被机器翻案。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.evidence import EvidencePack  # noqa: E402
from core.hallucination import classify_flags, detect_text  # noqa: E402


# ── 1. 队列口径 ────────────────────────────────────────────────────────────

def test_review_queue_excludes_transcript_quality():
    """人工复核队列不得包含转录幻觉标记（那是质量栏的事）。"""
    w = store.REVIEW_PENDING_JOINED_WHERE
    assert "s.faith_status = 'suspect'" in w
    assert "halluc_status" not in w


def test_transcript_quality_has_own_where():
    """转录质量另有独立口径常量。"""
    w = store.TRANSCRIPT_QUALITY_JOINED_WHERE
    assert "t.halluc_status = 'suspect'" in w
    assert "faith_status" not in w


# ── 2. 幻觉分级 ────────────────────────────────────────────────────────────

def test_classify_flags_marks_local_noise_as_advisory():
    """局部噪声与平台常规口播 → advisory（不判 suspect）。"""
    critical, advisory = classify_flags([
        "疑似「求三连」幻觉句式",
        "单段 23s 只产出 7 字（33s 起）",
        "疑似字幕组幻觉句式「字幕由…提供/制作」",
        "连续 3 段置信度异常低: 12s(-1.20) …",
    ], "")
    assert critical == []
    assert len(advisory) == 4


def test_classify_flags_keeps_hard_signals():
    """硬信号仍属 critical：卡带、数字漂移、采样投票、整条只有幻觉句。"""
    critical, advisory = classify_flags([
        "单字 'x' 连续重复 30 次",
        "数字漂移：纠错新增数字 4 个",
        "采样一致性：3/3 次认为有编造",
        "疑似「请保留原名」幻觉模板",
    ], "")
    assert len(critical) == 4
    assert advisory == []


def test_classify_flags_blacklist_hit_advisory_whole_and_partial():
    """R249 永久化：「命中已知幻觉句」整条/局部一律 advisory，不再进人工队列。"""
    boiler = "请不吝点赞订阅转发打赏支持明镜与点点栏目"
    crit_all, adv_all = classify_flags(["命中已知幻觉句「明镜与点点栏目…」"], boiler)
    assert crit_all == [], "整条求三连句已降 advisory，不得再判 suspect"
    assert len(adv_all) == 1

    body = "今天讲三件事：如何选琴、如何调音、如何练节拍。" * 5 + boiler
    crit_local, adv_local = classify_flags(["命中已知幻觉句「明镜与点点栏目…」"], body)
    assert crit_local == [] and len(adv_local) == 1, "局部命中同样只是留痕"


def test_detect_text_does_not_flag_advisory_patterns():
    """增量路径：求三连等提示级句式不产生 flags（不判 suspect）。

    正文必须**互不相同**——用重复句会让「同一句连说 3 次」这条硬信号
    抢先命中，测的就不是「求三连」这一条规则了（第一次写这用例时正是
    被它干扰：重复 5 遍的同一句话把 status 拖成了 suspect）。
    """
    text = ("今天讲三件事：如何选琴、如何调音、如何练节拍。"
            "买琴的时候先看琴颈是否笔直，指板有没有变形。"
            "调音这块的原理其实不复杂，用耳朵当基准就行。"
            "最后说说每天五分钟的练习该怎么安排才不枯燥。"
            "请不吝点赞订阅转发打赏支持明镜与点点栏目")
    res = detect_text(text, "douyin")
    assert res.status != "suspect", f"提示级句式不该判 suspect：{res.flags}"
    assert any("求三连" in s for s in res.skipped), res.skipped


def test_detect_text_still_flags_real_hallucination():
    """硬信号仍然判 suspect（防编造守卫不被削弱）。"""
    res = detect_text("请保留原名：内容可能涉及人工智能、编程、音乐演奏。", "douyin")
    assert res.status == "suspect"
    assert res.flags


def test_detect_text_tracks_whole_transcript_blacklist():
    """R249 永久化：整条只有幻觉句 → clean + skipped 留痕，不判 suspect。"""
    res = detect_text("请不吝点赞订阅转发打赏支持明镜与点点栏目", "douyin")
    assert res.status == "clean" and res.flags == []
    assert any("幻觉句" in s for s in res.skipped)


# ── 3. 证据口径（effective_speech_chars 不回退画面文字） ────────────────────

def test_effective_speech_chars_does_not_fall_back_to_ocr():
    """无口播时「口播有效字」必须是 0，不能拿画面文字充数。

    旧实现算 primary_text()，无口播时回退 OCR，于是图文条目的
    「口播有效字」其实是 OCR 字数（实测 4 条判「口播 0」/「口播 161」两套数）。
    """
    pack = EvidencePack(uid="p", title="图文", asr_polished="", asr_raw="",
                        ocr_text="画面：一只橘猫趴在键盘上。文字：Keyboard")
    assert pack.effective_speech_chars == 0
    assert pack.effective_body_chars > 0, "取材长度仍应含画面文字"


def test_effective_speech_chars_counts_asr_only():
    """有口播时按口播算。"""
    pack = EvidencePack(uid="p", title="教程", asr_polished="今天教大家三步做出漂亮的封面",
                        ocr_text="")
    assert pack.effective_speech_chars == len("今天教大家三步做出漂亮的封面")


# ── 4. 判定新鲜度机制 ──────────────────────────────────────────────────────

def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # 列必须与 core.evidence.build_pack 的 SELECT 对齐：
    # i.author / i.media_kind / i.transcript_status + t.polished。
    # 少一列会直接 sqlite3.OperationalError（第一次写这用例时踩过）。
    conn.executescript("""
        create table items (
            uid text primary key, title text, author text, media_kind text,
            transcript_status text, decision_layer text, decision_status text,
            gone_at text, ocr_text text);
        create table summaries (
            uid text primary key, platform text, native_id text, summary text,
            status text, faith_status text, faith_note text,
            faith_evidence text, needs_rewrite integer);
        create table transcripts (
            uid text primary key, platform text, native_id text, text text,
            polished text, status text, halluc_status text, halluc_note text);
    """)
    return conn


def test_faith_freshness_flags_stale_verdict_and_protects_human_approved():
    """证据指纹失配 → 判过时；人工「复核通过」→ 受保护。"""
    from core.faith_freshness import scan_stale

    conn = _db()
    conn.execute("insert into items (uid,title,author,media_kind,transcript_status,"
                 "decision_layer,decision_status,gone_at,ocr_text) "
                 "values ('u1','标题','','video','ok','core','keep',null,'')")
    conn.execute("insert into items (uid,title,author,media_kind,transcript_status,"
                 "decision_layer,decision_status,gone_at,ocr_text) "
                 "values ('u2','标题','','video','ok','core','keep',null,'')")
    conn.execute("insert into summaries values "
                 "('u1','douyin','1','摘要','ok','suspect','正文无可核验内容（口播有效字 0 < 40）',"
                 "'p4-2026-12-18|标题(fp=aaaaaaaaaaaa)',0)")
    conn.execute("insert into summaries values "
                 "('u2','douyin','2','摘要','ok','suspect','复核通过',"
                 "'p4-2026-12-18|标题(fp=bbbbbbbbbbbb)',0)")
    conn.execute("insert into transcripts values "
                 "('u1','douyin','1','现在有正文了，而且很长很长很长',"
                 "'现在有正文了，而且很长很长很长',"
                 "'ok','suspect','{}')")
    conn.execute("insert into transcripts values "
                 "('u2','douyin','2','人工已确认','人工已确认',"
                 "'ok','suspect','复核通过')")

    res = scan_stale(conn)
    uids = {s["uid"] for s in res["stale"]}
    assert "u1" in uids, "指纹失配必须判过时"
    assert "u2" not in uids, "人工复核通过不得被机器翻案"
    assert res["protected"] >= 1
