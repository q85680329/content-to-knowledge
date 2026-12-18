# -*- coding: utf-8 -*-
"""修复存量卡带（ASR 无限循环）转写稿。

背景（2026-12-07 用户：卡带光折叠不够，要从根上解决）：
- 批量推理没有温度回退、没有压缩比检测、condition_on_previous_text 硬编码 False
  —— 一旦进循环就一路循环到底；
- `transcribe_batch` 现已加 no_repeat_ngram_size=3（唯一在批量路径生效的刹车），
  实测同一条卡带稿 6057 字 → 4942 字且循环消失；
- 但存量 96 条是旧参数转的，音频转完即删（--rm-media），只能重新取地址下载。
  实测 12-04 扫回的 CDN 地址在 12-07 仍可用，所以能修。

安全：
- 默认 dry-run，只报告；
- `--apply` + `--confirm-repair` 双开关才写库，写前自动备份；
- 每条独立 commit（长事务会挡住 _log_call 的连接）；
- 新稿若**仍然卡带**则放弃、保留旧稿（宁可不修，不换一版同样有问题的）；
- 改稿后把摘要标 needs_rewrite，由守护重生成（不在这里直接调 LLM）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.hallucination import detect_segments, detect_text  # noqa: E402
from core.transcript_clean import clean_transcript  # noqa: E402
from scripts.transcribe_batch import (  # noqa: E402
    MEDIA, download_one, load_model, transcribe_file,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"
LOOP_MARKERS = ("连续重复", "卡带", "同一句连说")


def log(msg: str) -> None:
    print(msg, flush=True)


def has_loop(flags: list[str]) -> bool:
    return any(any(m in f for m in LOOP_MARKERS) for f in flags)


def pick(conn: sqlite3.Connection, limit: int, only: str) -> list[sqlite3.Row]:
    """选出「真正卡带」的条目。

    判据用 detect_text 现算，而不是看 halluc_note：库里 48 条卡带有一半
    hallucl_note 是空的（R30 加短语规则之前转的，从没跑过新检测），
    按 note 筛只能捞到 25 条。
    """
    rows = conn.execute(
        """select i.uid, i.native_id, i.title, i.play_urls, i.bucket, i.platform,
                  t.text, t.halluc_note, t.polish_status
           from items i join transcripts t on t.uid = i.uid
           where t.status='ok' and t.text != ''
           order by length(t.text) desc"""
    ).fetchall()
    out = []
    for r in rows:
        if only and only not in r["uid"] and only not in r["native_id"]:
            continue
        if has_loop(detect_text(r["text"] or "", r["platform"]).flags):
            out.append(r)
    return out[:limit] if limit else out


def repair_one(conn, model, row, tmp: Path) -> tuple[str, str]:
    """返回 (结果, 说明)。结果 ∈ fixed / skipped / failed。"""
    native = row["native_id"]
    local = MEDIA / f"{native}.mp4"
    if local.exists():
        path = local
        log(f"  · 用本地视频 {path.name}")
    else:
        urls = json.loads(row["play_urls"] or "[]")
        if not urls:
            return "skipped", "无播放地址且本地无视频"
        path = tmp / f"{native}.mp4"
        size = download_one(urls, path)
        log(f"  · 下载 {size // 1024} KB")
        if not size:
            return "skipped", "播放地址全部失效"

    text, duration, segs = transcribe_file(model, path, row["title"] or "")
    if not text.strip():
        return "failed", "新稿为空"
    batched = bool(getattr(model, "_is_batched", False))
    halluc = detect_segments(segs, batched=batched)
    log(f"  · 旧 {len(row['text'])} 字 → 新 {len(text)} 字，"
        f"时长 {duration:.0f}s，flags={halluc.flags or '无'}")
    if has_loop(halluc.flags):
        return "skipped", f"新稿仍卡带：{halluc.note[:60]}"

    cleaned = clean_transcript(text)
    if cleaned.changed:
        text = cleaned.text
        log(f"  · 净化：{cleaned.summary()}")

    ts_payload = json.dumps(
        [[round(s.start, 1), round(s.end, 1), s.text.strip()]
         for s in segs if s.text and s.text.strip()],
        ensure_ascii=False, separators=(",", ":"),
    )
    store.save_transcript(
        conn, uid=row["uid"], native_id=native, text=text, duration=duration,
        model="large-v3", status="ok",
        halluc_status=halluc.status, halluc_note=halluc.note, ts_segments=ts_payload,
    )
    # 摘要基于旧正文，必须重生成；只打标记，不动正文（正文归摘要脚本）
    conn.execute(
        "update summaries set needs_rewrite=1 where uid=?", (row["uid"],)
    )
    store.log_event(
        conn, "transcribe", row["uid"],
        f"卡带修复 {len(row['text'])}→{len(text)} 字", ok=True,
    )
    conn.commit()
    return "fixed", f"{len(row['text'])}→{len(text)} 字"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="最多处理几条（0=全量）")
    ap.add_argument("--uid", default="", help="只处理含该串的条目")
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--confirm-repair", action="store_true", help="二次确认")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = pick(conn, args.limit, args.uid)
    log(f"待修卡带条目 {len(rows)} 条"
        f"{'（dry-run，不写库）' if not args.apply else '（写库）'}")
    if not rows:
        conn.close()
        return 0

    if args.apply:
        if not args.confirm_repair:
            log("✗ 写库需要同时给 --apply 与 --confirm-repair")
            conn.close()
            return 2
        bak = ROOT / "backups" / f"catalog.sqlite3.bak-loopfix-{time.strftime('%Y%m%d-%H%M%S')}"
        store.backup_database(DB, bak)
        log(f"✓ 备份 {bak}（{bak.stat().st_size / 1048576:.1f} MB）")
    else:
        # dry-run 不转写，没必要占 15s 加载模型
        for row in rows:
            local = MEDIA / f"{row['native_id']}.mp4"
            urls = json.loads(row["play_urls"] or "[]")
            tag = "本地有视频" if local.exists() else (
                f"{len(urls)} 个地址待试" if urls else "无音频，只能渲染层折叠")
            log(f"  · {row['uid']} [{row['bucket'] or ''}] "
                f"{len(row['text'])} 字 | {tag}")
        conn.close()
        return 0

    model = load_model("large-v3", 4)
    tmp = Path(tempfile.mkdtemp(prefix="repair-"))
    stat = {"fixed": 0, "skipped": 0, "failed": 0}
    details: list[str] = []
    tick = time.time()
    for i, row in enumerate(rows, 1):
        log(f"[{i}/{len(rows)}] {row['uid']} [{(row['bucket'] or '')}] "
            f"{(row['title'] or '')[:36]}")
        try:
            if args.apply:
                result, note = repair_one(conn, model, row, tmp)
            else:
                # dry-run：只验证能否拿到音频，不转写（省时间）
                local = MEDIA / f"{row['native_id']}.mp4"
                if local.exists():
                    result, note = "skipped", "dry-run（本地有视频，可修）"
                else:
                    urls = json.loads(row["play_urls"] or "[]")
                    result, note = ("skipped", f"dry-run（{len(urls)} 个地址待试）")
        except Exception as exc:  # noqa: BLE001
            result, note = "failed", f"{type(exc).__name__}: {exc}"
            log(f"  ✗ {note}")
        stat[result] += 1
        details.append(f"| {row['uid']} | {result} | {note} |")
        if (MEDIA / f"{row['native_id']}.mp4").exists() is False:
            p = tmp / f"{row['native_id']}.mp4"
            if p.exists():
                p.unlink(missing_ok=True)

    log(f"\n完成：修好 {stat['fixed']} / 跳过 {stat['skipped']} / 失败 {stat['failed']}"
        f"，用时 {(time.time() - tick) / 60:.1f} 分钟")
    if args.apply:
        report = ROOT / "output" / f"transcript-repair-{time.strftime('%Y%m%d-%H%M%S')}.md"
        report.write_text(
            "# 卡带转写修复\n\n| uid | 结果 | 说明 |\n|---|---|---|\n"
            + "\n".join(details) + "\n", encoding="utf-8",
        )
        log(f"报告 {report}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
