#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R243 清理：旧导出备份（ima-export.bak*）与试点数据（pilot30）移出项目（2026-12-18）。

背景
----
R242 审计报「archive/ 393MB + pilot30/ 525MB + ima-export.bak* 42MB」。R243 复核后
拆成两档处理：

- **ima-export.bak\*（4 个，42MB）** —— 12-08/12-09 的旧投递卷导出备份。
  当前 ``ima-export/`` 顶层是活产物、已重建，这些是历史快照 → **移出**。
- **pilot30/（525MB，含音频）** —— 12-03 的 30 条试点数据。
  实测 **30/30 条按 aweme_id 全部还在库里**（内容有效，只是试点期的旧稿与音频）
  → **移出**，内容不会丢。
- **archive/（393MB）** —— 是**有意的回滚点**（R230/R234 等），**本脚本不动它**，
  等有更新的正式备份后再瘦身。

安全边界
--------
- **移动非删除**：全部移到项目内隔离区，可原路搬回。
- **不碰 archive/**：它是有意保留的回滚点。
- **默认 dry-run**：``--apply`` 才移动；``--verify`` 对账。
- **落地前先校验**：pilot30 的 30 条必须全部能在库里找到（``native_id`` 匹配），
  否则中止——避免把库里没有的独有内容当垃圾清掉。

用法
----
    python scripts/quarantine_old_exports.py
    python scripts/quarantine_old_exports.py --apply
    python scripts/quarantine_old_exports.py --verify
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEST = ROOT / "config" / "state" / "quarantine-20261218" / "old-exports"
MANIFEST = ROOT / "config" / "state" / "quarantine-20261218" / "old-exports-manifest.json"
DB = ROOT / "config" / "state" / "catalog.sqlite3"


def collect() -> list[dict]:
    """收集要移走的文件（只读）。"""
    out: list[dict] = []

    # 1) ima-export.bak* 目录
    for d in sorted(ROOT.glob("ima-export.bak*")):
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if p.is_file():
                out.append({
                    "src": str(p),
                    "dst": str(DEST / d.name / p.relative_to(d)),
                    "key": p.stem[:24],
                    "reason": f"旧投递卷导出备份（{d.name}，12-08/12-09），当前产物已重建",
                    "bytes": p.stat().st_size,
                })

    # 2) pilot30 目录
    pilot = ROOT / "pilot30"
    if pilot.is_dir():
        for p in sorted(pilot.rglob("*")):
            if p.is_file():
                out.append({
                    "src": str(p),
                    "dst": str(DEST / "pilot30" / p.relative_to(pilot)),
                    "key": p.stem[:24],
                    "reason": "12-03 试点数据（30 条内容已全部在库，移出仅去音频与旧稿）",
                    "bytes": p.stat().st_size,
                })
    return out


def check_pilot_in_db() -> tuple[int, int]:
    """pilot30 的 30 条是否都还在库里。返回 (命中, 总数)。"""
    picked = ROOT / "pilot30" / "picked.json"
    if not picked.exists():
        return (0, 0)
    try:
        data = json.loads(picked.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return (0, 0)
    aw = [str(it.get("aweme_id")) for it in data if isinstance(it, dict)]
    if not aw:
        return (0, 0)
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        q = ",".join("?" * len(aw))
        hit = conn.execute(
            f"select count(*) from items where native_id in ({q})", aw
        ).fetchone()[0]
    finally:
        conn.close()
    return (hit, len(aw))


def load_manifest() -> dict:
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_manifest(batch: list[dict]) -> None:
    man = load_manifest()
    known = {e.get("src") for e in man.get("items", [])}
    merged = list(man.get("items", []))
    added = 0
    for item in batch:
        if item["src"] in known:
            continue
        known.add(item["src"])
        merged.append(item)
        added += 1
    man = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "dir": str(DEST),
        "count": len(merged),
        "bytes": sum(e.get("bytes", 0) for e in merged),
        "items": merged,
        "note": "archive/ 未动——它是有意保留的回滚点，等有更新的正式备份后再瘦身",
    }
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[manifest] 追加 {added} 条，累计 {len(merged)} 条 → {MANIFEST}")


def verify() -> int:
    dest_n = len([p for p in DEST.rglob("*") if p.is_file()]) if DEST.exists() else 0
    man_n = len(load_manifest().get("items", []))
    left_bak = sum(len(list(d.rglob("*"))) for d in ROOT.glob("ima-export.bak*") if d.is_dir())
    left_bak_files = sum(
        1 for d in ROOT.glob("ima-export.bak*") if d.is_dir()
        for p in d.rglob("*") if p.is_file()
    )
    left_pilot = sum(1 for p in (ROOT / "pilot30").rglob("*") if p.is_file()) \
        if (ROOT / "pilot30").exists() else 0
    print("== 三方对账 ==")
    print(f"  项目内 ima-export.bak* 剩余文件 : {left_bak_files}")
    print(f"  项目内 pilot30 剩余文件         : {left_pilot}")
    print(f"  隔离区 old-exports 文件数        : {dest_n}")
    print(f"  manifest 记录条数                : {man_n}")
    ok = dest_n == man_n and left_bak_files == 0 and left_pilot == 0
    print("  结论:", "一致 ✓" if ok else "不一致 ✗")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="旧导出备份与试点数据移出")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()

    if args.verify:
        return verify()

    hit, total = check_pilot_in_db()
    print("== 前置校验：pilot30 内容是否还在库 ==")
    if total:
        print(f"  按 aweme_id 匹配 native_id：{hit}/{total}")
        if hit != total:
            print("⚠ 中止：pilot30 有内容不在库里，不能当试点垃圾清掉。")
            return 2
        print("  → 全部在库，移出不会丢内容 ✓")
    else:
        print("  （无 picked.json，跳过校验）")

    items = collect()
    print()
    print("== 待移出清单 ==")
    by_src = {}
    for it in items:
        top = Path(it["src"]).relative_to(ROOT).parts[0]
        by_src[top] = by_src.get(top, 0) + it["bytes"]
    for top, size in sorted(by_src.items()):
        print(f"  {top:28s} {size / 1024 / 1024:8.1f} MB")
    print(f"  合计 {len(items)} 个文件，{sum(i['bytes'] for i in items) / 1024 / 1024:.1f} MB")
    print(f"  隔离目标：{DEST}（项目内，vault 外）")
    print("  ⚠ archive/ 不在清单里——它是有意保留的回滚点，本轮不动")
    if not args.apply:
        print("\n这是 dry-run。确认后加 --apply 才移动。")
        return 0

    DEST.mkdir(parents=True, exist_ok=True)
    moved = failed = 0
    done: list[dict] = []
    for it in items:
        src, dst = Path(it["src"]), Path(it["dst"])
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst = dst.with_name(f"{dst.stem}-{it['key']}{dst.suffix}")
            it["dst"] = str(dst)
        try:
            shutil.move(str(src), str(dst))
            moved += 1
            done.append(it)
        except OSError as exc:
            print(f"  失败：{src.name} → {exc}")
            failed += 1
    print(f"\n移动完成：{moved} 个文件成功，{failed} 个失败")
    save_manifest(done)
    return verify()


if __name__ == "__main__":
    raise SystemExit(main())
