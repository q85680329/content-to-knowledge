#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P10 信号侧预筛探针（只读，2026-12-20）：在转录**之前**用声学信号筛掉铁定无口播的条目。

【为什么是只读探针，而不是接进转录队列】
R273 的 37 条实测（`output/audit-run-20261220.md` §15 + `output/asr-ab-20261211.json`）
给出两个硬约束，决定了本脚本的边界：

1. **段级静音门在批量模式下失效**（no_speech_prob/avg_logprob 恒为默认值）→
   那条路走不通；但**改 whisper 参数也是负收益**（D 配置偏差 28.5 > 现状 18.3，
   还丢 199 字真口播）。所以不动产线参数。
2. **BGM 幻觉不是声学静音**：实测 37 条里，empty 组 14 条有 13 条音量正常
   （mean_volume -6.9~-21.4dB，与正常口播组完全重叠），只有 1 条是全片静音
   （mean=-91dB、静音比 0.99）——而那条本来 db=0/A=0，筛掉它**没有任何收益**。
   → 结论：**信号侧预筛对"减轻 BGM 幻觉"几乎无能为力**，它只能抓"全片静音"
   这种极端情况，且这类条目本就没正文。

因此本脚本的定位是：
- 提供**只读**的声学信号分析工具（时长/静音比/音量），供人工复核"是否值得转录"；
- 用保守阈值（全片静音）标记**铁定无口播**的条目，输出清单给人过目；
- **不写库、不接转录队列、不改参数、不重转存量**——是否落地由用户看过清单后拍板。

【安全边界】
- 默认 dry-run，只分析与打印；`--apply` 也只写一份 JSON 清单到 output/，不碰 catalog.sqlite3。
- 只调用本地 ffmpeg/ffprobe，不联网、不调模型。
- 阈值单一来源在 THRESHOLDS，守卫 Q277 钉住，防回潮。

用法
----
    python scripts/audit/signal_prefilter_probe.py                 # 分析 37 条实测样本，出清单
    python scripts/audit/signal_prefilter_probe.py --native-id ID  # 分析单条
    python scripts/audit/signal_prefilter_probe.py --all-media     # 扫全部 media/*.mp4（慢）
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MEDIA = ROOT / "media"
AB_JSON = ROOT / "output" / "asr-ab-20261211.json"
OUT = ROOT / "output" / "signal-prefilter-report-20261220.json"

# 保守阈值：只标记"全片静音"这种铁定无口播的条目。
# 实测依据：37 条样本里只有 1 条命中（mean=-91dB、sil=0.99），
# 且其 db=0/A=0——说明这类筛选收益极低，绝不可放宽到正常音量区间
# （empty 组 mean -6.9~-21.4dB 与 ok 组重叠，放宽必误杀真口播）。
THRESHOLDS = {
    "silence_ratio_min": 0.90,   # 静音占比 ≥90%
    "mean_volume_max_db": -60.0,  # 或平均音量 ≤-60dB（近全静音）
    "min_duration_sec": 1.0,     # 短于 1s 的片段无口播价值（防零时长误判）
}


class FfmpegMissing(RuntimeError):
    pass


def _run_ffmpeg(path: Path, timeout: int = 120) -> str:
    """单次解码同时拿 silencedetect 与 volumedetect 的 stderr。"""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
           "-af", f"silencedetect=noise=-35dB:d=0.3,volumedetect",
           "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as exc:  # pragma: no cover - 环境相关
        raise FfmpegMissing("ffmpeg 不在 PATH") from exc
    return r.stderr or ""


