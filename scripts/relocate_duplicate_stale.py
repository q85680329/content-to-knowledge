#!/usr/bin/env python3
"""P1 补：把「重复残留」笔记分批移到归档区（移动不删除）。

背景：2026-12-17 实测 G1 迁移漏搬 486 条旧笔记（1.56GB，其中 62 条
23MB/条的 WPS 大表）留在旧位置。它们的身份（uid/no/seq）与本轮生成的正主
相同，但文件本身是重复的——build_obsidian 每轮重建只搬 40 条（绕工具层
50/turn 闸门），486 条要跑 13 轮全量重建（每次 6.5 分钟）。本脚本一次跑完。

判定复用 build_obsidian.plan_orphan_moves()（纯函数，owner_paths 区分正主
与重复残留），执行复用 apply_moves()（移动不删除、幂等、写审计日志）。

用法：
    python scripts/relocate_duplicate_stale.py --dry-run   # 只看清单
    python scripts/relocate_duplicate_stale.py             # 执行（默认每批 40）
    python scripts/relocate_duplicate_stale.py --batch 100
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
UID_RE = re.compile(r'^uid:\s*"[^"]+"', re.M)


def _owner_paths() -> set[str]:
    """本轮生成的正主 = vault 里带 uid 的文件（E7 之后每篇都有 uid）。"""
    out = set()
    for p in bo.VAULT.rglob("*.md"):
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(2000)
        except OSError:
            continue
        if UID_RE.search(head):
            out.add(str(p))
    return out


def _valid_keys() -> set[str]:
    """库内所有条目的身份键（uid + seq）。"""
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    keys = set()
    for r in conn.execute("select uid, seq from items"):
        keys.add("uid:" + r["uid"])
        if r["seq"]:
            keys.add("seq:" + str(r["seq"]))
    conn.close()
    return keys


def main() -> int:
    ap = argparse.ArgumentParser(description="重复残留笔记分批迁移（移动不删除）")
    ap.add_argument("--batch", type=int, default=bo.DEFAULT_MOVE_BATCH)
    ap.add_argument("--dry-run", action="store_true", help="只列本批清单，不写盘")
    args = ap.parse_args()

    owners = _owner_paths()
    valid = _valid_keys()
    moves, kept = bo.plan_orphan_moves(valid, frozenset(), owners)
    # 只处理重复残留（孤儿另由 build_obsidian 的 sweep 负责）
    dup = [m for m in moves if m.get("reason") == "duplicate_stale"]
    if args.dry_run:
        for m in dup[:args.batch]:
            print(f"[dry-run] {m['src']} -> {m['dst']}")
        print(f"预览本批 {min(args.batch, len(dup))}｜重复残留候选 {len(dup)}"
              f"｜正主 {len(owners)}｜含手写保留 {len(kept)}")
        return 0

    moved, remaining = bo.apply_moves(
        dup, batch=args.batch, log_kind="duplicate_stale")
    print(f"已移动 {moved} 条｜未完成 {remaining} 条"
          f"（再跑一次继续，或加大 --batch）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
