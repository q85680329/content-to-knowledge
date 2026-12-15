#!/usr/bin/env python
"""R210c（2026-12-15）：同步 items.note_path 到新 vault 镜像区。

库内 3444 条 note_path 还指向旧导出目录（douyin-kb / douyin-notes 等），
定版重建后真实位置在 F:\\Obsidian仓库\\10-知识库\\。口径：
- 扫 vault（01-收藏 / 02-待判断 / 98-已归档）所有 AUTO 笔记，
  建立「编号（frontmatter no）→ 绝对路径」映射；
- items 编号 = 槽位-seq，seq 与 items.seq 一一对应，按 no 尾部 seq 反查 uid；
- --apply 前自动备份 catalog.sqlite3。
不写映射外的条目（少数待归类/弃权条目本轮不进卷，note_path 保持旧值
不误导——它们本来就不在 vault 里）。
"""
from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402

NO_RE = re.compile(r'^no:\s*"(\d+-\d+)"', re.M)


def scan_vault_nos() -> dict[str, str]:
    """扫描 vault 三个区，返回 编号 → 文件绝对路径。"""
    mapping: dict[str, str] = {}
    dup: list[str] = []
    for base in (bo.COLLECT, bo.PENDING, bo.ARCHIVE):
        for p in base.rglob("*.md"):
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if bo.AUTO_BEGIN not in text:
                continue
            m = NO_RE.search(text)
            if not m:
                continue
            no = m.group(1)
            if no in mapping:
                dup.append(no)
                continue
            mapping[no] = str(p)
    if dup:
        print(f"[WARN] 重复编号 {len(dup)} 个（取首个）：{dup[:5]}")
    return mapping


def main() -> int:
    ap = argparse.ArgumentParser(description="同步 items.note_path 到 vault")
    ap.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    args = ap.parse_args()

    mapping = scan_vault_nos()
    print(f"vault 扫描到 {len(mapping)} 个编号")

    db = ROOT / "config" / "state" / "catalog.sqlite3"
    if args.apply:
        bak = db.with_name(f"catalog-pre-notepath-{datetime.now():%Y%m%d-%H%M%S}.bak")
        shutil.copy2(db, bak)
        print(f"已备份 {bak.name}")
        conn = sqlite3.connect(db)
    else:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)

    rows = conn.execute(
        "select uid, seq, coalesce(note_path,'') from items").fetchall()
    # 映射的 key 是 "NN-SSSS"，槽位前缀不确定，按尾部 seq 反查（seq 唯一）
    by_seq: dict[str, tuple[str, str]] = {}
    for no, path in mapping.items():
        by_seq[no.split("-", 1)[1]] = (no, path)

    new_conn = conn if args.apply else sqlite3.connect(
        f"file:{db}?mode=ro", uri=True)
    if args.apply:
        cur = conn.cursor()
    else:
        cur = None
    updated = skipped_no = skipped_same = 0
    for uid, seq, old in conn.execute(
            "select uid, seq, coalesce(note_path,'') from items").fetchall():
        hit = by_seq.get(f"{seq:04d}")
        if not hit:
            skipped_no += 1
            continue
        _no, path = hit
        if old == path:
            skipped_same += 1
            continue
        if cur is not None:
            cur.execute(
                "update items set note_path=? where uid=?", (path, uid))
        updated += 1
    if args.apply:
        conn.commit()
    conn.close()
    tag = "已更新" if args.apply else "dry-run 将更新"
    print(f"{tag} {updated} 条｜无映射 {skipped_no} 条｜已一致 {skipped_same} 条")
    if not args.apply:
        print("确认无误后加 --apply 落库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