def analyze_audio(path: Path, timeout: int = 120) -> dict:
    """返回一条音频的声学特征。只读，不联网、不写库。"""
    s = _run_ffmpeg(path, timeout=timeout)
    dur = 0.0
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", s)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", s)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", s)]
    sil = sum(e - st for st, e in zip(starts, ends))
    if len(starts) > len(ends):
        sil += max(0.0, dur - starts[-1])
    sil_ratio = sil / dur if dur > 0 else 0.0
    mv = re.search(r"mean_volume: (-?[\d.]+) dB", s)
    mean_v = float(mv.group(1)) if mv else None
    mx = re.search(r"max_volume: (-?[\d.]+) dB", s)
    max_v = float(mx.group(1)) if mx else None
    return {
        "duration_sec": round(dur, 1),
        "silence_sec": round(sil, 1),
        "silence_ratio": round(sil_ratio, 3),
        "silence_segments": len(starts),
        "mean_volume_db": mean_v,
        "max_volume_db": max_v,
    }


def is_no_speech(features: dict) -> tuple[bool, str]:
    """铁定无口播判据。返回 (是否命中, 命中原因)。阈值单一来源 THRESHOLDS。"""
    if features["duration_sec"] < THRESHOLDS["min_duration_sec"]:
        return True, "时长过短"
    if features["silence_ratio"] >= THRESHOLDS["silence_ratio_min"]:
        return True, f"静音占比 {features['silence_ratio']:.2f}"
    mv = features.get("mean_volume_db")
    if mv is not None and mv <= THRESHOLDS["mean_volume_max_db"]:
        return True, f"平均音量 {mv}dB"
    return False, ""


def load_sample() -> list[dict]:
    """37 条实测样本（native_id/group/db_chars/chars_A）。"""
    if not AB_JSON.exists():
        return []
    return json.loads(AB_JSON.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="P10 信号侧预筛探针（只读）")
    ap.add_argument("--native-id", help="只分析单条 native_id")
    ap.add_argument("--all-media", action="store_true", help="扫全部 media/*.mp4")
    ap.add_argument("--apply", action="store_true",
                    help="写 JSON 清单到 output/（仍不碰数据库）")
    args = ap.parse_args()

    if args.native_id:
        targets = [{"native_id": args.native_id, "group": "single",
                    "db_chars": None, "chars_A": None}]
    elif args.all_media:
        targets = [{"native_id": p.stem, "group": "all", "db_chars": None,
                    "chars_A": None}
                   for p in sorted(MEDIA.glob("*.mp4"))]
    else:
        targets = load_sample()
        if not targets:
            print(f"找不到实测样本 {AB_JSON}，改用 --native-id 或 --all-media")
            return 1

    rows: list[dict] = []
    hits = 0
    for t in targets:
        nid = str(t["native_id"])
        path = MEDIA / f"{nid}.mp4"
        if not path.exists():
            continue
        try:
            feat = analyze_audio(path)
        except Exception as exc:  # noqa: BLE001
            print(f"  {nid} 分析失败：{type(exc).__name__}: {exc}")
            continue
        no_speech, reason = is_no_speech(feat)
        if no_speech:
            hits += 1
        row = {
            "native_id": nid,
            "group": t.get("group"),
            "title": (t.get("title") or "")[:40],
            "db_chars": t.get("db_chars"),
            "chars_A": t.get("chars_A"),
            **feat,
            "no_speech": no_speech,
            "reason": reason,
        }
        rows.append(row)
        flag = f"  ← 无口播（{reason}）" if no_speech else ""
        print(f"  [{row['group'] or '-':6}] {nid[-10:]} dur={feat['duration_sec']:7.1f}s "
              f"sil={feat['silence_ratio']:.2f} mean={feat['mean_volume_db']}dB "
              f"db={row['db_chars']} A={row['chars_A']}{flag}")

    print(f"\n分析 {len(rows)} 条，标记铁定无口播 {hits} 条")
    print("注意：BGM 幻觉不是声学静音（empty 组 13/14 音量正常），"
          "本预筛只抓全片静音，对减轻 BGM 幻觉收益极低——详见脚本 docstring。")
    if args.apply:
        OUT.write_text(json.dumps(
            {"thresholds": THRESHOLDS, "total": len(rows), "hits": hits,
             "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"清单已写 {OUT.relative_to(ROOT)}（只读，未碰数据库）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
