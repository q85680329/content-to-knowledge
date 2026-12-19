#!/usr/bin/env python
"""批量恢复「失效收藏」249 条（用户 2026-12-16 拍板）。

背景：249 条 gone_at 全在同一秒批量打标、md 实物全在、unmark_gone 零调用，
疑似一次性编目重建误伤。用户核对后拍板批量恢复。

动作：清空 gone_at（items.gone_at=''，列 NOT NULL）。四态不动：
- core/keep 144 → 回主卷；asset/keep 59 → 领域素材；review/hold 2 → 弃权卷；
  excluded/drop 44 → 不进卷（清 gone 只是统一状态，不改变四态归卷）。
写前必须已用 backup_guard.py --snapshot --tag pre-gone-restore 备份。
决策日志入 config/state/decision-log.jsonl，回滚可用该快照。

⚠️ R266（2026-12-19）现状：**本脚本已无法执行**——
它要求的回滚快照 `catalog-20261216-1751-pre-gone-restore.sqlite3`
已在 12-18 P8-B 拍板删旧备份时被轮转删除（实测不存在）。
脚本保留了「备份不存在就拒绝执行」的保护（不会误改库），但也意味着
**不能再用本脚本复现那次恢复**。

当下要恢复 gone 标记，走 R244 接通的**增量恢复**通道（唯一入口）：
`core/gone.py::restore_from_sync_payload()`（采集侧回传「本轮看到的收藏」，
只清 seen 里的、不动四态）。**不要**改用 `sync_gone` 全量判失效——
抖音侧 md 是档案、取消收藏不删 md，判据天然空转；B站/微信历史上
有 411 条误杀、349 条被打 gone_at 的案底（Q223 锁死）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config/state/catalog.sqlite3"
BACKUP = ROOT / "config/state/backups/catalog-20261216-1751-pre-gone-restore.sqlite3"


def main() -> None:
    if not BACKUP.exists():
        print(f"✗ 备份不存在，拒绝执行：{BACKUP}")
        sys.exit(1)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, decision_layer, decision_status from items"
        " where gone_at is not null and gone_at != ''").fetchall()
    if not rows:
        print("无 gone_at 条目，幂等退出")
        conn.close()
        return
    by_four: dict[str, int] = {}
    for r in rows:
        k = f"{r['decision_layer']}/{r['decision_status']}"
        by_four[k] = by_four.get(k, 0) + 1
    print(f"待恢复 {len(rows)} 条，四态分布：{by_four}")

    uids = [r["uid"] for r in rows]
    # gone_at 列是 NOT NULL DEFAULT ''，空字符串即「未失效」（与全库口径一致）
    conn.executemany("update items set gone_at='' where uid=?",
                     [(u,) for u in uids])
    conn.commit()
    left = conn.execute(
        "select count(*) from items where gone_at is not null and gone_at!=''"
    ).fetchone()[0]
    conn.close()

    with (ROOT / "config/state/decision-log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": "restore_gone_items_249",
            "script": "scripts/restore_gone_items.py",
            "backup": BACKUP.name,
            "restored": len(rows),
            "by_four_state": by_four,
            "note": "用户 12-16 拍板批量恢复；gone_at 批量误标(同一秒/md全在/unmark零调用)。"
                    "清 gone_at 后按四态归卷，四态不变。",
        }, ensure_ascii=False) + "\n")
    print(f"已恢复 {len(rows)} 条，gone_at 残留 {left}；决策日志已记，备份可回滚")


if __name__ == "__main__":
    main()
