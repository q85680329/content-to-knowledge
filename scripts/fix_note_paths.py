#!/usr/bin/env python
"""批次 5（R245）：修复 62 条陈旧 items.note_path 指针。

【事实核查 2026-12-18】R243 原建议是「44 条 drop 清指针 + 17 条进卷条目重建回填」。
实测更正为 62 条 = 44 drop + **18** 进卷（core/keep 12 + asset/keep 6）：
- 18 条进卷条目的 md **没丢**，全部在 vault `01-收藏/` 领域卷，只是 note_path
  还指向 R240 隔离前的旧槽位（`02-待判断/待复核`、`02-待判断/弃权待判断`）。
  ⇒ **不需要重建 md**（重建会重复笔记、且 uid 会漂移），按 **uid** 回填现路径即可。
  禁错清单 §3.4：vault 笔记与库对账唯一可靠键是 `uid`，**不许用标题/no/seq 匹配**。
- 44 条 drop 的 md 不在 vault 里（已排除），指针指向不存在的旧文件 → 清空为 ''，
  渲染层本来就取不到 desc，清空后语义更诚实。

【安全边界】
- 默认 dry-run；`--apply` 前必须有 `pre-r245-notepath` 标签的备份，否则拒绝写库。
- 只改 `items.note_path` 一个字段：不动四态、不动摘要、不动 transcripts、不挪笔记。
- 备份走 `core.store.backup_database`（WAL 安全），不用 shutil.copy2。
- 回填目标必须同时满足：① 文件存在；② frontmatter 的 uid == 条目 uid；③ 在 vault 真身内。
  三者缺一就跳过并计数，宁可不改也不写错路径。

用法：
    python scripts/fix_note_paths.py                 # dry-run 出清单
    python scripts/fix_note_paths.py --backup        # 打备份（WAL 安全）
    python scripts/fix_note_paths.py --apply         # 写库（须已有备份）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import catalog as cat  # noqa: E402
from core import store  # noqa: E402
import build_obsidian as bo  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_TAG = "pre-r245-notepath"


def collect(conn: sqlite3.Connection, vault: Path) -> tuple[list[dict], list[dict], dict]:
    """返回 (进卷回填清单, drop 清空清单, 统计)。纯函数语义，不写库。"""
    rows = conn.execute(
        "select uid, note_path, decision_layer, decision_status, title "
        "from items where note_path != ''"
    ).fetchall()
    stale = [r for r in rows if not Path(r["note_path"]).exists()]
    stats = {
        "items_total": conn.execute("select count(*) from items").fetchone()[0],
        "note_path_nonempty": len(rows),
        "stale_total": len(stale),
    }

    # 按 uid 建 vault 索引（唯一可靠键，禁错清单 §3.4）
    #
    # R293 修：**同 uid 冲突时正主优先**。原来是无条件「取最后一个」，
    # 而 vault.rglob 遍历整个 vault（含 98-已归档/ 自动清理孤儿/ 的旧位置
    # 副本、98-已归档/离库存档/），归档副本会把收藏区正主覆盖掉 →
    # 回填把 note_path 指到归档副本上。R293 结构迁移一次产生 139 个旧
    # 副本，把这个既有缺陷放大成 23 条 note_path 会写错。
    #
    # 正主判据 = 文件在收藏区或工作资料区（bo 的产出位置常量），
    # 副本只作兜底（正主确实缺失时才用）。
    uidmap: dict[str, Path] = {}
    backup_map: dict[str, Path] = {}
    for p in vault.rglob("*.md"):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if bo.AUTO_BEGIN not in text:
            continue
        meta = cat.parse_frontmatter(text)
        u = str(meta.get("uid", "") or "").strip()
        if not u:
            continue
        try:
            in_collect = bo.COLLECT in p.parents
        except Exception:                   # noqa: BLE001 - 判不成就当副本
            in_collect = False
        if in_collect:
            uidmap[u] = p          # 正主：直接占位（后来者覆盖也仍是正主区）
        else:
            backup_map.setdefault(u, p)   # 副本：只作兜底，先到先得
    for u, p in backup_map.items():
        uidmap.setdefault(u, p)

    refill: list[dict] = []
    clear: list[dict] = []
    for r in stale:
        in_volume = (r["decision_layer"], r["decision_status"]) in (
            ("core", "keep"), ("review", "hold"), ("asset", "keep"))
        if not in_volume:
            clear.append(dict(r))
            continue
        p = uidmap.get(r["uid"])
        if p is None or not p.is_file():
            stats.setdefault("refill_no_target", []).append(r["uid"])
            continue
        refill.append({"uid": r["uid"], "old": r["note_path"],
                       "new": str(p), "title": r["title"],
                       "layer": f"{r['decision_layer']}/{r['decision_status']}"})
    stats["refill"] = len(refill)
    stats["clear_drop"] = len(clear)
    stats["vault_uid_index"] = len(uidmap)
    return refill, clear, stats


def main() -> int:
    ap = argparse.ArgumentParser(description="修复陈旧 note_path（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真写库（须已有备份）")
    ap.add_argument("--backup", action="store_true", help="打一份 WAL 安全备份")
    args = ap.parse_args()

    cfg = store.load_config() if hasattr(store, "load_config") else None
    import json
    cfg = cfg or json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    vault = Path(cfg["inputs"]["vault"])
    if not vault.is_dir():
        print(f"错误：vault 真身不存在 {vault}", file=sys.stderr)
        return 2

    if args.backup:
        target = DB.parent / f"catalog-{BACKUP_TAG}-{__import__('datetime').datetime.now():%Y%m%d-%H%M%S}.sqlite3"
        store.backup_database(DB, target)
        print(f"备份完成：{target.name}（WAL 安全）")
        return 0

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    refill, clear, stats = collect(conn, vault)
    conn.close()

    print(f"库条目 {stats['items_total']}｜note_path 非空 {stats['note_path_nonempty']}｜"
          f"失效 {stats['stale_total']}｜vault uid 索引 {stats['vault_uid_index']}")
    print(f"进卷回填 {stats['refill']} 条｜drop 清空 {stats['clear_drop']} 条")
    if stats.get("refill_no_target"):
        print(f"⚠️ 进卷条目在 vault 找不到对应 uid：{len(stats['refill_no_target'])} 条 "
              f"（{stats['refill_no_target'][:5]}）——**跳过不改**")
    print("--- 进卷回填清单 ---")
    for r in refill:
        print(f"  {r['uid']} [{r['layer']}] {Path(r['old']).parts[-2:]}")
        print(f"      -> {r['new']}")
    print(f"--- drop 清空 {len(clear)} 条（标题样例）---")
    for r in clear[:6]:
        print(f"  {r['uid']} | {r['title'][:36]}")
    if len(clear) > 6:
        print(f"  ... 其余 {len(clear) - 6} 条")

    if not args.apply:
        print("\n[dry-run] 未写库。确认清单后：先 --backup，再 --apply")
        return 0

    # 写库前强制校验备份存在（防漏备份）
    backups = sorted(DB.parent.glob(f"catalog-{BACKUP_TAG}-*.sqlite3"))
    if not backups:
        print(f"错误：没有 {BACKUP_TAG} 标签的备份，拒绝写库。先跑 --backup", file=sys.stderr)
        return 2
    print(f"使用备份：{backups[-1].name}")

    conn = sqlite3.connect(DB)
    try:
        for r in refill:
            cur = conn.execute("update items set note_path=? where uid=? and note_path=?",
                               (r["new"], r["uid"], r["old"]))
            if cur.rowcount != 1:
                raise RuntimeError(f"回填失败/并发改动：{r['uid']} rowcount={cur.rowcount}")
        for r in clear:
            cur = conn.execute("update items set note_path='' where uid=? and note_path=?",
                               (r["uid"], r["note_path"]))
            if cur.rowcount != 1:
                raise RuntimeError(f"清空失败/并发改动：{r['uid']} rowcount={cur.rowcount}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 三方对账：库 / 现码重算 / vault 实物
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    still = conn.execute(
        "select uid, note_path, decision_layer, decision_status from items where note_path!=''"
    ).fetchall()
    bad = [r for r in still if not Path(r["note_path"]).exists()]
    inv = [r for r in bad if (r["decision_layer"], r["decision_status"]) in (
        ("core", "keep"), ("review", "hold"), ("asset", "keep"))]
    print(f"写库后对账：note_path 失效 {len(bad)}（应 0）｜其中进卷 {len(inv)}（应 0）")
    print("四态分布", dict(Counter(
        f"{r['decision_layer']}/{r['decision_status']}" for r in conn.execute(
            "select decision_layer, decision_status from items"))))
    conn.close()
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
