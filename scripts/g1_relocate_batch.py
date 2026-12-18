#!/usr/bin/env python3
"""G1/E7：把 02-待判断/待归类 下的旧 WPS AUTO 笔记分批移到归档区。

E7 硬化：判定复用 build_obsidian.plan_wps_moves()（纯函数、uid/no/seq 身份），
执行复用 apply_moves()（移动不删除、每批 40、幂等、写 .vault_moves.jsonl）。
先看 --dry-run 清单，再正式执行；重复运行不会重复搬。

用法：
    python scripts/g1_relocate_batch.py --dry-run   # 只看本批会动谁
    python scripts/g1_relocate_batch.py             # 默认每批 40 个
    python scripts/g1_relocate_batch.py --batch 30
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402  复用 plan/apply 单一口径


def main() -> int:
    ap = argparse.ArgumentParser(description="G1/E7 WPS 旧笔记分批迁移（移动不删除）")
    ap.add_argument("--batch", type=int, default=bo.DEFAULT_MOVE_BATCH)
    ap.add_argument("--dry-run", action="store_true", help="只列本批清单，不写盘")
    args = ap.parse_args()

    # 04 卷现有正主的身份键：新笔记 uid 优先，老笔记回退 no/seq。
    work_keys: set[str] = set()
    for p in bo.WORK.rglob("*.md"):
        try:
            work_keys |= bo.note_identity(
                p.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue

    moves, kept = bo.plan_wps_moves(work_keys)
    if args.dry_run:
        for m in moves[:args.batch]:
            print(f"[dry-run] {m['src']} -> {m['dst']} ({m['key']})")
        print(f"预览本批 {min(args.batch, len(moves))}｜候选 {len(moves)}"
              f"｜含手写保留 {len(kept)}")
        return 0

    moved, remaining = bo.apply_moves(
        moves, batch=args.batch, log_kind="wps_migrated")
    print(f"本批移动 {moved}｜剩余候选 {remaining}"
          f"｜含手写保留 {len(kept)}｜归档目录 "
          f"{bo.ARCHIVE / '工作资料迁移前旧文件'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
