# -*- coding: utf-8 -*-
"""编目重建的失效判定必须按平台隔离（P0 事故回归，2026-12-14）。

事故经过（生产库实测）：B站笔记落在 ``bilibili-kb/``，而 ``catalog.rebuild``
只扫 ``douyin-kb``。seen 集合里只有抖音 uid → 库内 411 条 B站条目全被判
「已从知识库消失」，349 条当场打 gone_at（337 条有字幕正文、全是 core/keep），
建卷按 gone_at 排除 → B站内容从所有卷里静默消失。

这里锁住的语义：**没扫过的平台，不许判失效**。
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import catalog, store


def _make_note(path: Path, aweme_id: str, source: str = "collection") -> None:
    path.write_text(
        "---\n"
        f'aweme_id: "{aweme_id}"\n'
        'title: "测试"\n'
        f'source: "{source}"\n'
        "---\n\n# 测试\n",
        encoding="utf-8",
    )


def _seed(db: Path, uid: str, platform: str) -> None:
    with store.connect(db) as conn:
        store.upsert_item(conn, {
            "uid": uid,
            "platform": platform,
            "native_id": uid.split(":", 1)[1],
            "title": "库内已有",
            "author": "a",
            "observed_at": "",
            "source_url": "",
            "bucket": "",
            # 已处理过的条目才在失效判定范围内，用 ok 代表「曾经成功入库」
            "transcript_status": "ok",
            "transcript_len": 10,
            "note_path": "",
            "source": "bilibili-subtitle" if platform == "bilibili" else "collection",
            "media_kind": "",
            "image_urls": "",
            "ocr_text": "",
        })


def _gone(db: Path, uid: str) -> str:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "select gone_at from items where uid=?", (uid,)
        ).fetchone()
        return (row[0] or "") if row else "missing"
    finally:
        conn.close()


def test_bilibili_item_not_killed_by_douyin_rebuild(tmp_path: Path):
    """抖音侧目录里找不到 B站条目 ≠ 它失效；不许打 gone_at。"""
    kb = tmp_path / "douyin-kb"
    kb.mkdir()
    db = tmp_path / "catalog.sqlite3"

    _seed(db, "bilibili:BV1AAAAAAAAA", "bilibili")
    _seed(db, "douyin:111", "douyin")
    # 抖音笔记还在，B站笔记不在本目录（真实布局：bilibili-kb/）
    _make_note(kb / "collection-111.md", "111")

    result = catalog.rebuild(db, kb)

    assert result["removed"] == 0
    assert _gone(db, "bilibili:BV1AAAAAAAAA") == ""
    assert _gone(db, "douyin:111") == ""


def test_douyin_item_still_marked_when_note_disappears(tmp_path: Path):
    """抖音笔记真的删了，原语义要保留：照样打 gone_at。"""
    kb = tmp_path / "douyin-kb"
    kb.mkdir()
    db = tmp_path / "catalog.sqlite3"

    _seed(db, "douyin:222", "douyin")

    result = catalog.rebuild(db, kb)

    assert result["removed"] == 1
    assert _gone(db, "douyin:222") != ""


def test_gone_item_is_not_resurrected_by_note_presence(tmp_path: Path):
    """md 是档案：取消收藏不删 md，所以「md 还在」不能当成恢复依据。

    实测背景：249 条 12-10 标记的失效收藏，md 全在。若重建按 md 存在就清
    gone_at，等于把用户已取消收藏的内容重新塞回卷里。
    """
    kb = tmp_path / "douyin-kb"
    kb.mkdir()
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:444", "douyin")
    # 先让条目处于失效态（模拟同步侧确认取消收藏）
    conn = sqlite3.connect(db)
    conn.execute("update items set gone_at='2026-12-10T10:58:09+00:00' where uid='douyin:444'")
    conn.commit()
    conn.close()

    _make_note(kb / "collection-444.md", "444")
    result = catalog.rebuild(db, kb)

    assert result["restored"] == 0
    assert _gone(db, "douyin:444") != ""


def test_extra_roots_only_contribute_uids(tmp_path: Path):
    """B站笔记根只贡献 uid（参与失效判定），不回写库、不改 source 溯源。"""
    kb = tmp_path / "douyin-kb"
    kb.mkdir()
    bili = tmp_path / "bilibili-kb"
    bili.mkdir()
    db = tmp_path / "catalog.sqlite3"

    _seed(db, "bilibili:BV1BBBBBBBBB", "bilibili")
    # 库内是转录来的正文（bilibili-whisper），md 里写的是字幕来源
    conn = sqlite3.connect(db)
    conn.execute("update items set source='bilibili-whisper' where uid='bilibili:BV1BBBBBBBBB'")
    conn.commit()
    conn.close()
    _make_note(bili / "BV1BBBBBBBBB.md", "BV1BBBBBBBBB", source="bilibili-subtitle")

    result = catalog.rebuild(
        db, kb,
        scanned_platforms=("douyin", "generic", "bilibili"),
        extra_note_roots=((bili, "bilibili"),),
    )

    assert result["extra_seen"] == 1
    assert result["removed"] == 0
    conn = sqlite3.connect(db)
    src = conn.execute(
        "select source from items where uid='bilibili:BV1BBBBBBBBB'"
    ).fetchone()[0]
    conn.close()
    assert src == "bilibili-whisper", "md 不得覆盖库内的转录溯源"
