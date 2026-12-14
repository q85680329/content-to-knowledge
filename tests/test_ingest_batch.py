# -*- coding: utf-8 -*-
"""P2 多平台归拢：ingest_generic 批量入口（manifest.json）。

验收点（2026-12-14）：
- batch 子命令存在，逐条复用单条 ingest()，不重写落库逻辑；
- platform 覆盖生效：uid=platform:hash，wechat/bookmark 天然隔离、不互相覆盖；
- 逐条独立错误：一条坏（文件不存在/正文过短）不影响其余条目；
- 幂等：重复导入同一来源跳过，计数进 skipped 不进 ok；
- dry-run 全程不写库、不写笔记。
"""
import argparse
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# ingest_generic.py 在 scripts/ 下，用文件绝对路径导入，避开与 core 的命名冲突。
_spec = importlib.util.spec_from_file_location("ingest_generic", ROOT / "scripts" / "ingest_generic.py")
ig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ig)

from core.store import connect as db_connect  # noqa: E402

LONG_TEXT_A = "# 文章甲\n\n" + "这段文字用于测试批量导入是否正常工作，内容足够长以通过最短字数门槛。" * 4
LONG_TEXT_B = "# 文章乙\n\n" + "第二篇示例文章用来验证平台前缀隔离与逐条独立提交是否生效。" * 4


def _seed_db(path: Path) -> None:
    # 用项目建表入口初始化；若 SCHEMA 与 ingest 的 INSERT 列清单有分歧，
    # 这个测试会立刻暴露（这正是新库部署必须守住的点）。
    with db_connect(path):
        pass


def _make_manifest(tmp_path: Path, rows: list[dict]) -> Path:
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return p


def _args(tmp_path: Path, manifest: Path, db: Path, *, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        kind="batch", manifest=str(manifest), db=str(db),
        note_dir=str(tmp_path / "notes"), min_chars=20, dry_run=dry_run,
    )


def test_batch_ingests_with_platform_prefix(tmp_path: Path):
    (tmp_path / "a.md").write_text(LONG_TEXT_A, encoding="utf-8")
    (tmp_path / "b.md").write_text(LONG_TEXT_B, encoding="utf-8")
    db = tmp_path / "catalog.sqlite3"
    _seed_db(db)
    manifest = _make_manifest(tmp_path, [
        {"kind": "file", "target": str(tmp_path / "a.md"), "platform": "wechat", "title": "甲"},
        {"kind": "file", "target": str(tmp_path / "b.md"), "platform": "bookmark", "title": "乙"},
    ])

    rc = ig.ingest_batch(_args(tmp_path, manifest, db))

    assert rc == 0
    conn = sqlite3.connect(db)
    rows = conn.execute("select uid, platform, source from items order by uid").fetchall()
    conn.close()
    assert len(rows) == 2
    assert {r[1] for r in rows} == {"wechat", "bookmark"}
    assert all(r[0].startswith(r[1] + ":") for r in rows)  # uid 前缀与平台一致


def test_one_bad_row_does_not_block_others(tmp_path: Path):
    (tmp_path / "a.md").write_text(LONG_TEXT_A, encoding="utf-8")
    db = tmp_path / "catalog.sqlite3"
    _seed_db(db)
    manifest = _make_manifest(tmp_path, [
        {"kind": "file", "target": str(tmp_path / "missing.md"), "platform": "wechat"},
        {"kind": "file", "target": str(tmp_path / "a.md"), "platform": "bookmark"},
    ])

    rc = ig.ingest_batch(_args(tmp_path, manifest, db))

    assert rc == 3  # 有失败的批返回非 0
    conn = sqlite3.connect(db)
    assert conn.execute("select count(*) from items").fetchone()[0] == 1  # 好的那条仍入库
    conn.close()


def test_reimport_is_idempotent(tmp_path: Path):
    (tmp_path / "a.md").write_text(LONG_TEXT_A, encoding="utf-8")
    db = tmp_path / "catalog.sqlite3"
    _seed_db(db)
    manifest = _make_manifest(tmp_path, [
        {"kind": "file", "target": str(tmp_path / "a.md"), "platform": "wechat"},
    ])
    args = _args(tmp_path, manifest, db)

    ig.ingest_batch(args)
    ig.ingest_batch(args)  # 第二遍必须跳过

    conn = sqlite3.connect(db)
    assert conn.execute("select count(*) from items").fetchone()[0] == 1
    conn.close()


def test_dry_run_writes_nothing(tmp_path: Path):
    (tmp_path / "a.md").write_text(LONG_TEXT_A, encoding="utf-8")
    db = tmp_path / "catalog.sqlite3"
    _seed_db(db)
    manifest = _make_manifest(tmp_path, [
        {"kind": "file", "target": str(tmp_path / "a.md"), "platform": "wechat"},
    ])

    rc = ig.ingest_batch(_args(tmp_path, manifest, db, dry_run=True))

    assert rc == 0
    conn = sqlite3.connect(db)
    assert conn.execute("select count(*) from items").fetchone()[0] == 0
    conn.close()
    assert not (tmp_path / "notes").exists() or not list((tmp_path / "notes").glob("*.md"))


def test_platform_override_keeps_single_mode_default(tmp_path: Path):
    """不传 platform_override 时，单条 file 仍是 file: 前缀（向后兼容）。"""
    (tmp_path / "a.md").write_text(LONG_TEXT_A, encoding="utf-8")
    db = tmp_path / "catalog.sqlite3"
    _seed_db(db)
    ns = argparse.Namespace(
        kind="file", target=str(tmp_path / "a.md"), title="", author="", bucket="",
        min_chars=20, dry_run=False, db=str(db), note_dir=str(tmp_path / "notes"),
    )
    state: dict = {}
    ig.ingest(ns, state_holder=state)
    conn = sqlite3.connect(db)
    uid = conn.execute("select uid from items").fetchone()[0]
    conn.close()
    assert uid.startswith("file:")
    assert state["action"] == "ingested"
