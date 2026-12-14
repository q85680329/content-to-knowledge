"""巡检不变量口径（2026-12-14）。

旧断言把「无语音但有画面文字的合法摘要」与「B站设计性终态不落 items」
当成数据损坏，每 30 分钟推一次微信假告警，把真故障淹掉。本测试锁新口径：
  1. 无语音摘要：只有在既无口播、又无可用画面文字时才报；
  2. 孤儿转录：B站 empty/skipped 终态是设计产物，不算孤儿。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import patrol  # noqa: E402
from core.store import connect as store_connect  # noqa: E402


def _blank_db():
    """最小内存库：只建巡检断言用到的三张表。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        create table items (
            uid text primary key, platform text, native_id text, title text,
            author text, observed_at text, source_url text, bucket text,
            transcript_status text, transcript_len integer, note_path text,
            source text, first_seen text, last_seen text, media_kind text,
            image_urls text, ocr_text text, image_ocr_status text, cover_url text,
            play_urls text, play_urls_at text, keyframe_status text,
            keep_status text, keep_score integer, keep_reason text, seq integer,
            gone_at text, intent_source text, decision_layer text,
            decision_status text, reason_codes text, policy_version text,
            decided_at text, evidence_fp text
        );
        create table transcripts (
            uid text primary key, platform text, native_id text, text text,
            chars integer, duration real, model text, status text, error text,
            created_at text, polished text, polish_status text, polish_model text,
            polish_note text, halluc_status text, halluc_note text,
            ts_segments text, polish_attempts integer, attempts integer
        );
        create table summaries (
            uid text primary key, platform text, native_id text, summary text,
            points text, value text, tags text, model text, source_len integer,
            status text, error text, created_at text, tools text, questions text,
            concepts text, evidence text, faith_status text, faith_note text,
            attempts integer, faith_note_history text, version integer,
            prompt_hash text, needs_rewrite integer, rewrite_attempts integer,
            source_hash text, faith_evidence text
        );
    """)
    return conn


def _insert_item(conn, uid, ocr="", platform="douyin", tstatus="empty"):
    conn.execute(
        "insert into items (uid,platform,native_id,ocr_text,transcript_status) "
        "values (?,?,?,?,?)",
        (uid, platform, uid.split(":")[-1], ocr, tstatus),
    )


def _insert_summary(conn, uid, evidence="", status="ok"):
    conn.execute(
        "insert into summaries (uid,platform,native_id,summary,status,evidence) "
        "values (?,?,?,?,?,?)",
        (uid, "douyin", uid.split(":")[-1], "一段摘要", status, evidence),
    )


def _insert_transcript(conn, uid, status, platform="bilibili"):
    conn.execute(
        "insert into transcripts (uid,platform,native_id,status) values (?,?,?,?)",
        (uid, platform, uid.split(":")[-1], status),
    )


def _problems(conn):
    return patrol.check_invariants(conn)


def test_ocr_only_summary_is_not_flagged():
    """无口播但有 ≥20 字画面文字，生成端合法摘要，巡检不得误报。"""
    conn = _blank_db()
    ocr = "[关键帧] 1) 「画面」：吉他手演示效果器。 2) 「文字」：Clean tone 清音 OverDrive/OD 过载 Distortion/DIS 失真"
    _insert_item(conn, "douyin:ocr1", ocr=ocr)
    _insert_summary(conn, "douyin:ocr1", evidence="画面文字 OCR（图文）")
    assert not any("无语音" in p for p in _problems(conn))


def test_blind_summary_is_flagged():
    """既无口播、又无画面文字，却生成 ok 摘要——真异常，必须报。"""
    conn = _blank_db()
    _insert_item(conn, "douyin:blind1", ocr="")
    _insert_summary(conn, "douyin:blind1")
    assert any("无语音且无画面文字" in p for p in _problems(conn))


def test_bili_terminal_transcripts_are_not_orphans():
    """B站 empty/skipped 终态只记 transcript，不落 items，是设计产物。"""
    conn = _blank_db()
    for i, status in enumerate(
        ("empty", "skipped_too_long", "skipped_no_video", "skipped_stuck")
    ):
        _insert_transcript(conn, f"bilibili:BVterm{i}", status)
    assert not any("孤儿" in p for p in _problems(conn))


def test_real_orphan_is_still_flagged():
    """非 B站设计终态的孤儿仍要报，不能一刀切放过。"""
    conn = _blank_db()
    _insert_transcript(conn, "douyin:orphan1", "ok", platform="douyin")
    problems = _problems(conn)
    assert any("孤儿" in p for p in problems)
    assert any("标称有正文但转录记录缺失" in p for p in problems) is False
