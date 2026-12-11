#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ASR 参数 A/B：现状 vs 段级静音门 vs +VAD 收紧（沙盒审计，只读不写库）。

背景（2026-12-11）：faster-whisper 1.2.1 BatchedInferencePipeline 官方
docstring 明确 log_prob_threshold / no_speech_threshold /
compression_ratio_threshold / condition_on_previous_text 在批量模式下
**Unused**——whisper 原生的「静音段过滤」在产线批量路径上完全失效，
BGM/噪声段幻觉全部流入正文（「口水就变干净」类问题的机制根源）。

三配置（产线同款路径，media 仅本地文件，不碰数据库）：
  A 现状       —— language/beam1/prompt/ngram3/batch16
  C = A+静音门 —— 段级后过滤：no_speech_prob>=0.6 且 avg_logprob<-1.0 丢段
                 （官方非批量语义；丢段只影响正文拼接，信号统计照收）
  D = C+VAD    —— vad_parameters(threshold=0.6, min_speech_duration_ms=500)

样本：本地有 mp4 的 ok短转(20~60字) / empty / 正常口播(>=100字) 各若干。
绝对值不可引用，只看配置间相对差异。
"""
import json
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import sqlite3

from transcribe_batch import PROMPT, load_model  # noqa: E402  产线同款模型加载

DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
MODEL = "large-v3"

N_BGM, N_EMPTY, N_OK = 8, 14, 15


def pick_sample():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    out = {"bgm": [], "empty": [], "ok": []}
    rows = conn.execute(
        "select i.native_id, i.title, t.status, t.chars from items i "
        "join transcripts t on t.uid=i.uid where t.status in ('ok','empty')"
    ).fetchall()
    for r in rows:
        if not (MEDIA / f"{r['native_id']}.mp4").exists():
            continue
        if r["status"] == "ok" and 20 <= r["chars"] <= 60 and len(out["bgm"]) < N_BGM:
            out["bgm"].append(dict(r))
        elif r["status"] == "empty" and len(out["empty"]) < N_EMPTY:
            out["empty"].append(dict(r))
        elif r["status"] == "ok" and r["chars"] >= 100 and len(out["ok"]) < N_OK:
            out["ok"].append(dict(r))
    conn.close()
    return out


def transcribe(model, path, title, *, variant):
    kwargs = dict(language="zh", beam_size=1, initial_prompt=PROMPT,
                  no_repeat_ngram_size=3)
    if variant in ("C", "D"):
        # 显式钉住（批量模式下 temperature 只取首值、无回退；其余为官方
        # 语义值，虽然当前版本 unused，显式传入防未来版本行为漂移）
        kwargs.update(temperature=0.0, condition_on_previous_text=False,
                      log_prob_threshold=-1.0, no_speech_threshold=0.6,
                      compression_ratio_threshold=2.4)
    if variant == "D":
        kwargs["vad_parameters"] = {"threshold": 0.6,
                                    "min_speech_duration_ms": 500}
    if variant == "E":
        # 中间档：只过滤零碎假语音段，不动置信度门槛（防误杀轻声开头）
        kwargs["vad_parameters"] = {"min_speech_duration_ms": 500}
    kwargs["batch_size"] = 16
    seg_iter, info = model.transcribe(str(path), **kwargs)
    kept, dropped, stats = [], [], []
    for s in seg_iter:
        nsp = float(getattr(s, "no_speech_prob", 0.0) or 0.0)
        lp = float(getattr(s, "avg_logprob", 0.0) or 0.0)
        stats.append((round(nsp, 2), round(lp, 2)))
        if variant in ("C", "D") and nsp >= 0.6 and lp < -1.0:
            dropped.append((round(s.start or 0), (s.text or "")[:24]))
            continue
        kept.append(s.text or "")
    return "".join(kept).strip(), float(info.duration or 0), dropped, stats


def main():
    sample = pick_sample()
    total = sum(len(v) for v in sample.values())
    print(f"样本：BGM短转 {len(sample['bgm'])} / empty {len(sample['empty'])} / "
          f"正常口播 {len(sample['ok'])}，共 {total} 条\n")
    model = load_model(MODEL, 8)
    results = []
    for group, items in sample.items():
        for it in items:
            path = MEDIA / f"{it['native_id']}.mp4"
            row = {"native_id": it["native_id"], "group": group,
                   "db_status": it["status"], "db_chars": it["chars"],
                   "title": (it["title"] or "")[:26]}
            for variant in ("A", "D", "E"):
                t0 = time.time()
                try:
                    text, dur, dropped, stats = transcribe(model, path, it["title"],
                                                           variant=variant)
                    row[f"chars_{variant}"] = len(text)
                    row[f"text_{variant}"] = text[:120]
                    row[f"drop_{variant}"] = len(dropped)
                    if dropped:
                        row[f"dropped_seg_{variant}"] = dropped[:3]
                    row["dur"] = round(dur)
                    row["sec"] = round(time.time() - t0, 1)
                except Exception as exc:
                    row[f"err_{variant}"] = f"{type(exc).__name__}: {exc}"[:80]
            results.append(row)
            print(json.dumps(row, ensure_ascii=False))
    out = ROOT / "output" / "asr-ab-20261211.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"\n明细已写 {out}")
    # 汇总：翻转与回归
    for row in results:
        a, c, d = row.get("chars_A", -1), row.get("chars_D", -1), row.get("chars_E", -1)
        flips = []
        if a > 0 and a <= 20 and c > 20:
            flips.append("A空→C有")
        if a > 20 and 0 < c <= 20:
            flips.append("A有→C空")
        if c > 20 and 0 < d <= 20:
            flips.append("C有→D空")
        mark = " ".join(flips)
        print(f"{row['native_id']} [{row['group']}] A{a} C{c} D{d} "
              f"dropD{row.get('drop_D', 0)} {mark} "
              f"{row['title']}")


if __name__ == "__main__":
    main()
