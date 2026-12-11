#!/usr/bin/env python
"""去重收口：7 组近重复里每组保留「信息更全」的一条，其余改判 excluded/drop。

用户 2026-12-10 20:44 决定：「C 段 7 组重复保留信息更全的一条」。

判定依据（可复核，非标题相似度）：
    证据字 = core.forms.speech_evidence_chars(口播) + core.evidence.ocr_evidence_chars(画面)
    并列时看摘要长度与 points 字数。全部数值来自生产库实测。

全走现码路径，不新建改判逻辑：
    core.human_decide.register(applied=False) → apply_pending() 写 items
    reason_codes 用 HUMAN_DECIDED（dp.REASON_CODES 内），审计链留在 human_decisions。
    不删行、不动 transcripts/summaries；被弃条目仍在库内，改回 core 即可恢复进卷。

用法：
    python scripts/drop_duplicate_8.py            # dry-run，只打印
    python scripts/drop_duplicate_8.py --apply    # 写库（需先有库备份）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import human_decide as hd  # noqa: E402
from core.decision_policy import R_HUMAN_DECIDED  # noqa: E402
from core.store import utc_now  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# (组说明, 保留 native_id, 保留证据字, 弃 native_id, 弃证据字)
PAIRS = [
    ("蚂蚁盒子压缩箱（同作者）", "7609848555490135323", 212, "7587798847217323306", 174),
    ("吉他梦佑入门教学（同作者，162s vs 105s）", "7458282113607929146", 473, "7231910371924200741", 436),
    ("PPT-Master（Lady 三条同素材，保留证据最全）", "7699785418132578815", 656, "7703179558543660643", 457),
    ("PPT-Master（Lady 三条同素材，保留证据最全）", "7699785418132578815", 656, "7700077937177403519", 625),
    ("和弦转换图文（同图，要点 73 vs 60）", "7495979343299005732", 31, "7250875213510905148", 31),
    ("人声混音步骤（同作者，画面字 132 vs 50）", "7588412382045932645", 132, "7570606282224682225", 50),
    ("PPT 三技能（同作者，摘要 88 vs 65 字）", "7713553789060879354", 104, "7701311821075991803", 104),
    ("自学吉他 10 个坑（同团队，633 vs 595）", "7464243235234286857", 633, "7468680536676977977", 595),
]

EXPECT_LAYERS = {"core", "asset"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库；默认只读 dry-run")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    before = conn.execute(
        "select count(*) from human_decisions where applied=1 and undone=0"
    ).fetchone()[0]
    pending_before = conn.execute(
        "select count(*) from human_decisions where applied=0 and undone=0"
    ).fetchone()[0]
    print(f"=== {'APPLY' if args.apply else 'DRY-RUN'} 去重收口 8 条 | 生效裁定 {before}｜待生效 {pending_before} ===")
    if pending_before:
        print("!! 存在其它待生效裁定，apply_pending 会一并写入，先确认再跑")
        return 2

    todo = []
    for group, keep_id, keep_chars, drop_id, drop_chars in PAIRS:
        row = conn.execute(
            "select uid, decision_layer, decision_status, title from items where native_id=?",
            (drop_id,),
        ).fetchone()
        keep_row = conn.execute(
            "select uid from items where native_id=?", (keep_id,)
        ).fetchone()
        if not row:
            print(f"  !! {drop_id} 不存在，跳过")
            continue
        if not keep_row:
            print(f"  !! 保留条目 {keep_id} 不存在，跳过该组")
            continue
        layer = row["decision_layer"] or ""
        if layer not in EXPECT_LAYERS:
            print(f"  !! {drop_id} 当前层 {layer!r} 不在预期内，跳过")
            continue
        note = (
            f"12-10 去重：{group}，保留 {keep_id}（证据 {keep_chars} 字），"
            f"本条证据 {drop_chars} 字，改判 excluded/drop；原始数据与库行保留，可撤销"
        )
        print(f"  {drop_id} [{layer}/{row['decision_status']}] → excluded/drop")
        print(f"     {(row['title'] or '')[:60]}")
        print(f"     {note}")
        todo.append((row["uid"], note))

    if not todo:
        print("没有可执行条目")
        return 0

    if not args.apply:
        print(f"\n[dry-run] 将登记 {len(todo)} 条 HUMAN_DECIDED 裁定并写 items；生产库未改动")
        return 0

    for uid, note in todo:
        # applied=False：只登记，由 apply_pending 真正写 items。
        # 若传默认 applied=True，human_decisions 会记「已生效」但 items 没动，
        # 造成库内层态与裁定表不一致（Q139 会报）。
        hd.register(conn, uid, "excluded", [R_HUMAN_DECIDED], note,
                    reviewer="local", applied=False)
    conn.commit()
    changes = hd.apply_pending(conn, dry_run=False)
    print(f"\n已写入 items {len(changes)} 条：")
    for uid, layer, old in changes:
        print(f"  {uid} {old} → {layer}")

    after = conn.execute(
        "select count(*) from human_decisions where applied=1 and undone=0"
    ).fetchone()[0]
    print(f"生效裁定 {before} → {after}（应 +{len(todo)}）")
    print(f"完成的 {utc_now()}｜下一步：清 topic_entries 残留 + build_kb --export + build_preview")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
