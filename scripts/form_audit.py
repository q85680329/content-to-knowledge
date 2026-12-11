"""全库形态审计（只读，不写库、不改判定）。

回答三个问题：
  1. 按"此刻能用的证据"算，全库六形态各多少条、当前被判到哪一层；
  2. 哪些条目卡在"决策层原始字门槛"与"卷层有效字门槛"的夹缝里（同一批
     条目两个相反结论）；
  3. 形态 × 判定层的交叉表，用来定下一步改判的取值范围。

用法：
    python scripts/form_audit.py                # 打印摘要
    python scripts/form_audit.py --json out.json  # 同时落盘明细
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.forms import (  # noqa: E402
    FORMS, FORM_V_FRAME, FORM_V_OCR, fingerprint, from_row,
)
from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402
from core.evidence import MIN_OCR_EVIDENCE, ocr_evidence_chars  # noqa: E402
from core.decision_policy import RAW_MIN_OCR_CHARS  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def load_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """一次取全库：形态判定要的就是这些字段，别在循环里查库。"""
    return conn.execute("""
        select i.uid, i.native_id, i.title, i.media_kind, i.ocr_text,
               i.keyframe_status, i.image_urls, i.cover_url, i.bucket,
               i.decision_layer as dl, i.decision_status as ds,
               i.reason_codes, i.keep_status, i.keep_score,
               i.transcript_status,
               t.text as transcript_text, t.polished
        from items i
        left join transcripts t
               on t.uid = i.uid and t.status = 'ok' and t.chars > 0
    """).fetchall()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="", help="明细落盘路径")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = load_rows(conn)
    print(f"全库 {len(rows)} 条\n")

    forms: Counter = Counter()
    layer_of: dict[str, Counter] = defaultdict(Counter)
    in_main: dict[str, int] = Counter()   # core/keep —— 主卷
    in_hold: dict[str, int] = Counter()   # review/hold —— 弃权卷（进 ima 但不进主卷）
    detail: list[dict] = []

    for r in rows:
        f = from_row(r)
        forms[f.name] += 1
        key = f"{r['dl']}/{r['ds']}"
        layer_of[f.name][key] += 1
        # 两个口径必须分开报：review/hold 虽在 in_volume_where 里（进弃权卷），
        # 但它就是"没判下来"，和 core/keep 混成一个"进卷率"会掩盖问题。
        if key == "core/keep":
            in_main[f.name] += 1
        elif key == "review/hold":
            in_hold[f.name] += 1
        detail.append({
            "uid": r["uid"], "native_id": r["native_id"],
            "title": (r["title"] or "")[:80],
            "form": f.name, "speech": f.speech_chars, "ocr": f.ocr_chars,
            "pending": f.pending, "layer": r["dl"], "status": r["ds"],
            "reason_codes": r["reason_codes"] or "",
            "fingerprint": fingerprint(f, r["keyframe_status"]),
        })

    print("=== 形态分布（按当前证据现算，不看 media_kind 快照）===")
    print(f"  {'形态':<10}{'条数':>6}{'主卷':>6}{'主卷率':>8}{'待复核':>7}  主要判定层")
    for name in FORMS:
        n = forms.get(name, 0)
        if not n:
            continue
        main = in_main.get(name, 0)
        hold = in_hold.get(name, 0)
        top = ", ".join(f"{k}={v}" for k, v in layer_of[name].most_common(2))
        rate = f"{main / n * 100:.1f}%" if n else "-"
        print(f"  {name:<10}{n:>6}{main:>6}{rate:>8}{hold:>7}  {top}")

    # ② 门槛夹缝：决策层看原始字（>=100），卷层看有效字（>=20）
    gap = []
    for r in rows:
        ocr = r["ocr_text"] or ""
        raw = len(ocr.strip())
        eff = ocr_evidence_chars(ocr)
        speech = effective_chars(strip_boilerplate(
            (r["polished"] or r["transcript_text"]) or "")[0])
        if eff >= MIN_OCR_EVIDENCE and raw < RAW_MIN_OCR_CHARS:
            gap.append({
                "native_id": r["native_id"], "title": (r["title"] or "")[:60],
                "layer": f"{r['dl']}/{r['ds']}",
                "ocr_raw": raw, "ocr_eff": eff, "speech": speech,
                "has_speech": speech >= 40,
            })
    print(f"\n=== 夹缝条目：OCR 有效字≥{MIN_OCR_EVIDENCE} 但原始字<{RAW_MIN_OCR_CHARS} ===")
    print(f"  共 {len(gap)} 条（决策层判「无证据」，卷层判「有可核验正文」）")
    print(f"  其中口播也够（>=40 字，属纯门槛失效）：{sum(1 for g in gap if g['has_speech'])} 条")
    for k, v in Counter(g["layer"] for g in gap).most_common():
        print(f"    {k:<16}{v}")
    print("  样例：")
    for g in gap[:8]:
        print(f"    {g['native_id'][-13:]} {g['layer']:<16} 原始{g['ocr_raw']:4d} 有效{g['ocr_eff']:5d} {g['title'][:32]}")

    # ③ 判定层 × 形态交叉表
    print("\n=== 判定层 × 形态 ===")
    layers = sorted({f"{r['dl']}/{r['ds']}" for r in rows})
    head = "  " + "层".ljust(18) + "".join(f"{f:>10}" for f in FORMS if forms.get(f))
    print(head)
    for key in layers:
        cells = "".join(
            f"{layer_of[f].get(key, 0):>10}" for f in FORMS if forms.get(f)
        )
        print(f"  {key:<18}{cells}")

    # ④ 待补证据的条目：跑完关键帧会变成什么，取决于抽帧结果
    pend = [d for d in detail if d["pending"]]
    print(f"\n=== 证据待补（V_FRAME）{len(pend)} 条 ===")
    print("  这些条目关键帧抽完后会自动变成 V_OCR（有字）或 V_SILENT（真无字），")
    print("  现在**不得**写入任何终态判定。")
    for k, v in Counter(d["layer"] for d in pend).most_common():
        print(f"    {k:<16}{v}")

    # ⑤ 用新形态喂给现有 decide()，看会不会有别的问题（只统计形态，不改判定）
    zero = [r for r in rows if not (r["media_kind"] or "").strip()]
    if zero:
        print(f"\n! media_kind 为空 {len(zero)} 条，形态判 UNKNOWN（无补证据通道）")

    if args.json:
        out = Path(args.json)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "total": len(rows),
            "forms": dict(forms),
            "in_main": dict(in_main),
            "in_hold": dict(in_hold),
            "layer_of_form": {k: dict(v) for k, v in layer_of.items()},
            "threshold_gap": gap,
            "pending": [d["native_id"] for d in pend],
            "detail": detail,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n明细已写出：{out}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
