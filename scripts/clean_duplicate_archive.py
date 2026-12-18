#!/usr/bin/env python3
"""P1 补：清空「98-已归档/自动清理孤儿」区的重复残留。

背景：P1 把 486 条重复残留（旧位置的 WPS/收藏笔记，1.6GB）搬进了归档区
（移动不删除，可逆）。但这些文件的正主已在 04-工作资料 / 01-收藏 存在且
是新版（含外链、含新摘要），归档区这份是**旧版副本**——留着只是占空间。

安全前置（2026-12-17 逐条验证过）：
  - 486 条**全部**在 vault 里有正主（身份键 uid/no/seq 命中）；
  - 库内条目未丢（uid 全部仍在 items 表）；
  - 无用户手写内容（手写的一律被跳过、不在清单里）；
  - 归档区是 PROTECTED_DIRS 成员，删空后会被 ensure_vault_layout 重建空目录。

用法：
    python scripts/clean_duplicate_archive.py --dry-run   # 只出清单
    python scripts/clean_duplicate_archive.py --apply      # 真删
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
UID_RE = re.compile(r'^uid:\s*"([^"]+)"', re.M)
HAND_RE = re.compile(re.escape(bo.USER_BEGIN) + r"(.*?)" + re.escape(bo.USER_END),
                     re.S)


def _owners() -> set[str]:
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


def plan() -> list[dict]:
    """归档区里「有正主 + 无手写 + 库内条目仍在」的文件 → 可删清单。"""
    arch = bo.ARCHIVE / "自动清理孤儿"
    if not arch.exists():
        return []
    owners = _owners()
    owner_keys: set[str] = set()
    for op in owners:
        try:
            with open(op, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(2000)
        except OSError:
            continue
        owner_keys |= bo.note_identity(head)

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    live_uids = {r[0] for r in conn.execute("select uid from items")}
    conn.close()

    out: list[dict] = []
    for p in sorted(arch.glob("*.md")):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        m = HAND_RE.search(text)
        if m and m.group(1).strip() != bo.USER_DEFAULT.strip():
            continue                     # 有手写 → 不删
        keys = bo.note_identity(text)
        if not (keys & owner_keys):
            continue                     # 找不到正主 → 不删
        mu = UID_RE.search(text)
        if mu and mu.group(1) not in live_uids:
            continue                     # 库内条目已不在 → 不删
        out.append({"path": str(p), "name": p.name,
                    "bytes": p.stat().st_size,
                    "mtime": time.strftime("%Y-%m-%d %H:%M",
                                           time.localtime(p.stat().st_mtime)),
                    "uid": mu.group(1) if mu else ""})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="清空归档区的重复残留")
    ap.add_argument("--apply", action="store_true", help="真删（默认 dry-run）")
    args = ap.parse_args()

    items = plan()
    total = sum(i["bytes"] for i in items)
    print(f"可删 {len(items)} 项，释放 {total/1048576:.0f} MB")
    for i in items[:8]:
        print(f"  {i['bytes']/1048576:>8.1f}MB  {i['name']}")
    if len(items) > 8:
        print(f"  … 另有 {len(items)-8} 项")

    ts = time.strftime("%Y%m%d-%H%M")
    man = ROOT / "config" / "state" / f"dup-archive-manifest-{ts}.jsonl"
    man.write_text("\n".join(json.dumps(i, ensure_ascii=False) for i in items),
                   encoding="utf-8")
    print(f"清单: {man}")

    if not args.apply:
        print("[DRY-RUN] 未删除。加 --apply 执行。")
        return 0

    ok = failed = 0
    lines = []
    for i in items:
        try:
            os.unlink(i["path"])
            ok += 1
            lines.append(json.dumps({**i, "deleted": True}, ensure_ascii=False))
        except OSError as e:
            failed += 1
            lines.append(json.dumps({**i, "deleted": False, "error": str(e)},
                                    ensure_ascii=False))
    log = ROOT / "config" / "state" / f"dup-archive-done-{ts}.jsonl"
    log.write_text("\n".join(lines), encoding="utf-8")
    print(f"已删除 {ok} 项，失败 {failed} 项；日志 {log}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
