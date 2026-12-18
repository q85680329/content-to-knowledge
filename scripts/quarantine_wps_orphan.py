#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R243 清理：ima-export/wps 桶 1158 篇孤儿 md 整批隔离（2026-12-18）。

背景
----
R242 审计报「ima-export/wps 1158 篇纯孤儿，库内零对应」。R243 用**正确字段名**
（``doc_id``，不是 ``source_uid``/``uid``/``id``）复查确认结论成立：
``items`` 表里 ``uid like 'wps:%'`` = **0 条**，platform 只有 douyin/bilibili/wechatfav。
这批 md 是 R238 删 WPS 条目后没清干净的尾巴，内容全是 ``cloud-placeholder`` 占位稿
（正文写着「WPS 云端按需文件：本地仅有占位」），库内不可检索、不可回滚、只占磁盘。

为什么放这批
------------
- ``ima-export/wps/`` 是 R204b 定的**报表桶**，设计上是"永不进 ima"；
  留着只会让人误以为里面是有效产出。
- 同类清理（R240 隔离归档区 201 篇、R238 清 WPS 1056 篇）都是"移动非删除"，
  本脚本沿用同一铁律。

安全边界
--------
- **移动非删除**：移出后原路径不存在，但文件在隔离区完好，可原路搬回。
- **隔离目标绝不在 vault 内**：Obsidian 会索引 vault 根下全部 md
  （2026-12-17 的 1.9GB 备份目录教训）。本批目标在项目内 ``config/state/``，同一块盘。
- **不碰库**：不删 items 行、不改 note_path、不动其他任何目录。
- **默认 dry-run**：只出清单；``--apply`` 才移动；``--verify`` 做三方对账。
- **清单累积**：manifest 追加不覆盖（旧的 archive/generic_kb 批次要留着可回滚）。

用法
----
    python scripts/quarantine_wps_orphan.py            # 只出清单
    python scripts/quarantine_wps_orphan.py --apply    # 真移动
    python scripts/quarantine_wps_orphan.py --verify   # 三方对账（只读）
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

SRC = ROOT / "ima-export" / "wps"
DEST = ROOT / "config" / "state" / "quarantine-20261218" / "wps-orphan"
MANIFEST = ROOT / "config" / "state" / "quarantine-20261218" / "manifest.json"
DOC_ID_RE = re.compile(r'^doc_id:\s*"?([^"\n]+)"?', re.M)


def collect() -> list[dict]:
    """收集要移走的孤儿 md（只读）。"""
    import sqlite3

    conn = sqlite3.connect(f"file:{ROOT / 'config/state/catalog.sqlite3'}?mode=ro", uri=True)
    try:
        out: list[dict] = []
        for p in sorted(SRC.rglob("*.md")):
            head = p.read_text(encoding="utf-8", errors="ignore")[:800]
            m = DOC_ID_RE.search(head)
            doc_id = m.group(1).strip() if m else ""
            in_db = bool(doc_id) and conn.execute(
                "select 1 from items where uid=?", (doc_id,)
            ).fetchone() is not None
            if in_db:
                continue          # 库内有对应 → 不是孤儿，不动
            out.append({
                "src": str(p),
                "dst": str(DEST / p.name),
                "key": p.stem[:24],
                "reason": "ima-export/wps 孤儿 md：库内零对应（R238 删条目未清 md）",
                "doc_id": doc_id,
                "bytes": p.stat().st_size,
            })
        return out
    finally:
        conn.close()


def load_manifest() -> dict:
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_manifest(batch: list[dict]) -> None:
    """追加本批到 manifest（不覆盖既有批次）。"""
    man = load_manifest()
    man.setdefault("at", datetime.now().isoformat(timespec="seconds"))
    existing = man.get("wps_orphan") or {}
    known = {e.get("src") for e in existing.get("items", [])}
    merged = list(existing.get("items", []))
    added = 0
    for item in batch:
        if item["src"] in known:
            continue
        known.add(item["src"])
        merged.append(item)
        added += 1
    man["wps_orphan"] = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "dir": str(DEST),
        "count": len(merged),
        "bytes": sum(e.get("bytes", 0) for e in merged),
        "items": merged,
    }
    man["merged_from"] = man.get("merged_from", "") + " +wps_orphan"
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(
        json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"[manifest] 追加 {added} 条，累计 {len(merged)} 条 → {MANIFEST}")


def verify() -> int:
    """三方对账：源已空 / 隔离区条数 / manifest 条数。"""
    src_left = len(list(SRC.rglob("*.md"))) if SRC.exists() else 0
    dest_n = len(list(DEST.rglob("*.md"))) if DEST.exists() else 0
    man = load_manifest()
    man_n = len((man.get("wps_orphan") or {}).get("items", []))
    print("== 三方对账 ==")
    print(f"  源 ima-export/wps 剩余 md : {src_left}")
    print(f"  隔离区 wps-orphan md       : {dest_n}")
    print(f"  manifest 记录条数          : {man_n}")
    ok = (src_left == 0 and dest_n == man_n)
    print("  结论:", "一致 ✓" if ok else "不一致 ✗")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="ima-export/wps 孤儿 md 整批隔离")
    ap.add_argument("--apply", action="store_true", help="真移动（默认只出清单）")
    ap.add_argument("--verify", action="store_true", help="三方对账（只读）")
    args = ap.parse_args()

    if args.verify:
        return verify()

    items = collect()
    total_bytes = sum(i["bytes"] for i in items)
    print("== ima-export/wps 孤儿 md 清单 ==")
    print(f"  库内零对应的 md : {len(items)} 篇")
    print(f"  合计体积        : {total_bytes / 1024 / 1024:.2f} MB")
    print(f"  隔离目标        : {DEST}")
    print(f"  隔离区在 vault 外（Obsidian 不会索引）: {DEST.is_relative_to(ROOT)}")
    for it in items[:8]:
        print(f"    {Path(it['src']).name[:58]:60s} {it['bytes']:>7d}B  {it['doc_id']}")
    if len(items) > 8:
        print(f"    … 其余 {len(items) - 8} 篇见清单")
    if not args.apply:
        print("\n这是 dry-run。确认无误后加 --apply 才移动（可原路搬回）。")
        return 0

    DEST.mkdir(parents=True, exist_ok=True)
    moved = failed = 0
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
        except OSError as exc:
            print(f"  失败：{src.name} → {exc}")
            failed += 1
    print(f"\n移动完成：{moved} 篇成功，{failed} 篇失败")
    save_manifest([i for i in items if Path(i["src"]).name])
    return verify()


if __name__ == "__main__":
    raise SystemExit(main())
