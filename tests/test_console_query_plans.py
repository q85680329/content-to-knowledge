#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""控制台两个重查询的查询计划守卫（2026-12-18 Q-E5B）。

背景：用户在控制台首页看到「请求超时：/api/progress 超过等待时间未响应」，
根因不是控制台挂了，是两个聚合查询在 3.7GB 的 transcripts 表上做全表扫描：

  · collect_rates 的「转录条/时」= select count(*) from transcripts
    where created_at>=? —— created_at 无索引 → SCAN transcripts，冷缓存 7.3s；
    build_snapshot 合计 28.5s > 前端等待窗口 8s（getJSON 默认 ms=8000）→ 必超时。
  · upload_review_queue 的复核页聚合：LEFT JOIN transcripts 取
    halluc_status，uid 索引不含该列 → 5234 次回表读巨型 text blob，
    冷缓存 15.8s；/api/review 合计 21.7s。

修法：给 core.store.PERF_INDEXES 补两条覆盖索引
（idx_th_created_at / idx_th_uid_halluc）。实测：
    转录条/时  7314ms → 1.1ms   （PLAN: SEARCH … USING COVERING INDEX）
    review 聚合 15812ms → 317ms
    /api/progress 33.5s → 2.6s  ｜ /api/review 21.7s → 0.49s

本文件钉住「查询计划不再回表」，否则日后有人清索引，控制台会静默退回超时状态，
而功能测试全绿。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.store import PERF_INDEXES, connect, upsert_item  # noqa: E402

# 这两条是控制台能用的前提；名字写死，防止有人「清理未用索引」。
CONSOLE_INDEXES = ("idx_th_created_at", "idx_th_uid_halluc")


def _plan(db: Path, sql: str, args=()) -> list[str]:
    c = sqlite3.connect(db)
    try:
        return [r[-1] for r in c.execute("explain query plan " + sql, args)]
    finally:
        c.close()


def _indexes(db: Path) -> set[str]:
    c = sqlite3.connect(db)
    try:
        return {r[0] for r in c.execute(
            "select name from sqlite_master where type='index'")}
    finally:
        c.close()


def _seeded_db(tmp_path: Path) -> Path:
    """造一张带大 text 列的库，复现 WPS 病根（回表 = 读巨型 blob）。"""
    db = tmp_path / "console_plan.sqlite3"
    with connect(db) as conn:
        for i in range(30):
            uid = f"wps:{i:04d}"
            # items 有 27 个 NOT NULL 列，走项目自己的写入函数补默认值
            upsert_item(conn, {
                "uid": uid,
                "platform": "wps",
                "native_id": f"n{i}",
                "title": f"条目{i}",
                "source_url": "file:///x.xlsx",
                "source": "wps",
                "bucket": "b",
                "transcript_status": "ok",
                "transcript_len": 40000,
                "note_path": f"{uid}.md",
            })
            conn.execute(
                "insert into transcripts (uid, text, chars, status, "
                "created_at, halluc_status) values (?,?,?,?,?,?)",
                (uid, "长" * 40000, 40000, "ok",
                 "2026-12-18T00:00:00+00:00", "suspect" if i % 3 == 0 else ""),
            )
            conn.execute(
                "insert into summaries (uid, summary, status, faith_status, "
                "created_at) values (?,?,?,?,?)",
                (uid, "摘要", "ok", "suspect" if i % 3 == 0 else "ok",
                 "2026-12-18T00:00:00+00:00"),
            )
    return db


def test_console_indexes_declared():
    """两条控制台索引必须在 PERF_INDEXES 里声明（migrate 会自愈建出来）。"""
    names = {n for n, *_ in PERF_INDEXES}
    for idx in CONSOLE_INDEXES:
        assert idx in names, f"PERF_INDEXES 缺 {idx}"


def test_console_indexes_exist_on_fresh_db(tmp_path: Path):
    """新库 connect() 后两条索引自动就位（幂等自愈路径）。"""
    db = tmp_path / "fresh.sqlite3"
    with connect(db):
        pass
    names = _indexes(db)
    for idx in CONSOLE_INDEXES:
        assert idx in names, f"新库缺 {idx}"


def test_rate_query_uses_created_at_index(tmp_path: Path):
    """「转录条/时」必须走 idx_th_created_at，不能 SCAN transcripts。

    SCAN transcripts = 扫全表 3.7GB → /api/progress 28.5s → 前端 8s 超时。
    """
    db = _seeded_db(tmp_path)
    plan = _plan(db, "select count(*) from transcripts where created_at>=?",
                 ("2026-12-01T00:00:00+00:00",))
    assert any("idx_th_created_at" in p for p in plan), plan
    assert not any("SCAN transcripts" in p for p in plan), plan


def test_review_join_uses_covering_index(tmp_path: Path):
    """复核页聚合的 transcripts 关联必须走 idx_th_uid_halluc，不回表读 text。"""
    db = _seeded_db(tmp_path)
    sql = (
        "select count(*), sum(case when s.faith_status='suspect' then 1 else 0 end),"
        " sum(case when t.halluc_status='suspect' then 1 else 0 end)"
        " from items i"
        " left join summaries s on s.uid=i.uid and s.status='ok'"
        " left join transcripts t on t.uid=i.uid and t.status='ok'"
        " where (s.faith_status='suspect' or t.halluc_status='suspect')"
    )
    plan = _plan(db, sql)
    assert any("idx_th_uid_halluc" in p for p in plan), plan
    assert not any("SCAN transcripts" in p for p in plan), plan


def test_console_index_skips_missing_created_at(tmp_path: Path):
    """老库缺 created_at 时跳过而不抛错（自愈、不阻塞主流程）。

    注意：迁移会给老 transcripts 表补 halluc_status（所以 idx_th_uid_halluc
    会建出来），但**不补** created_at/chars —— 这正是「缺列就跳过」的可观测点。
    """
    db = tmp_path / "old.sqlite3"
    c = sqlite3.connect(db)
    c.execute("create table transcripts (uid text primary key, status text)")
    c.execute("create table summaries (uid text primary key, status text)")
    c.commit()
    c.close()
    with connect(db):
        pass
    names = _indexes(db)
    assert "idx_th_created_at" not in names, "缺列时不硬建 idx_th_created_at"
    # 补上列的那条会建出来——证明机制是「按列可用性」而不是「一律不建」
    assert "idx_th_uid_halluc" in names
