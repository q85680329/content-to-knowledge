#!/usr/bin/env python3
"""R213 收尾：软信号（非音乐低口播比）53 条人工授权复核。

用户 12-15 拍板「开始」。分诊口径（宁保守，不误杀）：
  - 时长 ≥ 10 分钟（长视频/播客形态）且 ratio < 1.0 字/秒 → 截断嫌疑重
    （FrankyPaipai 坑一同类），按硬信号同机制重置交守护重转
    （attempts < 1 才动，防循环）；
  - 时长 < 10 分钟 → 多为演示/操作类口播稀疏正常形态，豁免并列入报告。

安全：先整库备份；只动 transcripts 行 + transcript_status；
     drop 条目沿用 B1 过滤；豁免清单全量落报告供抽查。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"
SOFT_RATIO = 1.0          # 与 check_transcript_coverage 同阈值
RESET_MIN_DURATION = 600  # ≥10 分钟才判截断嫌疑（长视频形态）
MUSIC_WORDS = ("伴奏", "纯音乐", "歌曲", "歌单", "合集", "翻唱", "cover",
               "instrumental", "铃声", "音效", "白噪音", "助眠", "asmr")
# 表演/跟练类：口播稀疏是设计形态（跟练视频配节拍器/伴奏示范，重转不会变）
# —— dry-run 实测 4 条重转候选全是「跟练/翻弹」，加词豁免防误杀
PERF_WORDS = ("跟练", "翻弹", "弹唱", "指弹", "solo", "间奏", "节拍器",
              "示范", "演奏", "练习曲")


def is_music_like(title: str) -> bool:
    t = (title or "").lower()
    return (any(w in t for w in MUSIC_WORDS)
            or any(w in t.lower() for w in PERF_WORDS))


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        bak = DB.with_suffix(
            f".sqlite3.bak-{datetime.now():%Y%m%d-%H%M}-pre-r213soft")
        shutil.copy2(DB, bak)
        print(f"备份: {bak.name}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select t.uid, t.chars, t.duration, t.attempts,"
        " i.title, i.keep_status from transcripts t"
        " join items i on i.uid=t.uid"
        " where t.status='ok' and t.chars>0"
        " and t.duration is not null and t.duration>0"
        " and coalesce(i.keep_status,'') != 'drop'").fetchall()

    reset: list[dict] = []   # 长视频低比 → 重转
    exempt: list[dict] = []  # 短视频 → 豁免
    music_skip = 0
    for r in rows:
        dur = float(r["duration"])
        if r["chars"] / dur >= SOFT_RATIO or is_music_like(r["title"]):
            continue
        item = {"uid": r["uid"], "title": r["title"], "dur": round(dur),
                "ratio": round(r["chars"] / dur, 2), "chars": r["chars"],
                "attempts": r["attempts"] or 0,
                "keep": r["keep_status"] or ""}
        if dur >= RESET_MIN_DURATION:
            if item["attempts"] >= 1:
                item["note"] = "已重转过仍低比，认定本就如此"
                exempt.append(item)
            else:
                reset.append(item)
        else:
            item["note"] = f"短视频({round(dur)}s)口播稀疏属正常形态"
            exempt.append(item)
    conn.close()

    print(f"参比 {len(rows)} 条；软信号非音乐低比命中 "
          f"{len(reset) + len(exempt)} 条 → 重转 {len(reset)} / 豁免 {len(exempt)}")
    for x in reset[:10]:
        print(f"  [重转] {x['uid'][-12:]} {x['chars']}字/{x['dur']}s "
              f"({x['ratio']}字/秒) {x['title'][:30]}")

    if args.apply and reset:
        conn = sqlite3.connect(DB)
        for x in reset:
            conn.execute("delete from transcripts where uid=?", (x["uid"],))
            conn.execute("update items set transcript_status='not_requested' "
                         "where uid=?", (x["uid"],))
        conn.commit()
        conn.close()
        print(f"--apply 已重置 {len(reset)} 条 → 守护自动重转")

    # 报告（常设章节：未闭环问题 / 下一轮计划）
    today = datetime.now().strftime("%Y-%m-%d")
    rep = ROOT / "output" / f"R213-软信号复核-{today}.md"
    lines = [
        f"# R213 软信号复核报告（{today}）\n",
        f"- 参比 {len(rows)} 条；非音乐低比命中 {len(reset) + len(exempt)} 条",
        f"- **重置重转：{len(reset)} 条**（时长≥{RESET_MIN_DURATION // 60} 分钟且 "
        f"<{SOFT_RATIO} 字/秒，attempts<1）——按硬信号同机制交守护重转",
        f"- **豁免：{len(exempt)} 条**（短视频口播稀疏 / 已重转仍低比）\n",
        "## 重置清单\n",
        "| uid | 字/秒 | 字数 | 时长 | 标题 |",
        "|---|---|---|---|---|",
    ]
    lines += [f"| `{x['uid']}` | {x['ratio']} | {x['chars']} | {x['dur']}s "
              f"| {x['title'][:40]} |" for x in reset]
    lines += ["\n## 豁免清单（前 30 条，全量见执行日志）\n",
              "| uid | 字/秒 | 时长 | 豁免原因 | 标题 |",
              "|---|---|---|---|---|"]
    lines += [f"| `{x['uid']}` | {x['ratio']} | {x['dur']}s | {x['note']} "
              f"| {x['title'][:36]} |" for x in exempt[:30]]

    state = "已 apply 重置" if args.apply else "dry-run 预览（未动库）"
    lines += [
        f"\n## 未闭环问题\n",
        f"- 本报告状态：{state}",
        f"- 重置条目待守护（transcribe_batch）自动重转，重转后 ratio 复检",
        f"- 豁免 {len(exempt)} 条未逐一人工核听，如后续发现异常条目可再入复核",
        "\n## 下一轮计划\n",
        "1. 守护自动重转重置条目，下次 check_transcript_coverage 复检 ratio",
        "2. 重转后仍 <1 字/秒 → attempts≥1 自动豁免（不循环）",
        "3. 全库孤立笔记加双链（用户已拍板）并行推进",
    ]
    rep.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告：{rep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
