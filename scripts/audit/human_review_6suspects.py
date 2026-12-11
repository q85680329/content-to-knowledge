# -*- coding: utf-8 -*-
"""人工代核 6 条模型判 suspect（2026-12-11，用户授权「6 条真实疑点代核」）。

裁定结论（逐条核过摘要+转录+OCR 全证据）：
  ok  3 条模型误判：
    7694607433364180224  摘要写《王者荣耀》有据——OCR「金铲铲之战」是关键帧
                         VLM 对截图的误认；标题话题全是 #王者万象棋，
                         口播英雄阵容（花木兰/亚瑟/婉儿/程咬金）均为王者荣耀角色。
    7313050421495483689  OCR 图01 明确有「EOORYEAR」字样，模型漏读。
    7642493575931409382  OCR 图03 明确有「Training MyCosmos」「MIDJOURNEY V7」，
                         模型漏读。
  改写 1 条真违规（与 WorkBuddy 8.0 同型：把功能精确化成无证据产品名）：
    7149539691602382113  摘要写「remove.bg」，全证据 0 命中；画面只有
                         tiny png 字样与「已消除背景」功能界面。
  维持 suspect 2 条（证据本身不可核验，重判也不会翻；均 excluded/drop+失效，卷面不可见）：
    7672791570084547840  转录是 ASR 噪声稿（BROT≈BOLT 误听），枪名无法核实。
    7670107501803176869  57 字乱码转录与视频主题（画面设置）完全错位，
                         摘要忠实于垃圾证据。

用法：python scripts/audit/human_review_6suspects.py [--apply]
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import scripts.faithfulness_check as fc  # noqa: E402
from core import store  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"

OK_RULINGS = {
    "7694607433364180224": (
        "人工复核 ok（2026-12-11）：摘要《王者荣耀》有据。OCR 的「金铲铲之战」是"
        "关键帧 VLM 对截图的误认；标题话题全为 #王者万象棋，口播英雄阵容均为"
        "王者荣耀角色，模型被 VLM 误判带偏。"
    ),
    "7313050421495483689": (
        "人工复核 ok（2026-12-11）：OCR 图01 明确含「EOORYEAR」字样，"
        "摘要的品牌名有据，模型漏读。"
    ),
    "7642493575931409382": (
        "人工复核 ok（2026-12-11）：OCR 图03 明确含「Training MyCosmos」与"
        "「MIDJOURNEY V7」，摘要的训练集与版本名有据，模型漏读。"
    ),
}

REWRITE = {
    "7149539691602382113": {
        "summary": (
            "演示两款在线图片处理工具的操作流程：TinyPNG 网页支持拖放 WebP、PNG、"
            "JPEG 图片在线压缩；另一网页工具上传图片后可自动消除背景（示例为猫咪"
            "照片），处理约三秒完成，可下载预览图或高清成品图。"
        ),
        "points": [
            "TinyPNG 支持拖放 WebP、PNG、JPEG 文件在线压缩，页面标注累计处理超 10 亿张",
            "去背景工具上传图片后自动消除背景（示例为猫咪照片），可预览原图与结果对比",
            "提供「下载预览图」「下载高清版」两种输出，处理约三秒完成",
        ],
        "why": "原摘要写「remove.bg」，全证据 0 命中（把去背景功能精确化成产品名）；"
               "画面证据只有 tiny png 字样与「已消除背景」界面，改写只保留有据内容",
    },
}


def main() -> int:
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    for nid, note in OK_RULINGS.items():
        row = conn.execute(
            "select s.uid, s.faith_status, s.needs_rewrite, i.title from summaries s "
            "join items i using(uid) where i.native_id=?", (nid,)).fetchone()
        print(f"--- ok 裁定 {nid}  {(row['title'] or '')[:36]}")
        print(f"    现状 faith={row['faith_status']} needs_rewrite={row['needs_rewrite']}")
        if apply:
            fc.write_verdict(
                conn, row["uid"], "ok", note,
                evidence="human-review-20261211|摘要+转录+OCR 全证据人工复核")
    if apply:
        conn.commit()

    for nid, fix in REWRITE.items():
        row = conn.execute(
            "select s.*, i.uid from summaries s join items i using(uid) "
            "where i.native_id=?", (nid,)).fetchone()
        print(f"--- 改写 {nid}")
        print(f"  改前: {row['summary'][:80]}")
        print(f"  改后: {fix['summary'][:80]}")
        print(f"  原因: {fix['why']}")
        if apply:
            store.save_summary(
                conn,
                uid=row["uid"],
                native_id=nid,
                summary=fix["summary"],
                points=fix["points"],
                value=row["value"] or "",
                tags=[t for t in (row["tags"] or "").split("|") if t],
                tools=json.loads(row["tools"]) if row["tools"] else [],
                questions=[q for q in (row["questions"] or "").split("|") if q],
                concepts=json.loads(row["concepts"]) if row["concepts"] else [],
                evidence=row["evidence"] or "",
                model=row["model"] or "manual-fix",
                source_len=row["source_len"] or 0,
                status="ok",
                platform=row["platform"] or "douyin",
                prompt_hash=(row["prompt_hash"] or "") + "-vfix",
            )
            # 新摘要待检；人工改写不需要 needs_rewrite 闭环
            conn.execute(
                "update summaries set faith_status='', faith_note='', needs_rewrite=0 "
                "where uid=?", (row["uid"],))
    if apply:
        conn.commit()
        print("\n已写库。改写条 faith 重置待检，其余 3 条人工 ok。")
    else:
        print("\n（dry-run；加 --apply 写库）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
