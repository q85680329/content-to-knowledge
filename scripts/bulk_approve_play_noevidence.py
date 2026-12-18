#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""批量终审「弹奏类 + 证据不足」的忠实度疑点（2026-12-18 用户拍板）。

背景
----
`faithfulness_check.check_pack()` 要求 has_verifiable_body()（口播有效字 ≥40
或画面文字 ≥20 或画面标签 ≥3）才判得了忠实度；乐器弹奏短视频天然没口播、
没画面文字，于是整类被判「摘要只能由标题推测，不可核验」→ suspect →
挤进待复核队列。实测 144 条队列里 103 条属此类，其中 80 条是吉他/弹奏类。
用户 12-11 已拍板「弹奏类直接判进主卷，不人工核实」（form-7），本脚本把
同一拍板补到**存量质检结论**这一层（增量由 check_pack 的免检分支负责）。

铁律
----
- 走 `apply_review_decisions.apply_local(uid, "keep")` **单一入口**，不另写
  UPDATE：它同时写 faith_status='ok' / faith_note='复核通过' / 退出重写队列 /
  置 needs_rebuild，且「复核通过」受 store.is_human_approved 保护，不会被
  rescan_hallucination 冲销、也不会被 FAITH_PENDING_WHERE 重新捡起重判。
- 判定「弹奏类」用 core.performance_demo.is_performance_demo（PLAY_WORDS 单源），
  不另写词表。
- 只碰「证据不足」这一种 note，不波及其他 suspect（真编造类仍留给你核）。
- 默认 dry-run，--apply 才写库；执行前须有本轮快照。

用法
----
    python scripts/bulk_approve_play_noevidence.py
    python scripts/bulk_approve_play_noevidence.py --apply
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

from core import store  # noqa: E402
from core.performance_demo import is_performance_demo, performance_demo_reason  # noqa: E402
import apply_review_decisions as ard  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT = ROOT / "output" / "弹奏类证据不足批量通过-2026-12-18.json"

NO_EVIDENCE_NOTE = "正文无可核验内容"


def queue_count(conn) -> int:
    return conn.execute(
        f"select count(*) from items i "
        f"join summaries s on s.uid=i.uid and s.status='ok' "
        f"left join transcripts t on t.uid=i.uid and t.status='ok' "
        f"where {store.REVIEW_PENDING_JOINED_WHERE}").fetchone()[0]


def pick(conn) -> list[dict]:
    """只读：当前队列 ∩ 证据不足 note ∩ 弹奏类词面。"""
    rows = conn.execute(
        f"select i.uid, i.title, s.faith_status, s.faith_note, "
        f"t.halluc_status from items i "
        f"join summaries s on s.uid=i.uid and s.status='ok' "
        f"left join transcripts t on t.uid=i.uid and t.status='ok' "
        f"where {store.REVIEW_PENDING_JOINED_WHERE}").fetchall()
    out = []
    for r in rows:
        if not (r["faith_note"] or "").startswith(NO_EVIDENCE_NOTE):
            continue
        if not is_performance_demo(r["title"] or ""):
            continue
        out.append({"uid": r["uid"], "title": r["title"],
                    "faith_status": r["faith_status"],
                    "halluc_status": r["halluc_status"],
                    "play_word": performance_demo_reason(r["title"] or ""),
                    "faith_note": r["faith_note"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    a = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    before = queue_count(conn)
    rows = pick(conn)
    conn.close()

    print(f"待复核队列 {before} 条；命中「证据不足 × 弹奏词面」{len(rows)} 条")
    for r in rows[:8]:
        print(f"  {r['uid']} [{r['play_word']}] {(r['title'] or '')[:55]}")
    if len(rows) > 8:
        print(f"  …另 {len(rows)-8} 条")
    REPORT.write_text(json.dumps({
        "at": datetime.now().isoformat(timespec="seconds"),
        "queue_before": before, "picked": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"清单 → {REPORT}")

    if not a.apply:
        print("--- dry-run：未写库 ---")
        return 0

    snaps = sorted((ROOT / "config/state/backups").glob(
        "catalog-20261218-*-pre-play-faith-exempt.sqlite3"))
    if not snaps:
        print("✗ 未找到本轮快照，拒绝执行")
        return 2
    print(f"回滚点：{snaps[-1].name}")

    ok = 0
    for r in rows:
        try:
            if ard.apply_local(r["uid"], "keep"):
                ok += 1
        except Exception as e:
            print(f"  ✗ {r['uid']}: {e}")
    print(f"已终审 {ok}/{len(rows)} 条")

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    after = queue_count(conn)
    conn.close()
    print(f"复核队列 {before} → {after}（降 {before-after}）")
    return 0 if ok == len(rows) else 3


if __name__ == "__main__":
    raise SystemExit(main())
