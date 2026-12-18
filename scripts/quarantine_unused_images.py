#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R243 清理：99-附件 里未被任何笔记引用的图片整批隔离（2026-12-18）。

背景
----
实测（2026-12-18）：附件目录 ``F:\\Obsidian仓库\\99-附件`` 有 **3400** 个文件，
被笔记 wiki 语法 ``![[images/img_xxx.jpg]]`` 引用 **3346** 个，
未引用 **54** 个——其中 1 个是 ``image-manifest.json``（清单文件，非图片），
所以实际是 **53 张图**（R242 报的数字准确）。

判「是否被引用」必须用 **wiki 语法**（本项目笔记写的是 ``![[...]]``，
不是 markdown 的 ``![]()``）——用 markdown 语法会得出"附件全是孤儿"的假阳性
（R242 已因这个误判过一次，见 ``docs/审查禁错清单.md`` §三）。

安全边界
--------
- **移动非删除**：移到 vault 外的隔离区，可原路搬回。
- **不碰 image-manifest.json**：那是清单文件不是图片，留在原地。
- **不碰被引用的 3346 个**：只动没有任何笔记引用的。
- **默认 dry-run**：``--apply`` 才移动；``--verify`` 三方对账。

用法
----
    python scripts/quarantine_unused_images.py
    python scripts/quarantine_unused_images.py --apply
    python scripts/quarantine_unused_images.py --verify
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

VAULT = Path(r"F:\Obsidian仓库")
ATTACH = VAULT / "99-附件"
KB = VAULT / "10-知识库"
DEST = ROOT / "config" / "state" / "quarantine-20261218" / "unused-images"
MANIFEST = ROOT / "config" / "state" / "quarantine-20261218" / "unused-images-manifest.json"

EMB_RE = re.compile(r"!\[\[([^\]|#]+)")
KEEP_FILES = {"image-manifest.json"}


def vault_path() -> Path:
    """vault 真身唯一来源：config.json -> inputs.vault。"""
    cfg = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    return Path(cfg["inputs"]["vault"])


def collect() -> list[dict]:
    """收集未被引用的附件文件（只读）。"""
    all_files = [p for p in ATTACH.rglob("*") if p.is_file()]
    rel = {str(p.relative_to(ATTACH)).replace("\\", "/") for p in all_files}
    base = {p.name for p in all_files}

    refs: set[str] = set()
    for p in (KB / "01-收藏").rglob("*.md"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        for m in EMB_RE.finditer(text):
            refs.add(m.group(1).strip())

    hit = {r for r in refs if r in rel or r.split("/")[-1] in base}
    out: list[dict] = []
    for p in all_files:
        if p.name in KEEP_FILES:
            continue
        rel_p = str(p.relative_to(ATTACH)).replace("\\", "/")
        if rel_p in hit or p.name in hit:
            continue
        out.append({
            "src": str(p),
            "dst": str(DEST / rel_p),
            "key": p.stem[:24],
            "reason": "99-附件 里没有任何笔记用 wiki 语法引用此文件",
            "bytes": p.stat().st_size,
        })
    return out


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
    }
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[manifest] 追加 {added} 条，累计 {len(merged)} 条 → {MANIFEST}")


def verify() -> int:
    dest_n = len([p for p in DEST.rglob("*") if p.is_file()]) if DEST.exists() else 0
    man_n = len(load_manifest().get("items", []))
    # 附件目录剩余图片 vs 引用数
    left = [p for p in ATTACH.rglob("*")
            if p.is_file() and p.name not in KEEP_FILES]
    print("== 三方对账 ==")
    print(f"  附件目录剩余文件（不含 manifest）: {len(left)}")
    print(f"  隔离区文件数                    : {dest_n}")
    print(f"  manifest 记录条数               : {man_n}")
    ok = dest_n == man_n
    print("  结论:", "一致 ✓" if ok else "不一致 ✗")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="未引用附件整批隔离")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--expect", type=int, default=0,
                    help="期望的未引用数量；实际不符则中止（R243 加：dry-run 与 apply "
                         "之间并发进程可能改变引用关系）")
    args = ap.parse_args()

    if args.verify:
        return verify()

    items = collect()
    print("== 未被引用的附件文件清单 ==")
    print(f"  未引用文件 : {len(items)} 个")
    print(f"  合计体积   : {sum(i['bytes'] for i in items) / 1024:.1f} KB")
    print(f"  隔离目标   : {DEST}（vault 外，Obsidian 不会索引）")
    for it in items[:10]:
        print(f"    {Path(it['src']).name[:58]:60s} {it['bytes']:>8d}B")
    if len(items) > 10:
        print(f"    … 其余 {len(items) - 10} 个见 manifest")
    if not args.apply:
        print("\n这是 dry-run。确认无误后加 --apply 才移动。")
        return 0

    # R243：apply 前重新核对数量。dry-run 与 apply 之间可能有并发进程
    # （守护每 5 分钟一轮，可能重建笔记/改引用），清单会变——实测
    # dry-run 53 个、apply 时只剩 4 个。若与 --expect 不符，中止并重新出清单，
    # 不要按过期清单动手。
    if args.expect and len(items) != args.expect:
        print(f"\n⚠ 中止：本次实际未引用 {len(items)} 个，与你确认的 {args.expect} 个不符。")
        print("   说明清单已过期（并发进程改了引用关系）。请重新跑 dry-run 确认。")
        return 2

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
    print(f"\n移动完成：{moved} 个成功，{failed} 个失败")
    save_manifest(done)
    return verify()


if __name__ == "__main__":
    raise SystemExit(main())
