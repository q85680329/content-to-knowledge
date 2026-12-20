#!/usr/bin/env python
"""ASR 固定幻觉句：带空格变体的识别、剔除、以及「整条幻觉」的判定。

背景（2026-12-07 实测）：whisper 在纯音乐/静音段会编出
「请不吝点赞 订阅 转发 打赏支持明镜与点点栏目」。黑名单原本存的是
**无空格整句**，而 ASR 输出**带空格**，`phrase in text` 恒为假 ——
全库 58 条命中里 18 条停在 clean 混进卷，其中 17 条正文只有这一句。
"""
from __future__ import annotations

import sqlite3

BOILER = "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目"


def _db():
    """内存库：items/transcripts 有大量 NOT NULL 列，逐列填满最省事。

    polished 是迁移加的列（不在 SCHEMA 里），内存库要手动补。
    """
    from core import store

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    try:
        conn.execute("alter table transcripts add column polished text default ''")
    except sqlite3.OperationalError:
        pass
    return conn


def _add(conn, uid: str, native_id: str, title: str, text: str) -> None:
    conn.execute(
        "insert into items(platform, native_id, title, author, observed_at,"
        " source_url, bucket, transcript_status, transcript_len, note_path,"
        " source, first_seen, last_seen, media_kind, image_urls, ocr_text, uid)"
        " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("douyin", native_id, title, "", "2026-12-07", "", "", "ok", len(text),
         "", "api", "2026-12-07", "2026-12-07", "video", "[]", "", uid),
    )
    conn.execute(
        "insert into transcripts(platform, native_id, text, chars, duration,"
        " model, status, error, created_at, uid)"
        " values(?,?,?,?,?,?,?,?,?,?)",
        ("douyin", native_id, text, len(text), 0.0, "large-v3", "ok", "",
         "2026-12-07", uid),
    )
    conn.commit()


def test_boilerplate_with_spaces_is_clean_but_tracked():
    """R249 永久化：整条求三连句认得出，但只留痕、不判 suspect。"""
    from core.hallucination import detect_text

    r = detect_text(BOILER)
    assert r.status == "clean"
    assert r.flags == []
    assert any("幻觉句" in s for s in r.skipped)


def test_boilerplate_with_punctuation_variants():
    """ASR 会换成顿号/逗号/换行，这些变体同样要认（只留痕不判疑点）。"""
    from core.hallucination import detect_text

    for variant in (
        "请不吝点赞、订阅、转发、打赏支持明镜与点点栏目",
        "请不吝点赞，订阅，转发，打赏支持明镜与点点栏目",
        "请不吝点赞\n订阅\n转发\n打赏支持明镜与点点栏目",
    ):
        r = detect_text(variant)
        assert r.status == "clean" and any("幻觉句" in s for s in r.skipped), variant


def test_strip_boilerplate_keeps_real_content():
    """剔除只删幻觉串，正文一字不能动。"""
    from core.hallucination import strip_boilerplate

    text = "先讲手型，再讲节奏。" + BOILER + "最后讲力度。"
    out, hits = strip_boilerplate(text)
    assert hits == 1
    assert "先讲手型，再讲节奏。" in out
    assert "最后讲力度。" in out
    assert "请不吝点赞" not in out


def test_strip_boilerplate_handles_book_title_marks():
    """【R273 实测】ASR 把「明镜与点点栏目」转成「《明镜》与《点点》栏目」。

    书名号不在标点集里 → compact 后整句不匹配 → strip_boilerplate
    **完全失效**（实测 hits=0、剥离后一字未动），幻觉句就这么进了卷
    （实测 3 条 core/keep 的 polished 正文命中）。

    这是同一类缺陷的**第二例**：2026-12-07 已经为中文引号补过一次，
    这次换成书名号又漏。字符集必须能容纳各种包裹符。
    """
    from core.hallucination import strip_boilerplate

    for variant in (
        "请不吝点赞、订阅、转发、打赏支持《明镜》与《点点》栏目。",
        "请不吝点赞、订阅、转发、打赏支持《明镜》与《点点》栏目",
        "签请不吝点赞、订阅、转发、打赏支持《明镜》与《点点》栏目 MVP。",
    ):
        out, hits = strip_boilerplate(variant)
        assert hits == 1, variant
        assert "请不吝点赞" not in out, variant
        assert "《明镜》" not in out, variant


def test_strip_boilerplate_book_title_variant_keeps_surrounding_text():
    """书名号变体被剥掉时，前后文一字不能动。"""
    from core.hallucination import strip_boilerplate

    text = ("今天要抱的仇，我就不可能拖明天。快意恩仇是我的个性。"
            "签请不吝点赞、订阅、转发、打赏支持《明镜》与《点点》栏目 MVP。"
            "这些都不在小的。")
    out, hits = strip_boilerplate(text)
    assert hits == 1
    assert "今天要抱的仇，我就不可能拖明天。" in out
    assert "这些都不在小的。" in out
    assert "请不吝点赞" not in out
    assert "《明镜》" not in out


def test_compact_strips_book_title_marks():
    """compact 必须去掉书名号，否则整句比对必然失败。"""
    from core.hallucination import compact

    assert "《" not in compact("《明镜》与《点点》")
    assert "》" not in compact("《明镜》与《点点》")


def test_strip_boilerplate_noop_on_normal_text():
    from core.hallucination import strip_boilerplate

    text = "今天讲三个要点：先看数据，再做实验，最后复盘。"
    out, hits = strip_boilerplate(text)
    assert hits == 0
    assert out == text


def test_boilerplate_only_flag():
    """正文只有一句幻觉 → 判定无有效口播。"""
    from core.hallucination import is_boilerplate_only

    assert is_boilerplate_only(BOILER) is True
    assert is_boilerplate_only("  " + BOILER + "  ") is True


def test_boilerplate_only_false_for_long_text():
    """长文里夹一句 → 不能判死整条（同卡带折叠的逻辑）。"""
    from core.hallucination import is_boilerplate_only

    long_text = "这一段讲游戏的美术风格和玩法设计，内容很扎实。" * 20 + BOILER
    assert is_boilerplate_only(long_text) is False


def test_boilerplate_only_false_without_hit():
    from core.hallucination import is_boilerplate_only

    assert is_boilerplate_only("今天天气不错，我们去公园散步吧。") is False


def test_evidence_pack_strips_boilerplate():
    """证据包里不能留幻觉句：质检员会把它当成「原文有支撑」。"""
    from core.evidence import build_pack

    conn = _db()
    _add(conn, "douyin:1", "1", "某首歌电吉他教学", BOILER)

    pack = build_pack(conn, "douyin:1")
    assert pack is not None
    assert "请不吝点赞" not in pack.primary_text()
    assert pack.effective_speech_chars == 0


def test_evidence_pack_keeps_long_speech():
    """长口播里夹一句幻觉：剔除后正文仍在，字数只少一句。"""
    from core.evidence import build_pack

    body = "这段讲的是电吉他音色的调整方法，先把增益降下来。" * 10 + BOILER
    conn = _db()
    _add(conn, "douyin:2", "2", "音色调整", body)

    pack = build_pack(conn, "douyin:2")
    assert "请不吝点赞" not in pack.primary_text()
    assert pack.effective_speech_chars > 100
