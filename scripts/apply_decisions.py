#!/usr/bin/env python
"""A18 应用人工裁定（方案 A 的第二阶段：先裁定 → 后应用）。

控制台（review_console.py）只把意图记进 ``human_decisions``（applied=0），
本脚本才真正改动生效链路。与 ima 投递同规格，**双开关**：

  python scripts/apply_decisions.py                          # dry-run，只出清单
  python scripts/apply_decisions.py --apply                  # 仍拒绝（缺确认）
  python scripts/apply_decisions.py --apply --confirm-apply # 才真正写
  python scripts/apply_decisions.py --undo-last-batch       # 预览整批回滚
  python scripts/apply_decisions.py --undo-last-batch --apply --confirm-apply

两类裁定的落点不同（这是「分类纠正」不做成假功能的关键）：
  * field=keep_status → ``update items.keep_status``（误杀找回 / 主动排除）
  * field=domain      → 写 ``config/state/human_classify.json`` 人工覆盖层
                        （build_kb 归卷看 classify_item_with_fallback，不看 bucket），
                        并同步 ``items.bucket`` 展示值。

**不设 needs_rebuild**：守护轮末读到该标记会自动重建卷，等于绕过用户确认。
应用后是否重建 55 卷、何时重建，由用户单独决定；本脚本不触发任何重建/投递。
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

from core.human_classify import HUMAN_CLASSIFY_PATH, clear_cache  # noqa: E402
from core.store import backup_database, log_event, utc_now  # noqa: E402
from plan_structure import DOMAIN_CN, DOMAIN_GROUP, DOMAIN_KEYS  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT = ROOT / "output" / "a18-apply-preview.md"
BACKUP_DIR = ROOT / "backups"
VALID_KEEP = frozenset({"keep", "drop"})


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "select * from human_decisions "
        "where applied = 0 and undone = 0 and field != '' order by id"
    ).fetchall()


def collapse(rows: list[sqlite3.Row]) -> dict[tuple[str, str], sqlite3.Row]:
    """同一 (uid, field) 多次裁定 → 只取最后一条（后裁定覆盖先裁定）。"""
    out: dict[tuple[str, str], sqlite3.Row] = {}
    for r in rows:
        out[(r["uid"], r["field"])] = r
    return out


def validate(conn: sqlite3.Connection, chosen: dict) -> list[str]:
    problems: list[str] = []
    for (uid, field), r in chosen.items():
        exists = conn.execute("select 1 from items where uid = ?", (uid,)).fetchone()
        if not exists:
            problems.append(f"#{r['id']} uid 已不存在：{uid}")
        if field == "keep_status" and r["new_value"] not in VALID_KEEP:
            problems.append(f"#{r['id']} keep_status 非法值 {r['new_value']!r}")
        elif field == "domain" and r["new_value"] not in DOMAIN_KEYS:
            problems.append(f"#{r['id']} domain 非法 key {r['new_value']!r}")
        elif field not in ("keep_status", "domain"):
            problems.append(f"#{r['id']} 未知字段 {field!r}")
    return problems


def read_overrides() -> dict:
    if not HUMAN_CLASSIFY_PATH.exists():
        return {"version": 1, "items": {}}
    try:
        raw = json.loads(HUMAN_CLASSIFY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "items": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict):
        return {"version": 1, "items": {}}
    return raw


def write_overrides(data: dict) -> None:
    HUMAN_CLASSIFY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = HUMAN_CLASSIFY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(HUMAN_CLASSIFY_PATH)
    clear_cache()


def backup_all() -> list[Path]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    made: list[Path] = []
    db_bak = BACKUP_DIR / f"catalog.sqlite3.bak-a18-apply-{ts}"
    backup_database(DB, db_bak)
    made.append(db_bak)
    if HUMAN_CLASSIFY_PATH.exists():
        import shutil
        hc_bak = BACKUP_DIR / f"human_classify.json.bak-{ts}"
        shutil.copy2(HUMAN_CLASSIFY_PATH, hc_bak)
        made.append(hc_bak)
    return made


def apply_batch(conn: sqlite3.Connection, chosen: dict) -> dict:
    overrides = read_overrides()
    overrides.setdefault("items", {})
    batch_at = utc_now()
    keep_n = domain_n = 0
    for (uid, field), r in sorted(chosen.items(), key=lambda kv: kv[1]["id"]):
        if field == "keep_status":
            conn.execute("update items set keep_status = ? where uid = ?",
                         (r["new_value"], uid))
            keep_n += 1
        else:
            domain = r["new_value"]
            overrides["items"][uid] = {
                "domain": domain,
                "group": DOMAIN_GROUP.get(domain, "其他"),
                "cn": DOMAIN_CN.get(domain, domain),
                "note": r["note"] or "",
                "at": batch_at,
            }
            conn.execute("update items set bucket = ? where uid = ?",
                         (DOMAIN_CN.get(domain, domain), uid))
            domain_n += 1
        conn.execute(
            "update human_decisions set applied = 1, applied_at = ? where id = ?",
            (batch_at, r["id"]),
        )
        log_event(conn, "review", uid,
                  f"应用裁定#{r['id']} field={field} "
                  f"{r['old_value']} -> {r['new_value']}")
    write_overrides(overrides)
    conn.commit()
    return {"keep": keep_n, "domain": domain_n, "batch_at": batch_at}


def undo_batch(conn: sqlite3.Connection, batch_at: str) -> dict:
    rows = conn.execute(
        "select * from human_decisions where applied = 1 and applied_at = ? "
        "order by id", (batch_at,)
    ).fetchall()
    overrides = read_overrides()
    overrides.setdefault("items", {})
    keep_n = domain_n = 0
    for r in rows:
        uid, field = r["uid"], r["field"]
        if field == "keep_status":
            conn.execute("update items set keep_status = ? where uid = ?",
                         (r["old_value"], uid))
            keep_n += 1
        else:
            overrides["items"].pop(uid, None)
            conn.execute("update items set bucket = ? where uid = ?",
                         (r["old_value"], uid))
            domain_n += 1
        conn.execute(
            "update human_decisions set applied = 0, applied_at = '' where id = ?",
            (r["id"],),
        )
        log_event(conn, "review", uid, f"回滚批次 {batch_at} 裁定#{r['id']}")
    write_overrides(overrides)
    conn.commit()
    return {"keep": keep_n, "domain": domain_n, "batch_at": batch_at}


def report_lines(chosen: dict, problems: list[str], mode: str,
                 baks: list[Path] | None = None, result: dict | None = None) -> list[str]:
    lines = [
        "# A18 应用人工裁定 · 预览/执行报告", "",
        f"- 生成时间：{utc_now()}", f"- 模式：`{mode}`",
        f"- 待应用裁定（归并后）：**{len(chosen)} 条**", "",
        "## 将要改动的生产数据", "",
        "| 裁定# | uid | 字段 | 原值 | 新值 | 备注 |", "|---|---|---|---|---|---|",
    ]
    for (uid, field), r in sorted(chosen.items(), key=lambda kv: kv[1]["id"]):
        lines.append(
            f"| {r['id']} | `{uid}` | `{field}` | {r['old_value'] or '-'} "
            f"| {r['new_value'] or '-'} | {(r['note'] or '').replace('|', '/')} |"
        )
    lines += [
        "", "## 落点说明", "",
        "- `keep_status` → 直接改 `items` 表（历史判定字段）。",
        "- `domain` → 写 `config/state/human_classify.json`，由 "
        "`classify_item_with_fallback()` 最高优先读取；同时同步 `items.bucket` 展示值。",
        "- **不设 `needs_rebuild`**：本脚本不触发守护自动重建卷，是否重建 55 卷"
        "由用户单独决定。", "- **不投递 ima**，不改任何 `ima-export/*.md`。", "",
    ]
    if problems:
        lines += ["## 校验未通过（禁止应用）", ""] + [f"- {p}" for p in problems] + [""]
    else:
        lines += ["## 校验", "", "全部通过（uid 存在、值合法、字段白名单）。", ""]
    if baks:
        lines += ["## 执行前备份", ""] + [f"- `{p}`" for p in baks] + [""]
    if result:
        lines += ["## 执行结果", "",
                  f"- 批次时间：`{result['batch_at']}`",
                  f"- 改 `keep_status`：{result['keep']} 条",
                  f"- 写人工分类覆盖：{result['domain']} 条",
                  "- 所有对应裁定已置 `applied=1`，并写入 `events` 审计。", ""]
    lines += [
        "## 回滚", "",
        "`python scripts/apply_decisions.py --undo-last-batch --apply --confirm-apply`"
        "（按批次时间整批恢复 old_value 并删除人工分类覆盖）；",
        "或直接用 `backups/catalog.sqlite3.bak-a18-apply-*` 整库恢复。", "",
    ]
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description="A18 应用人工裁定（双开关）")
    ap.add_argument("--apply", action="store_true", help="第一开关：确认要执行")
    ap.add_argument("--confirm-apply", action="store_true",
                    help="第二开关：与 ima 投递同规格，缺一不可写")
    ap.add_argument("--undo-last-batch", action="store_true",
                    help="回滚最近一次应用批次（仍需双开关）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("pragma busy_timeout=30000")
        if args.undo_last_batch:
            row = conn.execute(
                "select max(applied_at) as a from human_decisions "
                "where applied = 1 and applied_at != ''"
            ).fetchone()
            batch_at = (row["a"] if row else "") or ""
            if not batch_at:
                print("没有可回滚的应用批次")
                return 0
            rows = conn.execute(
                "select * from human_decisions where applied_at = ? order by id",
                (batch_at,),
            ).fetchall()
            print(f"将回滚批次 {batch_at}：{len(rows)} 条裁定")
            for r in rows:
                print(f"  #{r['id']} {r['uid']} {r['field']} "
                      f"{r['new_value']} -> {r['old_value']}")
            if not (args.apply and args.confirm_apply):
                print("[dry-run] 加 --apply --confirm-apply 才执行回滚")
                return 0
            baks = backup_all()
            res = undo_batch(conn, batch_at)
            print(f"已回滚：keep {res['keep']} 条 / domain {res['domain']} 条；备份 {[str(p) for p in baks]}")
            return 0

        chosen = collapse(pending(conn))
        problems = validate(conn, chosen)
        lines = report_lines(chosen, problems, "dry-run")
        REPORT.write_text("\n".join(lines), encoding="utf-8")
        print("\n".join(lines[:8]))
        print(f"\n归并后待应用 {len(chosen)} 条，完整清单 → {REPORT}")
        if problems:
            print("校验未通过，禁止应用：")
            for p in problems:
                print("  -", p)
            return 1
        if not (args.apply and args.confirm_apply):
            print("[dry-run] 未写任何生产数据。真正执行需 --apply --confirm-apply 双开关。")
            return 0
        baks = backup_all()
        res = apply_batch(conn, chosen)
        lines = report_lines(chosen, [], "applied", baks, res)
        REPORT.write_text("\n".join(lines), encoding="utf-8")
        print(f"已应用：keep {res['keep']} 条 / domain {res['domain']} 条")
        print(f"批次 {res['batch_at']}｜备份 {[str(p) for p in baks]}")
        print("未重建卷、未投递 ima；是否重建 55 卷请单独确认。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
