# -*- coding: utf-8 -*-
"""R320：守护主题待办计数与 topic_grow.assign 的信号门禁同源。

2026-12-24 实测：R282 已阻断 3 条无文本信号 wechatfav 条目送 LLM，但
pipeline_daemon.count_pending_topics 仍按「进卷 + 未归属」计数，导致每 5 分钟
刷「3 批无进展」。本测试钉住新口径，并做负向测试确认计数真会随信号变化。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import topic_grow as tg  # noqa: E402
import pipeline_daemon as pd  # noqa: E402


def _make_db(path: Path, items: list[tuple], summaries: list[tuple] | None = None):
    conn = sqlite3.connect(path)
    conn.executescript("""
        create table items (
            uid text primary key, native_id text, title text, author text,
            media_kind text, ocr_text text, decision_layer text,
            decision_status text, gone_at text
        );
        create table summaries (
            uid text primary key, status text, tags text, summary text
        );
        create table topics (
            id integer primary key, name text, aliases text, keywords text, desc text
        );
        create table topic_entries (
            uid text primary key, topic_id integer, score real,
            reason text, assigned_at text
        );
    """)
    conn.executemany(
        "insert into items(uid, native_id, title, author, media_kind, ocr_text,"
        " decision_layer, decision_status, gone_at) values (?, ?, ?, ?, ?, ?, ?, ?, '')",
        items,
    )
    conn.executemany(
        "insert into summaries(uid, status, tags, summary) values (?, ?, ?, ?)",
        summaries or [],
    )
    conn.commit()
    conn.close()


_NO_SIGNAL = (
    "图片收藏", "图片占位|无效转录",
    "该转录内容仅包含一张图片的占位符，未提取到任何口播文字",
)
_REAL = ("Gemini 设置全局 Prompt 技巧", "AI工具|提示词", "讲解全局提示词配置")


def _rows():
    # 3 条无信号占位（基线不会命中）+ 1 条有真信号
    return [
        ("u1", "n1", _NO_SIGNAL[0], "", "image", "", "core", "keep"),
        ("u2", "n2", _NO_SIGNAL[0], "", "image", "", "core", "keep"),
        ("u3", "n3", _NO_SIGNAL[0], "", "image", "", "core", "keep"),
        ("u4", "n4", _REAL[0], "", "video", "", "core", "keep"),
    ]


def test_pending_assignable_count_excludes_no_signal(tmp_path):
    db = tmp_path / "catalog.sqlite3"
    _make_db(db, _rows(), [("u1", "ok", _NO_SIGNAL[1], _NO_SIGNAL[2]),
                           ("u4", "ok", _REAL[1], _REAL[2])])
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        assert tg.pending_assignable_count(conn) == 1
        # 负向测试：注入一条新的无信号进卷条目，计数仍为 1
        conn.execute(
            "insert into items(uid, native_id, title, author, media_kind, ocr_text,"
            " decision_layer, decision_status, gone_at) values"
            " ('u5','n5','图片收藏','','image','','core','keep','')"
        )
        conn.commit()
        assert tg.pending_assignable_count(conn) == 1
        # 负向测试：把一条无信号条目补上真 OCR，计数升为 2
        conn.execute("update items set ocr_text='货架上有促销立牌' where uid='u1'")
        conn.commit()
        assert tg.pending_assignable_count(conn) == 2
        # 已归属的条目不再计入
        conn.execute(
            "insert into topic_entries(uid, topic_id, score, reason, assigned_at)"
            " values ('u4', 1, 0.9, 'test', '2026-12-24')"
        )
        conn.commit()
        assert tg.pending_assignable_count(conn) == 1
    finally:
        conn.close()


def test_daemon_uses_same_pending_count(tmp_path, monkeypatch):
    db = tmp_path / "catalog.sqlite3"
    _make_db(db, _rows(), [("u1", "ok", _NO_SIGNAL[1], _NO_SIGNAL[2]),
                           ("u4", "ok", _REAL[1], _REAL[2])])
    monkeypatch.setattr(pd, "DB", db)
    assert pd.count_pending_topics() == 1
    # 负向测试：把 3 条占位标题换成真标题后，计数从 1 升为 4
    conn = sqlite3.connect(db)
    conn.execute("update items set title='真实标题' where uid in ('u1','u2','u3')")
    conn.commit()
    conn.close()
    assert pd.count_pending_topics() == 4
