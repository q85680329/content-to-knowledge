#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WPS 报表桶整批清库（2026-12-18 用户拍板「整批清空 1056 条」）。

背景
----
用户在 WPS 端清理重复无用文档，要求知识库里这一批先清空，等 WPS 端
清完再把留下的文件重新导入。实测 1056 条 WPS 条目的正文 19.51 亿字符，
占全库 19.54 亿的 99.85%，是 4.37GB 库体积与 1.9GB vault 膨胀的根因。

铁律
----
- **不能软删**：ingest_generic._persist() 用 uid 查重，items 行只要还在，
  重新进库就会打印「该来源已入库，跳过」。要能重新进库必须真删 items 行。
- 执行前必须用 scripts/backup_guard.py --snapshot 打完整快照（回滚点）。
- 实物笔记**移动非删除**，复用 build_obsidian.apply_moves（分批 / 幂等 /
  审计日志）。隔离目标绝不能落在 vault 内——Obsidian 会索引 vault 根下
  全部 md（12-17 的 1.9GB 备份目录教训）。
- 默认 dry-run 只出清单，--apply 才写库 / 才移动。

用法
----
    python scripts/purge_wps_batch.py            # 只出清单
    python scripts/purge_wps_batch.py --apply    # 真删 + 真移
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import build_obsidian as bo  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
# vault 在 F:，generic-kb 在 D:。隔离根各自同盘，apply_moves 的 rename 才会瞬时完成。
VAULT = Path(r"F:\Obsidian仓库")
VAULT_QUAR = Path(r"F:\_douyin-kb-quarantine\wps-20261218\vault")
PROJ_QUAR = ROOT / "config" / "state" / "wps-purge-20261218"
GEN_QUAR = PROJ_QUAR / "generic-kb"
MANIFEST = PROJ_QUAR / "manifest.json"
MOVE_LOG = ROOT / "config" / "state" / ".wps_purge_moves.jsonl"

# 有 uid 列、须随 items 一并清掉的表。顺序无外来键约束，但先子表后主表更稳。
UID_TABLES = (
    "transcripts", "summaries", "summary_chunks", "summary_versions",
    "topic_entries", "human_decisions", "ima_items", "decision_reviews",
    "deadletter", "enrich_queue", "body_retry_queue",
)


def _ro():
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)


def collect() -> dict:
    """只读出清单：uid / 库内待删行 / vault 笔记 / generic-kb 笔记。"""
    conn = _ro()
    uids = [r[0] for r in conn.execute(
        "SELECT uid FROM items WHERE platform='wps' ORDER BY uid")]
    note_paths = [r[0] for r in conn.execute(
        "SELECT note_path FROM items WHERE platform='wps' "
        "AND coalesce(note_path,'')!='' ORDER BY uid")]
    counts = {}
    for t in (*UID_TABLES, "items"):
        counts[t] = conn.execute(
            f"SELECT count(*) FROM {t} WHERE uid IN "
            "(SELECT uid FROM items WHERE platform='wps')").fetchone()[0]
    conn.close()

    # frontmatter 由 build_note() 写成 `platform: wps`（workdoc_meta.is_wps_row
    # 以 uid 前缀 wps: 为唯一判据，两者同源）。只读前 1200 字足够覆盖头部。
    vault_notes = []
    for p in VAULT.rglob("*.md"):
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:1200]
        except OSError:
            continue
        if "platform: wps" in head:
            vault_notes.append(str(p))

    gen_notes = [p for p in note_paths if Path(p).exists()]
    return {
        "at": datetime.now().isoformat(timespec="seconds"),
        "uid_count": len(uids),
        "uids": uids,
        "db_counts": counts,
        "vault_notes": sorted(vault_notes),
        "vault_bytes": sum(Path(p).stat().st_size for p in vault_notes),
        "generic_kb_notes": sorted(gen_notes),
        "generic_kb_bytes": sum(Path(p).stat().st_size for p in gen_notes),
        "generic_kb_missing": [p for p in note_paths if not Path(p).exists()],
    }


def _moves(m: dict) -> list[dict]:
    """沿用 apply_moves 的清单形状；保留相对子目录避免同名覆盖。"""
    out = []
    for src in m["vault_notes"]:
        rel = Path(src).relative_to(VAULT)
        out.append({"src": src, "dst": str(VAULT_QUAR / rel),
                    "key": Path(src).stem, "reason": "wps_purge"})
    for src in m["generic_kb_notes"]:
        out.append({"src": src, "dst": str(GEN_QUAR / Path(src).name),
                    "key": Path(src).stem, "reason": "wps_purge"})
    return out


