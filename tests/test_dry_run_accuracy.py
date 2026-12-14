# -*- coding: utf-8 -*-
"""R199 dry-run 口径修正测试。

修复的缺陷：dry-run 分支在 uid 查重之前 return，导致预览把已入库条目
也算进「成功」——实测预览 386 vs 实跑新增 220。修复后 dry-run 用只读
连接查重，预判结果与实跑一致。

锁定三点：
1. dry-run 遇已入库 uid → action=skipped（与实跑口径一致）；
2. 库不存在/打不开 → 降级为普通预览（不阻塞）；
3. 汇总行是「将新增/已存在跳过/失败」三段式。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.store import connect as db_connect  # noqa: E402
import ingest_generic as ig  # noqa: E402
import source_adapters as sa  # noqa: E402
import ingest_sources as isrc  # noqa: E402

LONG_TEXT = "这是一段足够长的测试正文，用来通过最短字数校验，共包含几十个汉字以确保险查不误伤。" * 2


def _dr_args(db: Path, note_dir: Path) -> argparse.Namespace:
    return argparse.Namespace(
        kind="generic", title="", author="", bucket="随手记",
        min_chars=30, dry_run=True, db=str(db), note_dir=str(note_dir),
    )


def _mk_doc(seed: str = "") -> sa.SourceDoc:
    """seed 参数仅用于生成不同正文变体（doc_from_note 的 seed=正文前 500 字）。"""
    text = LONG_TEXT if not seed else LONG_TEXT + f"（变体 {seed}）"
    return sa.doc_from_note(text, "测试条目")


def test_dry_run_flags_existing_uid_as_skipped(tmp_path):
    """已入库 uid：dry-run 预判 skipped，不再计入成功。"""
    db = tmp_path / "cat.sqlite3"
    with db_connect(db):
        pass  # 先建 schema（_persist 直连 sqlite3，需要 items 表已存在）
    doc = _mk_doc("seed-dup-1")
    args = _dr_args(db, tmp_path / "notes")
    # 先真实入库一次
    state: dict = {}
    assert ig.ingest_doc(doc, argparse.Namespace(
        kind="generic", title="", author="", bucket="随手记",
        min_chars=30, dry_run=False, db=str(db), note_dir=str(tmp_path / "notes"),
    ), state_holder=state) == 0
    assert state["action"] == "ingested"

    # dry-run 预判同一 uid
    state2: dict = {}
    rc = ig.ingest_doc(doc, args, state_holder=state2)
    assert rc == 0
    assert state2["action"] == "skipped"  # 修复前这里是 dry_run → 被计入成功


def test_dry_run_new_uid_still_dry_run(tmp_path):
    """新 uid：dry-run 仍是预览（action=dry_run，未写库）。"""
    db = tmp_path / "cat.sqlite3"
    with db_connect(db):
        pass
    state: dict = {}
    rc = ig.ingest_doc(_mk_doc("seed-new-1"), _dr_args(db, tmp_path / "notes"),
                       state_holder=state)
    assert rc == 0 and state["action"] == "dry_run"
    import sqlite3
    conn = sqlite3.connect(db)
    n = conn.execute("select count(*) from items").fetchone()[0]
    conn.close()
    assert n == 0  # 没写


def test_dry_run_missing_db_falls_back_to_preview(tmp_path):
    """库不存在：不炸、按新条目预判（降级 preview）。"""
    state: dict = {}
    rc = ig.ingest_doc(_mk_doc("seed-no-db"),
                       _dr_args(tmp_path / "no-such.sqlite3", tmp_path / "notes"),
                       state_holder=state)
    assert rc == 0 and state["action"] == "dry_run"


def test_dry_run_summary_three_segment(tmp_path, capsys):
    """汇总行区分「将新增 / 已存在跳过 / 失败」，且与实跑口径一致。"""
    db = tmp_path / "cat.sqlite3"
    with db_connect(db):
        pass  # 同上：先建 schema
    notes = tmp_path / "notes"
    args_real = argparse.Namespace(
        kind="generic", title="", author="", bucket="随手记",
        min_chars=30, dry_run=False, db=str(db), note_dir=str(notes),
    )
    # 清单：两条相同 seed 的 note → 第一次实跑入 1 条，第二次 dry-run 应预判 0 新增
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps([
        {"kind": "note", "text": LONG_TEXT, "title": "条目A"},
        {"kind": "note", "text": LONG_TEXT + "（第二条变体，正文略有不同）", "title": "条目B"},
    ], ensure_ascii=False), encoding="utf-8")

    assert isrc.ingest_sources(manifest, args_real) == 0          # 实跑：2 新增
    out1 = capsys.readouterr().out
    assert "成功 2" in out1

    args_dry = argparse.Namespace(
        kind="generic", title="", author="", bucket="随手记",
        min_chars=30, dry_run=True, db=str(db), note_dir=str(notes),
        no_enrich=True,
    )
    assert isrc.ingest_sources(manifest, args_dry) == 0           # dry-run 复查
    out2 = capsys.readouterr().out
    assert "将新增 0" in out2 and "已存在跳过 2" in out2           # 修复前：将新增 2
