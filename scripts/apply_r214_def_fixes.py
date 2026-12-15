#!/usr/bin/env python3
"""R214 收尾：按用户 2026-12-15 人工核对结论修正 6 处矛盾 def。

用户裁定（每处引用的定义为准）：
  1 变调夹        → 辅助按弦（帮新手够到琴弦）；改 douyin:7616959664982701051
  2 Personal Agent → 运行在用户本地电脑；改 douyin:7702314074395657962
  3 第二大脑      → 应构建为后端系统高效管理信息（旧「积灰笔记应用」说法过时）；改 bilibili:BV18o1GzQECv
  4 垂直同步      → FPS 玩家建议关闭（会带来延迟）；改 douyin:7147187358369123588
  5 五音          → 数五个「度」而非数五个「数」；改 douyin:7471237314316864802
  6 City Pop      → 诞生于战后经济腾飞期；改 douyin:7463778327329885455

安全：先整库备份；只改 summaries.concepts 里指定 term 的 def；
     原文写入 decision-log.jsonl 供审计；不碰 summary 正文/四态/ima。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")
DB = ROOT / "config" / "state" / "catalog.sqlite3"
DECISION_LOG = ROOT / "config" / "state" / "decision-log.jsonl"

# (uid, term, 新 def)
FIXES = [
    ("douyin:7616959664982701051", "变调夹",
     "夹在吉他指板上的辅助工具，帮助新手够到琴弦（辅助按弦）。"),
    ("douyin:7702314074395657962", "Personal Agent",
     "运行在用户自己电脑上的通用智能体，负责执行自动化任务。"),
    ("bilibili:BV18o1GzQECv", "第二大脑",
     "应构建为后端系统以高效管理信息的个人知识体系；仅当笔记应用收集信息后弃用，才是过时的「积灰」用法。"),
    ("douyin:7147187358369123588", "垂直同步",
     "限制显卡刷新率以匹配显示器，会带来额外延迟，FPS 玩家建议关闭。"),
    ("douyin:7471237314316864802", "五音",
     "在和弦根音基础上往上数五个度得到的音。"),
    ("douyin:7463778327329885455", "City Pop",
     "诞生于日本战后经济腾飞期的都市流行音乐，融合西方摇滚、Jazz 与 Funk 元素。"),
    # 12-15 21:16 用户追加裁定：变调夹第三来源（R214 报告外）也统一为辅助按弦口径
    ("bilibili:BV1RB4y1Y7Dj", "变调夹",
     "夹在吉他指板上的辅助工具，帮助新手够到琴弦（辅助按弦）。"),
]


def main() -> int:
    now = datetime.now()
    bak = ROOT / f"config/state/catalog.sqlite3.bak-pre-r214fix-{now:%Y%m%d-%H%M%S}"
    shutil.copy2(DB, bak)
    print(f"备份：{bak.name}")

    con = sqlite3.connect(DB)
    fixed, missed = 0, []
    for uid, term, new_def in FIXES:
        row = con.execute("select concepts from summaries where uid=?", (uid,)).fetchone()
        if not row or not row[0]:
            missed.append(f"{uid}（无 concepts）")
            continue
        concepts = json.loads(row[0])
        hit = None
        for c in concepts:
            if isinstance(c, dict) and c.get("term") == term:
                hit = c
                break
        if hit is None:
            missed.append(f"{uid}（无 {term}）")
            continue
        old_def = hit.get("def", "")
        if old_def == new_def:
            print(f"  [跳过，已一致] {uid} · {term}")
            continue
        hit["def"] = new_def
        hit["def_fixed"] = f"R214 人工核对修正（2026-12-15）"
        con.execute("update summaries set concepts=? where uid=?",
                    (json.dumps(concepts, ensure_ascii=False), uid))
        fixed += 1
        # 审计：原句 → 新句
        rec = {
            "at": now.isoformat(timespec="seconds"), "script": "apply_r214_def_fixes",
            "uid": uid, "term": term, "kind": "def_fix",
            "old_def": old_def, "new_def": new_def,
        }
        with DECISION_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"  [已修] {uid} · {term}")
    con.commit()
    con.close()

    print(f"\n完成：修正 {fixed} / {len(FIXES)}；未命中 {len(missed)}")
    for m in missed:
        print(f"  ! {m}")
    return 0 if not missed else 1


if __name__ == "__main__":
    raise SystemExit(main())
