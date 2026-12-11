"""Q146 失败重试出口 + no_body 证据到货重摘 回归测试（2026-12-11）。

缺口①：35 条 failed 转录里 32 条 attempts=0、34 条错误写明可重试，
        但 pick_items 只选 not_requested → 永久卡死。补 pick_failed_retries。
缺口②：no_body 摘要前提（无证据）在转录/OCR 后到时失效，但
        SUMMARY_PENDING_WHERE 永久排除 no_body → 可恢复的内容损失。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import store  # noqa: E402
from core.failure_class import classify_failure, should_retry  # noqa: E402
from scripts.transcribe_batch import (  # noqa: E402
    RETRY_MAX_ATTEMPTS,
    pick_failed_retries,
)

_SCHEMA_STMTS: list[str] | None = None


def _db() -> sqlite3.Connection:
    """每个用例独立内存库；schema 从生产库只读 dump（已含全部迁移列）。

    裸 store.SCHEMA 缺 keep_status/decision_layer 等 migrate 追加的列，
    对 :memory: 直接跑 migrate 又会触发 WAL pragma 锁。生产库的
    sqlite_master 是最新结构，只读 dump DDL 最稳。
    """
    global _SCHEMA_STMTS
    if _SCHEMA_STMTS is None:
        prod = sqlite3.connect(
            f"file:{Path(__file__).resolve().parents[1] / 'config/state/catalog.sqlite3'}?mode=ro",
            uri=True,
        )
        _SCHEMA_STMTS = [
            row[0] for row in prod.execute(
                "select sql from sqlite_master "
                "where sql is not null and name not like 'sqlite_%'")
        ]
        prod.close()
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    for stmt in _SCHEMA_STMTS:
        con.execute(stmt)
    return con


def _row(con, uid: str, *, error: str, status: str = "failed",
         attempts: int = 0, created: str = "2026-12-10T00:00:00+00:00"):
    con.execute(
        "insert or replace into items (uid, platform, native_id, title, keep_status, "
        "decision_layer, transcript_status) values (?, 'douyin', ?, ?, 'keep', 'core', ?)",
        (uid, uid.split(":")[-1], "标题", status),
    )
    con.execute(
        "insert or replace into transcripts (uid, platform, native_id, text, chars, "
        "status, error, created_at, attempts) values (?, 'douyin', ?, '', 0, ?, ?, ?, ?)",
        (uid, uid.split(":")[-1], status, error, created, attempts),
    )
    con.commit()


def test_classify_throttled_terminal():
    """限流可重试、终态永不重试——这是队列能排空的关键。"""
    assert classify_failure("取地址失败（风控限流或接口异常，可重试）") == "throttled"
    assert classify_failure("视频已删除，无法下载") == "terminal"
    assert should_retry("视频已删除", 0) is False
    assert should_retry("风控限流", 0) is True


def test_pick_failed_retries_selects_due():
    """到期限流失败项被选中；未到期/终态/超上限/drop 一律不选。"""
    con = _db()
    now = datetime.now(timezone.utc) - timedelta(days=1)
    stamp = now.isoformat()
    _row(con, "douyin:1", error="风控限流", created=stamp)          # 到期
    _row(con, "douyin:2", error="视频已删除", created=stamp)        # 终态
    _row(con, "douyin:3", error="风控限流", attempts=RETRY_MAX_ATTEMPTS,
         created=stamp)                                              # 超上限
    _row(con, "douyin:4", error="风控限流", created=stamp)
    con.execute("update items set decision_layer='excluded' where uid='douyin:4'")
    con.commit()
    picked = [r["uid"] for r in pick_failed_retries(con, 10)]
    assert picked == ["douyin:1"], picked


def test_pick_failed_retries_backoff():
    """刚失败的限流项在退避期内不选，到期后选——防止加重风控。"""
    con = _db()
    recent = datetime.now(timezone.utc).isoformat()
    _row(con, "douyin:1", error="风控限流", attempts=1, created=recent)
    assert pick_failed_retries(con, 10) == []
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    assert len(pick_failed_retries(con, 10, now=future)) == 1


def test_invalidate_no_body_only():
    """只清 no_body 行；ok/failed/gave_up 的真实产物不动。"""
    con = _db()
    for status in ("no_body", "ok", "failed", "gave_up"):
        con.execute(
            "insert into summaries (uid, platform, native_id, status) "
            "values (?, 'douyin', ?, ?)", (f"douyin:{status}", status, status))
    con.commit()
    assert store.invalidate_stale_no_body_summary(con, "douyin:no_body") is True
    assert store.invalidate_stale_no_body_summary(con, "douyin:no_body") is False
    left = {r[0] for r in con.execute("select status from summaries")}
    assert left == {"ok", "failed", "gave_up"}, left


def test_no_body_pending_after_invalidate():
    """清 no_body 后条目重回摘要队列（有转录 ok 的证据）。"""
    con = _db()
    _row(con, "douyin:1", error="", status="ok")
    con.execute(
        "update transcripts set text='口播正文超过二十个字足够触发摘要门槛', "
        "chars=20, status='ok' where uid='douyin:1'")
    con.execute(
        "insert into summaries (uid, platform, native_id, status) "
        "values ('douyin:1','douyin','1','no_body')")
    con.commit()
    before = store.count_summary_pending(con)
    store.invalidate_stale_no_body_summary(con, "douyin:1")
    con.commit()
    assert store.count_summary_pending(con) == before + 1
