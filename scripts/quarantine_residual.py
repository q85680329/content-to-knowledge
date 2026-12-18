#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""残留笔记整批隔离（2026-12-18 用户拍板「整体移出 vault」+「整批隔离」）。

背景
----
上一轮出清理清单时确认了两批残留：

1. **归档区** ``F:\\Obsidian仓库\\10-知识库\\98-已归档\\自动清理孤儿``
   174 篇 / 0.6MB。来源审计日志 ``config/state/.vault_moves.jsonl``
   （``duplicate_stale`` 524 + ``orphan`` 136）。实测分类：
   122 篇库内 note_path 指向收藏区活文件（旧版冗余）、
   31 篇正文在库内可重生成、21 篇仅摘要在库内可重生成、
   **不可再生 0 条**。
2. **generic-kb/** 563 篇 / 215.7MB（315 篇 generic-wechatfav 旧稿 +
   248 篇 generic-wps 残留旧稿）。实测：库内 ``items.note_path``
   指向 generic-kb 的条数 **0**；315 篇对应的库内条目
   （282 条 core/keep + 33 条 excluded/drop）note_path 全指向 vault
   或空，正文/摘要**全部在库内可再生**；248 篇 WPS 的库内 items 行
   已在 R238「整批清空 1056 条」时删除，纯残留旧稿。

铁律
----
- **移动非删除**：用 ``build_obsidian.apply_moves``（分批 / 幂等 /
  审计日志），出问题原样搬回来即可。
- **隔离目标绝不能落在 vault 内**：Obsidian 会索引 vault 根下全部 md
  （2026-12-17 的 1.9GB 备份目录教训：备份放进 vault 等于既渲染卡死
  又重复污染搜索）。vault 这批出到 ``F:\\_douyin-kb-quarantine\\``，
  同一块盘 rename 瞬时完成；generic-kb 这批出到项目内
  ``config/state/``，同一块盘。
- 默认 dry-run 只出清单，``--apply`` 才移动。
- 不碰库：不删 items 行、不改 note_path。剩下的 122 篇「旧版冗余」
  由 vault 侧重建链路自然接管。

用法
----
    python scripts/quarantine_residual.py                 # 只出清单
    python scripts/quarantine_residual.py --apply         # 真移动
    python scripts/quarantine_residual.py --verify        # 三方对账（只读）
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import build_obsidian as bo  # noqa: E402

VAULT = Path(r"F:\Obsidian仓库")
# 归档区在 vault 内 → 隔离目标必须出 vault（Obsidian 会索引 vault 全部 md）
ARCH_SRC = VAULT / "10-知识库" / "98-已归档" / "自动清理孤儿"
ARCH_QUAR = Path(r"F:\_douyin-kb-quarantine\residual-20261218\vault")

# generic-kb 在 D: 项目内 → 隔离目标放项目内 config/state（不在 vault 内）
GEN_SRC = ROOT / "generic-kb"
GEN_QUAR = ROOT / "config" / "state" / "quarantine-20261218" / "generic-kb"

MANIFEST = ROOT / "config" / "state" / "quarantine-20261218" / "manifest.json"
MOVE_LOG = ROOT / "config" / "state" / ".quarantine_residual_moves.jsonl"


def collect() -> dict:
    """只读出清单。两批分开列，便于分批移动与回滚。

    与历史清单**合并**而不是覆盖：分批移动时每跑一次 --apply 都会
    重新 collect()，已移走的文件不再出现在源目录里——若直接覆盖
    manifest，第一批（归档区 174 篇）的回滚依据就没了。审计日志
    MOVE_LOG 是追加的，但 manifest 才是给人看的清单，必须自己保累积。
    """
    arch_files = sorted(ARCH_SRC.glob("*.md")) if ARCH_SRC.exists() else []
    gen_files = sorted(GEN_SRC.glob("*.md")) if GEN_SRC.exists() else []
    cur = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "archive": {
            "src_dir": str(ARCH_SRC),
            "dst_dir": str(ARCH_QUAR),
            "files": [str(p) for p in arch_files],
            "bytes": sum(p.stat().st_size for p in arch_files),
        },
        "generic_kb": {
            "src_dir": str(GEN_SRC),
            "dst_dir": str(GEN_QUAR),
            "files": [str(p) for p in gen_files],
            "bytes": sum(p.stat().st_size for p in gen_files),
        },
    }
    if not MANIFEST.exists():
        cur["sizes"] = {}
    else:
        old = json.loads(MANIFEST.read_text(encoding="utf-8"))
        sizes = dict(old.get("sizes", {}))
        for tag in ("archive", "generic_kb"):
            seen = set(old.get(tag, {}).get("files", []))
            for f in cur[tag]["files"]:
                if f not in seen:
                    seen.add(f)
                    cur[tag]["files"].append(f)
                sizes.setdefault(f, Path(f).stat().st_size)
            # 去重保序：上面的 append 是往正在遍历的列表里追加，同一个 f
            # 可能被追加两次（源目录本轮的文件 + 旧 manifest 里的同一项）。
            # manifest 是回滚依据，重复项会让「清单条数 ≠ 实物条数」，
            # 对账时对不上。
            dedup: list[str] = []
            for f in cur[tag]["files"]:
                if f not in dedup:
                    dedup.append(f)
            cur[tag]["files"] = dedup
            cur[tag]["files"].sort()
        cur["sizes"] = sizes
        cur["merged_from"] = old.get("at", "")
    # 从审计日志回填**已移走**的条目：分批移动时源文件已不在源目录，
    # 只靠 collect() 永远看不到它们，manifest 会只剩最后一批。
    if MOVE_LOG.exists():
        for line in MOVE_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            src = rec.get("src", "")
            tag = ("archive" if rec.get("reason") == "quarantine_archive"
                   else "generic_kb")
            if src and src not in cur[tag]["files"]:
                cur[tag]["files"].append(src)
            dst = Path(rec.get("dst", ""))
            if src and dst.exists():
                cur["sizes"][src] = dst.stat().st_size
    for tag in ("archive", "generic_kb"):
        cur[tag]["files"].sort()
        cur[tag]["bytes"] = sum(cur["sizes"].get(f, 0) for f in cur[tag]["files"])
    return cur


def _moves(m: dict) -> list[dict]:
    """转成 apply_moves 的清单形状。归档区保留相对子目录，避免同名覆盖。"""
    out: list[dict] = []
    for src in m["archive"]["files"]:
        rel = Path(src).relative_to(ARCH_SRC)
        out.append({"src": src, "dst": str(ARCH_QUAR / rel),
                    "key": Path(src).stem, "reason": "quarantine_archive"})
    for src in m["generic_kb"]["files"]:
        out.append({"src": src, "dst": str(GEN_QUAR / Path(src).name),
                    "key": Path(src).stem, "reason": "quarantine_generic_kb"})
    return out


def verify() -> int:
    """三方对账：清单 / 源目录 / 隔离目录，全只读。"""
    if MANIFEST.exists():
        m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    else:
        m = collect()
    print("== 清单（manifest）==")
    for tag in ("archive", "generic_kb"):
        d = m[tag]
        print(f"  {tag:12s} {len(d['files']):5d} 篇  {d['bytes']/1048576:8.1f} MB")
    print()
    print("== 源目录（应为 0）==")
    for tag, src in (("archive", ARCH_SRC), ("generic_kb", GEN_SRC)):
        n = len(list(src.glob("*.md"))) if src.exists() else 0
        print(f"  {tag:12s} {n:5d} 篇")
    print()
    print("== 隔离目录 ==")
    for tag, dst in (("archive", ARCH_QUAR), ("generic_kb", GEN_QUAR)):
        fs = list(dst.rglob("*.md")) if dst.exists() else []
        print(f"  {tag:12s} {len(fs):5d} 篇  "
              f"{sum(p.stat().st_size for p in fs)/1048576:8.1f} MB")
    print()
    print("== 隔离目录是否落在 vault 内（必须为否）==")
    for tag, dst in (("archive", ARCH_QUAR), ("generic_kb", GEN_QUAR)):
        inside = str(dst).lower().startswith(str(VAULT).lower())
        print(f"  {tag:12s} in_vault={inside}  → {dst}")
    print()
    lines = sum(1 for _ in MOVE_LOG.open(encoding="utf-8")) if MOVE_LOG.exists() else 0
    print("审计日志行", lines)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="残留笔记整批隔离（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真移动文件")
    ap.add_argument("--verify", action="store_true", help="三方对账（只读）")
    ap.add_argument("--batch", type=int, default=200, help="每批移动上限（默认 200）")
    a = ap.parse_args()

    if a.verify:
        return verify()

    m = collect()
    for tag in ("archive", "generic_kb"):
        d = m[tag]
        print(f"{tag:12s} {len(d['files']):5d} 篇  {d['bytes']/1048576:8.1f} MB"
              f"  → {d['dst_dir']}")
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"清单 → {MANIFEST}")

    if not a.apply:
        print("--- dry-run：未移动任何文件 ---")
        return 0

    moves = _moves(m)
    moved, remaining = bo.apply_moves(moves, batch=a.batch,
                                      log_kind="quarantine_residual",
                                      log_path=MOVE_LOG)
    print(f"本批移动 {moved} / 清单 {len(moves)} / 仍待移 {remaining}")
    if remaining:
        print("  仍有未完成：再跑一次 --apply（幂等，已移的不占配额）")
    return 0 if remaining == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