def purge_db(m: dict) -> dict:
    """单事务删除。先建临时 uid 表，再逐表删，最后删 items。"""
    conn = sqlite3.connect(DB, timeout=60)
    before = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TEMP TABLE _purge_uids(uid TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO _purge_uids(uid) VALUES(?)",
                         [(u,) for u in m["uids"]])
        for t in UID_TABLES:
            cur = conn.execute(
                f"DELETE FROM {t} WHERE uid IN (SELECT uid FROM _purge_uids)")
            before[t] = cur.rowcount
        cur = conn.execute(
            "DELETE FROM items WHERE uid IN (SELECT uid FROM _purge_uids)")
        before["items"] = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return before


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真删库 + 真移动笔记")
    ap.add_argument("--moves-only", action="store_true",
                    help="只按已落盘清单继续移动实物（幂等，不碰库）")
    ap.add_argument("--verify", action="store_true",
                    help="三方对账：库内 / 现码清单 / 卷实物，全只读")
    ap.add_argument("--batch", type=int, default=200,
                    help="每批移动上限（沿用 E7 分批，默认 200）")
    a = ap.parse_args()

    if a.verify:
        conn = _ro()
        print("== 库内 ==")
        print("items", conn.execute("SELECT count(*) FROM items").fetchone()[0])
        for r in conn.execute(
                "SELECT platform,count(*) FROM items GROUP BY 1 ORDER BY 2 DESC"):
            print(" ", r)
        for r in conn.execute(
                "SELECT decision_layer,decision_status,count(*) FROM items "
                "GROUP BY 1,2 ORDER BY 3 DESC"):
            print("  四态", r)
        print("WPS uid 残留：")
        for t in (*UID_TABLES, "items"):
            print(f"  {t:20s}", conn.execute(
                f"SELECT count(*) FROM {t} WHERE uid LIKE 'wps:%'").fetchone()[0])
        conn.close()
        print("库文件 GB", round(DB.stat().st_size / 1e9, 2))
        print()
        print("== 实物 ==")
        vault_notes = [p for p in VAULT.rglob("*.md")
                       if "platform: wps" in
                       p.read_text(encoding="utf-8", errors="ignore")[:1200]]
        print("vault 总 md", len(list(VAULT.rglob("*.md"))),
              "/ platform=wps", len(vault_notes))
        for name, root in (("vault 隔离", VAULT_QUAR), ("generic-kb 剩余", ROOT / "generic-kb"),
                           ("generic-kb 隔离", GEN_QUAR)):
            files = list(root.rglob("*.md")) if root.exists() else []
            print(name, len(files), "篇",
                  round(sum(p.stat().st_size for p in files) / 1048576, 1), "MB")
        lines = sum(1 for _ in MOVE_LOG.open(encoding="utf-8")) if MOVE_LOG.exists() else 0
        print("审计日志行", lines)
        return 0

    # 【清单续跑】库删完后 items.note_path 已不存在，重新 collect() 会把
    # generic-kb 待移清单读空，剩下的 md 永远移不走。分批移动必须从首次
    # 落盘的 manifest 续跑；apply_moves 自身按 src.exists() 幂等跳过已完成项。
    if a.moves_only:
        if not MANIFEST.exists():
            print(f"✗ 清单不存在：{MANIFEST}")
            return 2
        m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        moves = _moves(m)
        moved, remaining = bo.apply_moves(moves, batch=a.batch,
                                          log_kind="wps_purge", log_path=MOVE_LOG)
        print(f"实物隔离续跑：本批 {moved} / 清单 {len(moves)} / 仍待移 {remaining}")
        return 0 if remaining == 0 else 1

    m = collect()
    print(f"待删 WPS 条目 {m['uid_count']} 条")
    for t, n in m["db_counts"].items():
        print(f"  {t:22s} {n:6d} 行")
    print(f"vault WPS 笔记 {len(m['vault_notes'])} 篇 "
          f"({m['vault_bytes']/1048576:.1f} MB) → {VAULT_QUAR}")
    print(f"generic-kb 笔记 {len(m['generic_kb_notes'])} 篇 "
          f"({m['generic_kb_bytes']/1048576:.1f} MB) → {GEN_QUAR}")
    if m["generic_kb_missing"]:
        print(f"  note_path 指向但文件已不在：{len(m['generic_kb_missing'])} 个")

    # 清单始终落盘（dry-run 也写），供回滚与三方对账；这是审计文件不是临时脚本产物。
    PROJ_QUAR.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"清单 → {MANIFEST}")

    if not a.apply:
        print("--- dry-run：未删库、未移动任何文件 ---")
        return 0

    # 快照守卫：本轮回滚点必须存在，否则拒绝动手。
    snaps = sorted((ROOT / "config/state/backups").glob(
        "catalog-20261218-*-pre-wps-purge.sqlite3"))
    if not snaps:
        print("✗ 未找到本轮 pre-wps-purge 快照，拒绝执行（先跑 backup_guard.py --snapshot）")
        return 2
    print(f"回滚点：{snaps[-1].name} ({snaps[-1].stat().st_size/1048576:.1f} MB)")

    deleted = purge_db(m)
    print("库内已删：", json.dumps(deleted, ensure_ascii=False))
    if deleted["items"] != m["uid_count"]:
        print(f"✗ 删除条数不符：期望 {m['uid_count']}，实得 {deleted['items']}")
        return 3

    moves = _moves(m)
    moved, remaining = bo.apply_moves(moves, batch=a.batch,
                                      log_kind="wps_purge", log_path=MOVE_LOG)
    print(f"实物隔离：本批 {moved} / 清单 {len(moves)} / 仍待移 {remaining}")
    if remaining:
        print("  仍有未完成：再跑一次 --apply 即可（幂等，不重复删库数据）")
    conn = _ro()
    left = conn.execute(
        "SELECT count(*) FROM items WHERE platform='wps'").fetchone()[0]
    total = conn.execute("SELECT count(*) FROM items").fetchone()[0]
    conn.close()
    print(f"复核：platform='wps' 剩余 {left} 条，items 总量 {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
