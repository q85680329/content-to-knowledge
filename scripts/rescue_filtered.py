#!/usr/bin/env python
"""定向救援：把 transcript_status='filtered' 的条目重新转录。

为什么需要这个脚本
------------------
`filtered` 名义上是「价值过滤剔除」，但 2026-12-08 核查发现这批条目的
`transcripts.error` 全是「取地址失败（风控限流或接口异常，可重试）」——
也就是说它们**从未被读过**，只是下载失败后被按标题判了低价值。
（「素材卷 293 / 弃权 87 / 判死 19 / 主卷 10，共 409 条」是 2026-12-08 的历史值；
2026-12-09 两轮救援后 `filtered` 仅剩 30 条图文/无媒体，见
`docs/rescue-filtered-20261209.md` 与 `docs/backfill-124-20261209.md`。）

`transcribe_batch.py` 捡不起来这批：
  1. `pick_items` 只选 `transcript_status='not_requested'`
  2. 还要求 keep_status 不为 drop，而素材卷那批正是 drop
所以单开一条通道：**本地已有视频文件就直接转**，不取地址、不碰风控。

不做的事
--------
不重新判定、不写 keep_status。转完只更新 transcripts 与 items.transcript_status，
判定留给 `redecide_stale.py`（口径唯一来源是 decision_policy）。

用法
----
  python scripts/rescue_filtered.py --dry-run          # 只看清单
  python scripts/rescue_filtered.py --layer asset      # 只救素材卷那 293 条
  python scripts/rescue_filtered.py --limit 20         # 先试 20 条
  python scripts/rescue_filtered.py --max-minutes 120  # 限时
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import store  # noqa: E402
from core.hallucination import detect_segments  # noqa: E402
from core.transcript_clean import clean_transcript  # noqa: E402
from config.settings import load_settings  # noqa: E402
from transcribe_batch import load_model, transcribe_file  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
MIN_FILE_BYTES = 20000        # 小于这个多半是坏文件/占位，转了也是空


def log(msg: str) -> None:
    print(msg, flush=True)


def pick(conn: sqlite3.Connection, layer: str, limit: int) -> tuple[list[dict], list[dict]]:
    """返回 (可救, 本地缺文件)。

    本地缺 mp4 的多为图文 / 无媒体：图文本来就没有「转录」这一步，
    `filtered` 只是标签陈旧，不影响判定与卷，**不需要重扫地址**
    （2026-12-09 已证伪，见 `docs/rescue-filtered-20261209.md`）。
    """
    sql = """select uid, native_id, title, media_kind, decision_layer, decision_status,
                    keep_status, keep_score
             from items
             where transcript_status = 'filtered'"""
    params: list[object] = []
    if layer and layer != "all":
        sql += " and decision_layer = ?"
        params.append(layer)
    sql += " order by keep_score desc, uid"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    ready, missing = [], []
    for r in rows:
        p = MEDIA / f"{r['native_id']}.mp4"
        if p.exists() and p.stat().st_size >= MIN_FILE_BYTES:
            r["path"] = p
            ready.append(r)
        else:
            missing.append(r)
    return (ready[:limit] if limit else ready), missing


def main() -> int:
    ap = argparse.ArgumentParser(description="重新转录 filtered 条目（本地已有视频）")
    ap.add_argument("--limit", type=int, default=0, help="本次最多转多少条（0=不限）")
    ap.add_argument("--layer", default="all",
                    choices=["all", "core", "asset", "review", "excluded"],
                    help="只救某一层")
    ap.add_argument("--model", default="", help="whisper 模型，缺省取配置")
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--max-minutes", type=float, default=0, help="本批时间上限，0=不限")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    ready, missing = pick(conn, args.layer, args.limit)

    total_filtered = conn.execute(
        "select count(*) c from items where transcript_status='filtered'").fetchone()["c"]
    log(f"filtered 共 {total_filtered} 条｜本地有文件 {len(ready)} 条｜缺文件 {len(missing)} 条")
    if missing:
        log(f"  缺 mp4 的 {len(missing)} 条多为图文/无媒体，图文本无转录步骤，不需重扫地址")
    if not ready:
        log("没有可救的条目")
        conn.close()
        return 0

    est = len(ready) * 25 / 60
    log(f"本次目标 {len(ready)} 条，预计 {est:.0f} 分钟\n")
    for r in ready[:8]:
        log(f"  [{r['decision_layer']}/{r['decision_status']}] sc={r['keep_score']} "
            f"{r['path'].name} {r['title'][:34]}")
    if len(ready) > 8:
        log(f"  ... 其余 {len(ready) - 8} 条")

    if args.dry_run:
        log("\n[dry-run] 未执行转录")
        conn.close()
        return 0

    model_name = args.model or load_settings().transcription_whisper_model or "large-v3"
    model = load_model(model_name, args.threads or 0)

    started = time.time()
    ok = empty = failed = 0
    streak = 0
    for i, r in enumerate(ready, 1):
        if args.max_minutes and (time.time() - started) / 60 > args.max_minutes:
            log(f"  达到时间上限，停止（已处理 {i - 1}/{len(ready)}）")
            break
        tick = time.time()
        try:
            text, duration, segs = transcribe_file(
                model, r["path"], r["title"] or "", prompt_mode="hotwords")
            status = "ok" if len(text) > 20 else "empty"
            halluc = detect_segments(segs, batched=getattr(model, "_is_batched", False))
            if status == "ok":
                cleaned = clean_transcript(text)
                if cleaned.changed:
                    text = cleaned.text
            ts_payload = ""
            if status == "ok":
                ts_payload = json.dumps(
                    [[round(s.start, 1), round(s.end, 1), s.text.strip()]
                     for s in segs if s.text and s.text.strip()],
                    ensure_ascii=False, separators=(",", ":"))
            store.save_transcript(
                conn, uid=r["uid"], native_id=r["native_id"], text=text,
                duration=duration, model=model_name, status=status,
                halluc_status=halluc.status if status == "ok" else "",
                halluc_note=halluc.note if status == "ok" else "",
                ts_segments=ts_payload)
            # 纪律：循环里调 LLM/ASR 必须每条 commit，否则堵 _log_call
            conn.commit()
            streak = 0
            if status == "ok":
                ok += 1
            else:
                empty += 1
            log(f"  [{i}/{len(ready)}] {duration:.0f}s → {len(text)} 字 "
                f"({time.time() - tick:.0f}s) {r['title'][:28]}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            streak += 1
            store.save_transcript(
                conn, uid=r["uid"], native_id=r["native_id"], text="", duration=0.0,
                model=model_name, status="failed", error=f"{type(exc).__name__}: {exc}")
            conn.commit()
            log(f"  [{i}/{len(ready)}] 失败 {type(exc).__name__}: {str(exc)[:60]}")
            if streak >= 5:
                log("  连续失败 5 次，中止")
                break

    log(f"\n完成：有正文 {ok} 条 / 空 {empty} 条 / 失败 {failed} 条，"
        f"用时 {(time.time() - started) / 60:.1f} 分钟")
    log("下一步：跑 redecide_stale.py --apply 让判定跟上新转录")
    conn.close()
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
