"""P1 补（12-17）：重复残留识别（owner_paths）的回归测试。

背景：2026-12-17 实测 G1 迁移漏搬 62 条 WPS 旧文件（23MB/条、1.4GB）
留在 01-收藏，身份（no/seq）与 04-工作资料 的正主相同。老逻辑只按
valid_keys 判身份 → 把它们当成「正主」→ 永远清不掉。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402

OLD_FILE = (
    '---\nuid: "wps:abc"\nno: "24-5001"\nseq: 5001\n---\n'
    + bo.AUTO_BEGIN + "\n正文\n" + bo.AUTO_END + "\n"
    + bo.USER_BEGIN + bo.USER_DEFAULT + bo.USER_END + "\n"
)


def _setup(tmp_path, monkeypatch, content=OLD_FILE):
    collect = tmp_path / "01-收藏"
    collect.mkdir(parents=True)
    f = collect / "文件.md"
    f.write_text(content, encoding="utf-8")
    monkeypatch.setattr(bo, "COLLECT", collect)
    monkeypatch.setattr(bo, "PENDING", tmp_path / "02-待判断")
    monkeypatch.setattr(bo, "ARCHIVE", tmp_path / "98-已归档")
    return f


VALID = {"uid:wps:abc", "no:24-5001", "seq:5001"}


def test_duplicate_stale_file_is_planned_for_move(tmp_path, monkeypatch):
    """同身份但留在旧位置的文件 = 重复残留，应被 plan 出来搬走。"""
    stale = _setup(tmp_path, monkeypatch)
    # 情况一：没有 owner_paths（旧行为）→ 不动它
    moves, _ = bo.plan_orphan_moves(VALID, frozenset(), set())
    assert moves == []
    # 情况二：正主在别处 → 它是重复残留，应搬走
    moves, _ = bo.plan_orphan_moves(
        VALID, frozenset(), {str(tmp_path / "04" / "正主.md")})
    assert len(moves) == 1
    assert moves[0]["reason"] == "duplicate_stale"
    assert moves[0]["src"] == str(stale)


def test_owner_file_is_never_planned(tmp_path, monkeypatch):
    """本轮生成的正主本身绝不能进移动清单。"""
    owner = _setup(tmp_path, monkeypatch)
    moves, _ = bo.plan_orphan_moves(VALID, frozenset(), {str(owner)})
    assert moves == []


def test_duplicate_stale_with_handwriting_is_kept(tmp_path, monkeypatch):
    """重复残留里若有用户手写内容 → 保留不搬（手写不能丢）。"""
    content = OLD_FILE.replace(
        bo.USER_BEGIN + bo.USER_DEFAULT + bo.USER_END,
        bo.USER_BEGIN + "\n我自己的笔记\n" + bo.USER_END)
    _setup(tmp_path, monkeypatch, content)
    moves, kept = bo.plan_orphan_moves(
        VALID, frozenset(), {str(tmp_path / "正主.md")})
    assert moves == []
    assert len(kept) == 1
