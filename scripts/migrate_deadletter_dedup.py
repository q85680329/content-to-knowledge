"""R264：死信去重存量迁移。

配合 ``core/store.py::add_deadletter`` 的去重口径变更（同 uid+kind 恒定 ≤1 行）
把存量重复行合并为一行，并给「正文非必需」的条目消解开放死信。

迁移原则（禁错清单 §2/§3 的纪律）：
- **先 dry-run**，默认不写库。
- 写库前强制备份（SQLite backup API，见 ``backup_db()``）。
- 合并保留**最早**的 id（保住原始检出时间线），把后续行的 detected_at
  合并进 detail 的历史段，status/resolved_at/resolution 取**最新**那次
  的结论 —— 不能把「已消解」的历史行改回 open。
- 逐条报告影响面，不静默改动。

用法：
    python scripts/migrate_deadletter_dedup.py            # dry-run
    python scripts/migrate_deadletter_dedup.py --apply    # 备份后执行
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

from core import store  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_DIR = ROOT / "config" / "state" / "backups"


def backup_db() -> Path:
    """备份生产库（含 WAL 一致性快照）。

    【R264 2026-12-19】本地备份实现已删除，改用 core.store.backup_database
    —— 项目既有的单一真相源（7 个调用点都在用），比本地副本更完善
    （会把快照设成 journal_mode=delete，不留 -wal/-shm 侧车）。
    此前本文件与 scripts/mark_insufficient.py 各写一份同样的 backup API
    样板，只差文件名标签——重复实现。
    """
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    dst = BACKUP_DIR / f"catalog-{stamp}-pre-r264-deadletter-dedup.sqlite3"
    store.backup_database(DB, dst)
    return dst


def scan(conn) -> dict:
    """找出需要合并的重复组 + 需要消解的开放死信。"""
    dup_groups: list[dict] = []
    rows = conn.execute(
        "select uid, kind, count(*) c from deadletter "
        "group by uid, kind having c > 1 order by c desc, uid"
    ).fetchall()
    for grp in rows:
        items = conn.execute(
            "select id, platform, native_id, status, detected_at, detail, "
            "resolved_at, resolution from deadletter where uid=? and kind=? "
            "order by id",
            (grp["uid"], grp["kind"]),
        ).fetchall()
        dup_groups.append({
            "uid": grp["uid"],
            "kind": grp["kind"],
            "count": grp["c"],
            "ids": [r["id"] for r in items],
            "keep_id": items[0]["id"],          # 最早的一行
            "drop_ids": [r["id"] for r in items[1:]],
            "detected_at": items[0]["detected_at"],
            "latest_status": items[-1]["status"],
            "latest_resolved_at": items[-1]["resolved_at"] or "",
            "latest_resolution": items[-1]["resolution"] or "",
            "history_detected": [r["detected_at"] for r in items],
        })

    # 正文非必需却仍挂着 open 死信的条目
    stale_open: list[dict] = []
    for r in conn.execute(
        "select id, uid, detected_at, detail from deadletter "
        "where status='open' order by id"
    ).fetchall():
        if store.body_not_required(conn, r["uid"]):
            stale_open.append({
                "id": r["id"], "uid": r["uid"], "detected_at": r["detected_at"],
            })

    return {
        "dup_groups": dup_groups,
        "stale_open": stale_open,
        "total_rows": conn.execute("select count(*) from deadletter").fetchone()[0],
    }


def apply(conn, report: dict) -> dict:
    """执行合并 + 消解。返回实际改动统计。"""
    merged = 0
    removed = 0
    resolved = 0

    for grp in report["dup_groups"]:
        keep = conn.execute(
            "select * from deadletter where id=?", (grp["keep_id"],)
        ).fetchone()
        # 历史检出时间写进 detail 的 history 段，便于追溯「这是第几次漂移」
        detail = keep["detail"] or ""
        try:
            obj = json.loads(detail) if detail else {}
        except (ValueError, TypeError):
            obj = {"_raw_detail": detail}
        obj["_dedup_history"] = {
            "merged_ids": grp["drop_ids"],
            "detected_at_series": grp["history_detected"],
            "merged_at": store.utc_now(),
            "note": "R264 去重迁移：同 uid+kind 的多次检出合并为一行",
        }
        conn.execute(
            "update deadletter set detail=?, status=?, resolved_at=?, resolution=? "
            "where id=?",
            (
                json.dumps(obj, ensure_ascii=False),
                grp["latest_status"],
                grp["latest_resolved_at"],
                grp["latest_resolution"],
                grp["keep_id"],
            ),
        )
        for did in grp["drop_ids"]:
            conn.execute("delete from deadletter where id=?", (did,))
            removed += 1
        merged += 1

    for item in report["stale_open"]:
        changed = store.resolve_deadletter(
            conn, item["uid"],
            "已判丢弃/排除，正文非必需，采集侧 content 字段缺失不影响入库"
            "（R264 自动消解）",
        )
        resolved += changed

    conn.commit()
    return {"merged_groups": merged, "removed_rows": removed, "resolved_open": resolved}


def main() -> int:
    ap = argparse.ArgumentParser(description="死信去重存量迁移（R264）")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = ap.parse_args()

    with store.connect(DB) as conn:
        report = scan(conn)
        print(f"死信总行数：{report['total_rows']}")
        print(f"重复组（uid+kind）：{len(report['dup_groups'])}")
        for grp in report["dup_groups"]:
            print(f"  {grp['uid']} kind={grp['kind']} → {grp['count']} 行 "
                  f"ids={grp['ids']}，保留 id={grp['keep_id']}")
        print(f"正文非必需却仍 open 的死信：{len(report['stale_open'])}")
        for item in report["stale_open"]:
            print(f"  id={item['id']} {item['uid']} detected={item['detected_at']}")

        if not args.apply:
            print("\n[dry-run] 未写库。加 --apply 执行（会先自动备份）。")
            return 0

        backup = backup_db()
        print(f"\n已备份：{backup}")
        stats = apply(conn, report)
        print(f"完成：合并 {stats['merged_groups']} 组、删除重复行 {stats['removed_rows']} "
              f"行、消解开放死信 {stats['resolved_open']} 条")

        after = scan(conn)
        print(f"迁移后总行数：{after['total_rows']}，"
              f"剩余重复组 {len(after['dup_groups'])}，"
              f"剩余非必需 open {len(after['stale_open'])}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
