#!/usr/bin/env python
"""清洗「术语纠正被误标数字漂移」的 halluc 标记（2026-12-07）。

背景
----
polish_transcript.py 长期存在一处逻辑缺陷：numeric_drift() 无漂移时返回空串，
但随后把「术语纠正 N 处」拼进同一个 note；写 suspect 时 `if status=='ok' and note`
把整个 note 当数字漂移，导致纯术语纠正条目被标 halluc_status='suspect'，
halluc_note 塞入「数字漂移：术语纠正 N 处」。force 重跑还会反复累加同一 flag。

2026-12-07 已在 polish_transcript.py 修复（修2/修3）：只认真漂移文案、flag 去重。
本脚本清洗**存量已污染**的数据。必须在全量重跑编排器结束后执行（否则与
纠错进程抢写锁，且新误标会覆盖清洗结果）。

清洗规则（保守，只删误标、不动其他证据）
----------------------------------------
1. 只删以「数字漂移：术语纠正」开头的 flag；真漂移「数字漂移：纠错丢失数字…」
   及采样投票等其他 flag 全部保留。
2. flag 列表去重（保序）。
3. 删完后 flags 为空 → halluc_status 改 clean；非空 → 保留原 suspect
   （其他软/硬标记仍在支撑，按 R23/R31 不擅自降级）。
4. halluc_note 结构、review、selfcheck 等其他字段原样保留。

安全
----
- 默认 dry-run，只打印将改的条目；加 --apply 才写库。
- 执行前用 core.store.backup_database() 做 WAL 安全备份。
- 只改 transcripts 的 halluc_status/halluc_note 两列。

用法
----
    python scripts/clean_term_drift_flags.py            # dry-run
    python scripts/clean_term_drift_flags.py --apply    # 真正清洗（自动备份）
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

import sqlite3

BAD_PREFIX = "数字漂移：术语纠正"


def clean_flags(flags: list[str]) -> tuple[list[str], int]:
    """返回 (清洗后 flags, 删除的误标条数)。保序去重。"""
    kept: list[str] = []
    removed = 0
    seen: set[str] = set()
    for f in flags:
        s = str(f)
        if s.startswith(BAD_PREFIX):
            removed += 1
            continue
        if s in seen:
            removed += 1
            continue
        seen.add(s)
        kept.append(s)
    return kept, removed


def plan_row(halluc_status: str, halluc_note: str) -> tuple[str, str, int] | None:
    """返回 (新status, 新note, 删除数)；无需改动返回 None。"""
    raw = (halluc_note or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    flags = data.get("flags") or []
    if not isinstance(flags, list):
        return None
    new_flags, removed = clean_flags([str(f) for f in flags])
    if removed == 0:
        return None
    data["flags"] = new_flags
    new_note = json.dumps(data, ensure_ascii=False)
    # 删空了才降级为 clean；还有其他标记则保留 suspect
    new_status = "clean" if not new_flags else halluc_status
    return new_status, new_note, removed


def main() -> int:
    ap = argparse.ArgumentParser(description="清洗术语纠正误标的数字漂移 flag")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = ap.parse_args()

    db = ROOT / "config" / "state" / "catalog.sqlite3"
    conn = sqlite3.connect(f"file:{db}?mode={'rw' if args.apply else 'ro'}",
                           uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    rows = conn.execute(
        "select uid, native_id, halluc_status, halluc_note from transcripts "
        "where halluc_note like '%数字漂移：术语纠正%'"
    ).fetchall()

    changes = []
    for r in rows:
        res = plan_row(r["halluc_status"], r["halluc_note"] or "")
        if res:
            changes.append((r, res))
    print(f"待清洗条目: {len(changes)}（扫描命中 {len(rows)}）")
    total_removed = 0
    to_clean = 0
    for r, (new_status, new_note, removed) in changes:
        total_removed += removed
        if new_status == "clean":
            to_clean += 1
        print(f"  {r['native_id']}  {r['halluc_status']}→{new_status}  删{removed}条flag"
              f"  → {new_note[:120]}")
    print(f"合计删除误标 flag {total_removed} 条；降级为 clean {to_clean} 条")

    if not args.apply:
        print("\n[dry-run] 未写库。加 --apply 执行（自动备份）。")
        conn.close()
        return 0

    # WAL 安全备份
    from core.store import backup_database
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = ROOT / "backups" / f"catalog.sqlite3.bak-clean-term-drift-{stamp}"
    backup_database(db, dst)
    print(f"\n已备份: {dst}")

    for r, (new_status, new_note, _removed) in changes:
        conn.execute(
            "update transcripts set halluc_status=?, halluc_note=? where uid=?",
            (new_status, new_note, r["uid"]),
        )
    conn.commit()
    conn.close()
    print(f"已清洗 {len(changes)} 条。可对比备份回滚。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
