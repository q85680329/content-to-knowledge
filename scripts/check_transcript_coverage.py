"""R213:转写截断守卫——「154 分钟播客只转了前 27 分钟」类事故的检测。

借鉴 FrankyPaipai「会思考的收藏夹」#2 坑一:长音频转写可能只覆盖前段,
无人察觉。本项目 transcripts 已有 duration 与 ts_segments 字段,两层信号:

- **硬信号(A)**:ts_segments 段末时间 / duration < 0.7 且时长 > 60s
  **且 chars≥100(有实质口播)且 attempts=0(只转过一次)**
  → 前两个条件缺一不可:纯音乐/伴奏视频 ASR 只转出稀疏人声,段末
  自然靠前,那是「无口播」不是截断(实测 dry-run 15 条里 10 条是伴奏
  /金曲合集/影视剪辑配乐,重转也不会变);attempts 上限防「重转结果
  相同 → 再标记」的无限循环。命中者重置
  items.transcript_status='not_requested' + 删 transcripts 行,
  守护(transcribe_batch.pick_items)自动重捡重转。
- **软信号(B)**:chars/duration < 1.0 字/秒。纯音乐/伴奏/歌单类口播少
  是正常形态,不判截断(音乐豁免);非音乐类低比列入报告交人工判断
  (可能是无口播条目,faith 重判机制会处理)。

ts_segments 只覆盖长音频路径(实测 637/3490),其余条目只有软信号可用
——这是如实的数据边界,不是守卫缺陷。

用法:
    python scripts/check_transcript_coverage.py --dry-run  # 预览
    python scripts/check_transcript_coverage.py --apply    # 重置截断条目(先备份)
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config/state/catalog.sqlite3"

# 硬信号阈值:段末覆盖 < 70% 视为截断(留 30% 余量容忍时间戳边界误差)
COVER_MIN = 0.70
HARD_MIN_DURATION = 60.0     # 短于 1 分钟不判(边界噪声多)
# 软信号阈值:正常中文口播约 3-6 字/秒,<1 已明显偏低
SOFT_RATIO = 1.0
# 音乐豁免词:口播少是正常形态(伴奏/歌曲/歌单/合集/纯音乐/Instrumental)
MUSIC_WORDS = ("伴奏", "纯音乐", "歌曲", "歌单", "合集", "翻唱", "cover",
               "instrumental", "铃声", "音效", "白噪音", "助眠", "asmr")


def ts_coverage(ts_segments: str | None, duration: float) -> float | None:
    """段末时间/总时长。无有效段或时长非法返回 None。纯函数,pytest 覆盖。"""
    if not ts_segments or not duration or duration <= 0:
        return None
    try:
        segs = json.loads(ts_segments)
    except (ValueError, TypeError):
        return None
    if not isinstance(segs, list) or not segs:
        return None
    ends = []
    for s in segs:
        # 段格式 [start, end, text];容错 dict 形态
        if isinstance(s, (list, tuple)) and len(s) >= 2:
            try:
                ends.append(float(s[1]))
            except (TypeError, ValueError):
                pass
        elif isinstance(s, dict):
            try:
                ends.append(float(s.get("end") or s.get("end_time") or 0))
            except (TypeError, ValueError):
                pass
    return max(ends) / duration if ends else None


def is_music_like(title: str) -> bool:
    t = (title or "").lower()
    return any(w in t for w in MUSIC_WORDS)


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        bak = DB.with_suffix(
            f".sqlite3.bak-{datetime.now():%Y%m%d-%H%M}-pre-r213")
        shutil.copy2(DB, bak)
        print(f"备份: {bak}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select t.uid, t.chars, t.duration, t.ts_segments, t.attempts,"
        " i.title, i.transcript_status from transcripts t"
        " join items i on i.uid=t.uid"
        " where t.status='ok' and t.chars>0"
        " and t.duration is not null and t.duration>0"
        " and coalesce(i.keep_status,'') != 'drop'").fetchall()
    # B1 状态机:drop 条目不进知识库也不进重转队列(首次 apply 误重置
    # 3 条 drop 条目触发 B1,过滤后不会再犯)

    hard: list[dict] = []      # 截断实锤 → 重转
    soft: list[dict] = []      # 非音乐低比 → 报告交人工
    music_exempt = 0
    no_duration = 0
    retried = 0
    for r in rows:
        dur = float(r["duration"] or 0)
        if dur <= 0:
            no_duration += 1
            continue
        cov = ts_coverage(r["ts_segments"], dur)
        if (cov is not None and dur >= HARD_MIN_DURATION
                and cov < COVER_MIN):
            # 有实质口播才算截断嫌疑:纯音乐的稀疏人声不判(dry-run 实测
            # 15 条里 10 条是伴奏/金曲/配乐,chars<100 自然排除)
            if r["chars"] >= 100 and (r["attempts"] or 0) < 1:
                hard.append({"uid": r["uid"], "title": r["title"],
                             "dur": round(dur), "cov": round(cov, 2),
                             "chars": r["chars"]})
            elif (r["attempts"] or 0) >= 1:
                retried += 1    # 已重转过仍低覆盖 → 认定本就如此,不循环
            continue
        if r["chars"] / dur < SOFT_RATIO:
            if is_music_like(r["title"]):
                music_exempt += 1
            else:
                soft.append({"uid": r["uid"], "title": r["title"],
                             "dur": round(dur),
                             "ratio": round(r["chars"] / dur, 2),
                             "chars": r["chars"]})
    conn.close()

    print(f"参比 {len(rows)} 条(无时长 {no_duration} 条)")
    print(f"硬信号-截断实锤(覆盖<{COVER_MIN:.0%} 且 >{HARD_MIN_DURATION:.0f}s"
          f" 且 chars≥100 且未重转过): {len(hard)} 条"
          f"(已重转仍低覆盖 {retried} 条不循环)")
    for x in hard[:15]:
        print(f"  {x['uid'][-12:]} 覆盖{x['cov']:.0%} "
              f"{x['chars']}字/{x['dur']}s {x['title'][:28]}")
    print(f"软信号-非音乐低比(<{SOFT_RATIO}字/秒): {len(soft)} 条"
          f"(音乐类豁免 {music_exempt} 条)")
    for x in soft[:8]:
        print(f"  {x['uid'][-12:]} {x['ratio']}字/秒 "
              f"{x['chars']}字/{x['dur']}s {x['title'][:28]}")

    if args.apply and hard:
        conn = sqlite3.connect(DB)
        for x in hard:
            conn.execute("delete from transcripts where uid=?", (x["uid"],))
            conn.execute(
                "update items set transcript_status='not_requested' "
                "where uid=?", (x["uid"],))
        conn.commit()
        conn.close()
        print(f"--apply 已重置 {len(hard)} 条 → 守护自动重转")
    elif hard and not args.apply:
        print(f"(dry-run)确认后加 --apply 重置上述 {len(hard)} 条重转")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
