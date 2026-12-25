#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R349 按死信复核清单执行终态处置（备份 + 单事务 + 幂等）。

用户拍板（2026-12-25）：「全部按清单处置」。严格限定两类确定性动作：

1. `body_retry_queue.status='dead'`（31 条，正文质量/未知，attempts=8 已达上限）
   → `status='closed'`，`last_error` 前置人工关闭标记并保留原错误。
   对应清单「已达重试上限，人工确认走 OCR/UI 兜底或关闭」中的「关闭」分支；
   不重转正文补抓、不发网络请求、不改 items / transcripts。
2. `transcripts.status='failed'` 且 Q50 判据为 throttled / transient（9 条）
   → `attempts=0`（放行新一轮 3 次配额），`error` 前置 `[R349 放行]` 一次性标记
   并保留原错误，`status` / `created_at` 不动，由 Q146 `pick_failed_retries()`
   按退避自动重入。终态失败（terminal）永不放行；新一轮若再次失败，
   `save_transcript` 会覆盖 error、标记随之消失，需重新人工拍板（不自动重置计数）。

公开依据：AWS SQS《Dead letter queues》redrive policy / maxReceiveCount
（达上限进人工复核，重驱须显式重置计数）、项目内 `core/failure_class.py`
（Q50 三分类单一判据）与 `scripts/transcribe_batch.py`（Q146 自动重试出口）。

用法
----
  python scripts/apply_dead_queue_triage.py              # 只读预览计划
  python scripts/apply_dead_queue_triage.py --apply      # 先在线备份，再单事务写库
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402
from triage_dead_queues import open_readonly, triage  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUPS = ROOT / "config" / "state" / "backups"
OUT = ROOT / "output" / "死信处置记录.md"
CLOSE_TAG = "人工关闭：R349 按死信复核清单拍板终态关闭（已达重试上限，正文质量/未知）｜原错误："
RELEASE_TAG = "[R349 放行] "


def plan(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """从 R347 只读清单推导两类确定性动作；终态条目显式跳过。"""
    groups = triage(conn)
    body = [it["uid"] for cat in ("unknown", "terminal") for it in groups[cat]
            if it["source"].startswith("body_retry_queue")]
    released = {r[0] for r in conn.execute(
        "select uid from transcripts where status='failed' "
        "and instr(coalesce(error, ''), ?) > 0", (RELEASE_TAG,))}
    transcripts = [it["uid"] for cat in ("throttled", "transient") for it in groups[cat]
                   if it["source"].startswith("transcripts") and it["uid"] not in released]
    skipped_terminal = [it["uid"] for it in groups["terminal"]
                        if it["source"].startswith("transcripts")]
    return {"body_close": body, "transcript_reopen": transcripts,
            "skipped_terminal": skipped_terminal}


def backup_db(db: Path, backups: Path) -> Path:
    """SQLite 在线一致性快照（backup API，WAL 下安全）。"""
    backups.mkdir(parents=True, exist_ok=True)
    dest_dir = backups / f"{datetime.now():%Y%m%d-%H%M%S}-pre-r349-triage"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / db.name
    src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def apply_plan(db: Path, actions: dict[str, list[str]]) -> dict[str, int]:
    """单事务执行；每个 UPDATE 带原状态条件，重复执行天然幂等。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    counts = {"body_close": 0, "transcript_reopen": 0}
    with store.connect(db) as conn:
        conn.execute("begin immediate")
        for uid in actions["body_close"]:
            cur = conn.execute(
                "update body_retry_queue set status='closed', "
                "last_error=? || coalesce(last_error, ''), updated_at=? "
                "where uid=? and status='dead'",
                (CLOSE_TAG, now, uid),
            )
            counts["body_close"] += cur.rowcount
        for uid in actions["transcript_reopen"]:
            cur = conn.execute(
                "update transcripts set attempts=0, error=? || coalesce(error, '') "
                "where uid=? and status='failed' and instr(coalesce(error, ''), ?) = 0",
                (RELEASE_TAG, uid, RELEASE_TAG),
            )
            counts["transcript_reopen"] += cur.rowcount
    return counts


def render_record(actions: dict[str, list[str]], counts: dict[str, int],
                  backup: Path | None) -> str:
    lines = [
        f"# 死信处置记录 · {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "- 决策：用户拍板「全部按清单处置」（2026-12-25）；依据 `output/死信复核清单.md`。",
        "- 动作 1：`body_retry_queue.status='dead'` → `closed`，保留原错误并前置人工关闭标记；"
        "不重转、不改 items / transcripts。",
        "- 动作 2：`transcripts.status='failed'`（限流/临时）→ `attempts=0` 放行新一轮，"
        "由 Q146 `pick_failed_retries()` 按 Q50 退避自动重入；上限仍为 3 次。",
        "- 终态转录（terminal）与 `pending/done/ok` 行一律不动。",
        f"- 备份：{backup.as_posix() if backup else '（预览，未备份）'}",
        "",
        f"## 执行结果：正文队列关闭 {counts['body_close']} 条｜转录放行 {counts['transcript_reopen']} 条",
        "",
        "### 关闭的正文队列条目",
        "",
    ]
    lines += [f"- `{uid}`" for uid in actions["body_close"]] or ["- 无"]
    lines += ["", "### 放行新一轮的转录条目", ""]
    lines += [f"- `{uid}`" for uid in actions["transcript_reopen"]] or ["- 无"]
    if actions["skipped_terminal"]:
        lines += ["", "### 跳过的终态转录", ""]
        lines += [f"- `{uid}`" for uid in actions["skipped_terminal"]]
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="按清单执行死信终态处置")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--backups", default=str(BACKUPS))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--apply", action="store_true", help="备份后单事务写库；默认只读预览")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"数据库不存在：{db}")
        return 2
    ro = open_readonly(db)
    try:
        actions = plan(ro)
    finally:
        ro.close()
    print("预览：正文队列关闭 %d 条｜转录放行 %d 条｜跳过终态转录 %d 条" % (
        len(actions["body_close"]), len(actions["transcript_reopen"]),
        len(actions["skipped_terminal"])))
    if not args.apply:
        for uid in actions["transcript_reopen"]:
            print("  放行:", uid)
        return 0

    backup = backup_db(db, Path(args.backups))
    print("在线备份:", backup)
    counts = apply_plan(db, actions)
    atomic_write(Path(args.out), render_record(actions, counts, backup))
    print("已处置:", counts)
    print("处置记录:", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
