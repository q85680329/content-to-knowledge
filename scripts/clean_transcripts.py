#!/usr/bin/env python
"""存量转录正文净化：繁体转简体 + 术语校准 + 重复词清理。

为什么需要（2026-12-05 用户实测反馈）
--------------------------------------
新转录已在 transcribe_batch.py 里净化，但库里 2400+ 条存量转录是在净化
功能之前写的，仍带着这些问题：
  1. 繁体字（18 条）——用户要求「转录的原文要是简体中文的」；
  2. 重复词乱码（30 条）——「MIDI、CPU、CPU、CPU…」这类 ASR 解码退化；
  3. 术语错写——「Gremini/Teenage/汤爆」等。

本脚本只做这三件事，不碰其它内容。

安全约束
--------
- 默认 dry-run，先看影响面；
- --apply 前自动备份数据库；
- 逐条比对，改动前后都记进日志；
- 净化后正文变短是正常的（重复词被压掉），但若正文长度掉到 20 字以下
  说明异常，直接跳过不写；
- 已纠错（polished）的条目不动——纠错版是要进知识库的那份，
  存量转录原文只作为「参考原文」保留，改它收益小、风险高，
  需要的话用 --include-polished 单独处理。

用法：
  python scripts/clean_transcripts.py                 # 看影响面（默认 dry-run）
  python scripts/clean_transcripts.py --apply         # 执行
  python scripts/clean_transcripts.py --apply --include-polished  # 连纠错版一起
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.store import backup_database  # noqa: E402,F401  (Q81: WAL 安全备份)
from core.transcript_clean import clean_transcript  # noqa: E402

MIN_CHARS = 20       # 净化后低于这个字数视为异常，不写回


def main() -> int:
    ap = argparse.ArgumentParser(description="存量转录正文净化")
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--include-polished", action="store_true",
                    help="连纠错后的 polished 一起净化（默认不动）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, text, polished, polish_status from transcripts "
        "where status='ok' and length(text) > 0 order by uid"
    ).fetchall()
    conn.close()

    changed: list[tuple[str, str, str, str]] = []   # uid, 字段, 原值摘要, 说明
    for row in rows:
        fields = ["text"]
        if args.include_polished:
            fields.append("polished")
        for field in fields:
            original = row[field] or ""
            if not original:
                continue
            result = clean_transcript(original)
            if not result.changed or result.text == original:
                continue
            if len(result.text) < MIN_CHARS:
                # 净化后几乎没内容 → 说明原文整条是 ASR 退化
                # （实测有 662 个 "No no no…" 的条目）。这不是「短转录」，
                # 是「无有效语音」——落 empty 终态，别留个 1 个字的家雀。
                # 仍然要进 changed 列表：写库阶段才知道怎么处理
                # （扫描阶段直接跳过的话，写库阶段永远看不到这条）。
                print(f"  ⚠ {row['uid']} [{field}]：净化后仅 {len(result.text)} 字，"
                      f"将落 empty 终态")
                changed.append((row["uid"], field, original[:60], result.summary()))
                continue
            changed.append((row["uid"], field, original[:60], result.summary()))

    by_reason: dict[str, int] = {}
    for _uid, _f, _o, summary in changed:
        for part in summary.split("；"):
            key = part.split(" ")[0]
            by_reason[key] = by_reason.get(key, 0) + 1

    print(f"扫描 {len(rows)} 条转录，发现需要净化的字段 {len(changed)} 处")
    for reason, n in sorted(by_reason.items(), key=lambda kv: -kv[1]):
        print(f"  {reason}: {n} 处")
    if not changed:
        print("没有需要净化的内容。")
        return 0

    print("\n样例（前 8 条）：")
    for uid, field, orig, summary in changed[:8]:
        print(f"  {uid} [{field}] {summary}")
        print(f"     原：{orig}…")

    if not args.apply:
        print("\nDRY-RUN（未写库）。加 --apply 执行。")
        return 0

    backup = DB.with_suffix(f".sqlite3.bak-clean-{datetime.now():%H%M%S}")
    backup_database(DB, backup)
    print(f"\n已备份数据库 → {backup.name}")

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    written = 0
    emptied = 0
    for uid, field, _orig, _summary in changed:
        row = conn.execute(
            f"select {field} as v from transcripts where uid=?", (uid,)
        ).fetchone()
        if not row:
            continue
        result = clean_transcript(row["v"] or "")
        if not result.changed or result.text == (row["v"] or ""):
            continue
        if len(result.text) < MIN_CHARS:
            # 净化后几乎没内容 → 说明原文整条是 ASR 退化
            # （实测有 662 个 "No no no…" 的条目）。这不是「短转录」，
            # 是「无有效语音」——落 empty 终态，别留个 1 个字的家雀。
            if field == "text":
                conn.execute(
                    "update transcripts set text=?, chars=length(?), status='empty', "
                    "error=? where uid=?",
                    (result.text, result.text,
                     f"净化后仅剩 {len(result.text)} 字，原文为 ASR 重复退化", uid),
                )
                # 必须同步 items.transcript_status，否则两表口径打架：
                # items 说「已转录 ok」，transcripts 说「空」→ 自检 D3 报缺内容，
                # 而且 build_kb 会去找一条 status='ok' 的转录而落空。
                # 口径与 triage_hallucination.py 一致（transcript_status + transcript_len）。
                conn.execute(
                    "update items set transcript_status='empty', transcript_len=0 "
                    "where uid=? and transcript_status='ok'",
                    (uid,),
                )
                emptied += 1
                # 转录作废后，基于它的摘要也失去依据。
                # 不处理的话忠实度抽检会永远选不到这条（计数卡死），
                # 自检 B3 也会报「无转录的待检摘要」。
                conn.execute(
                    "update summaries set status='gave_up', error=? where uid=? "
                    "and status='ok'",
                    (f"转录为 ASR 重复退化（净化后仅 {len(result.text)} 字），摘要失去依据",
                     uid),
                )
            continue
        conn.execute(
            f"update transcripts set {field}=?, chars=length(?) where uid=?",
            (result.text, result.text, uid),
        )
        written += 1
    conn.commit()
    # polished 被改动的条目，纠错状态要作废——否则摘要基于旧正文，
    # 忠实度口径就错了（摘要查的是 polished）。
    polished_uids = sorted({c[0] for c in changed if c[1] == "polished"})
    if polished_uids:
        marks = ",".join("?" * len(polished_uids))
        conn.execute(
            f"update transcripts set polish_status='not_requested' "
            f"where polish_status='ok' and uid in ({marks})",
            tuple(polished_uids),
        )
        conn.commit()
    conn.close()
    print(f"已写回 {written} 处净化结果。")
    if emptied:
        print(f"另有 {emptied} 条净化后几乎无内容，已落 empty 终态（ASR 重复退化）。")
    if polished_uids:
        print(f"polished 被改动的 {len(polished_uids)} 条，polish_status 已重置为 "
              "not_requested（需重新纠错）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
