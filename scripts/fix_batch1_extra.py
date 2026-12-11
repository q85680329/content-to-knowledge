"""第一批补充：1 条编造产品名 + 2 条 no_body 的 faith 残留。

7704647935380639601 摘要写「达芬奇 FILMSTUDIO」，但证据（标题/口播/画面文字）
里没有 FILMSTUDIO 或 Film Studio 任何一处。原文只说「达芬奇 fusion」。
它和 WorkBuddy 8.0 是同一类：模型把产品名补全成自己认识的那个。

另：7624952172556582245 / 7715019609295814821 已落 no_body，但 faith_status
还挂着旧摘要的 suspect。no_body 语义是「没有可核验正文」，faith 必须清空。
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"
NEW_SUMMARY = ("达芬奇 Fusion 展示 2D/3D 维度跨越的混合风格制作，涵盖运镜、灯光"
               "及实景与 3D 模型的结合。")
NEW_POINTS = [
    "Fusion 工程回顾：软件界面中的 3D 场景、预览窗口与节点图",
    "把 2D 视频与 3D 简单模型做视觉混合",
    "制作要素：运镜、灯光设置与实景拍摄配合",
]
NOBODY = ["7624952172556582245", "7715019609295814821"]


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    row = conn.execute(
        "select s.*, i.uid from summaries s join items i using(uid) "
        "where i.native_id='7704647935380639601'").fetchone()
    print("7704647935380639601")
    print("  改前:", (row["summary"] or "")[:80])
    print("  改后:", NEW_SUMMARY)
    if apply:
        store.save_summary(
            conn, uid=row["uid"], native_id="7704647935380639601",
            summary=NEW_SUMMARY, points=NEW_POINTS,
            value=row["value"] or "",
            tags=[t for t in (row["tags"] or "").split("|") if t],
            tools=json.loads(row["tools"]) if row["tools"] else [],
            questions=[q for q in (row["questions"] or "").split("|") if q],
            concepts=json.loads(row["concepts"]) if row["concepts"] else [],
            evidence=row["evidence"] or "", model=row["model"] or "manual-fix",
            source_len=row["source_len"] or 0, status="ok",
            platform=row["platform"] or "douyin",
            prompt_hash=(row["prompt_hash"] or "") + "-vfix",
        )
        conn.execute("update summaries set faith_status='', faith_note='', "
                     "needs_rewrite=0 where uid=?", (row["uid"],))
        conn.commit()

    marks = ",".join("?" for _ in NOBODY)
    rows = conn.execute(
        f"select uid, native_id, status, faith_status from summaries "
        f"where native_id in ({marks})", NOBODY).fetchall()
    print("\nno_body faith 清理：")
    for r in rows:
        print(f"  {r['native_id']}  status={r['status']} faith={r['faith_status'] or '-'}")
    if apply:
        conn.execute(
            f"update summaries set faith_status='', faith_note='', needs_rewrite=0 "
            f"where native_id in ({marks})", NOBODY)
        conn.commit()
        print("  已清空")
    if not apply:
        print("\n（dry-run；加 --apply 写库）")


if __name__ == "__main__":
    main()
