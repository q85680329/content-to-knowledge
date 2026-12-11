"""全库漏判扫描：按内容形态判断「应然证据」vs「实然证据」（2026-12-08）。

只读，不改库。按开源主流做法：先判内容形态，再按形态选证据链，
缺失模态不惩罚（无口播是形态特征，不是质量缺陷）。

形态与应然证据：
  - 视频+有口播 → 转录文本是主证据
  - 视频+无口播+有OCR → OCR 是主证据（界面/参数/字幕）
  - 图片+有OCR → OCR 是主证据（图文、谱面、参数表）
  - 图片/视频 全无文本 → 纯展示/纯演奏，文字层确实抓不到（另案：视频帧OCR）

对每条判「按形态本应可用、当前却弃权/排除」，输出漏判清单。
"""
from __future__ import annotations

import collections
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402
from core.evidence import ocr_evidence_chars, has_verifiable_body  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def form_of(media: str, speech: int, ocr: int) -> str:
    if media == "image":
        if ocr >= 20:
            return "图片+OCR"
        return "图片+无文本"
    if speech >= 40:
        return "视频+口播"
    if ocr >= 20:
        return "视频+无口播+OCR"
    return "视频+无文本"


def main() -> int:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid,i.native_id,i.title,i.bucket,i.media_kind,i.transcript_status,"
        " coalesce(i.ocr_text,'') ocr, coalesce(i.reason_codes,'[]') rc,"
        " i.decision_layer,i.decision_status,"
        " coalesce(t.text,'') tt, coalesce(s.status,'') sst,"
        " coalesce(s.summary,'') sm, coalesce(s.faith_status,'') faith"
        " from items i left join transcripts t on t.uid=i.uid and t.status='ok'"
        " left join summaries s on s.uid=i.uid and s.status='ok'"
        " where not (i.decision_layer='core' and i.decision_status='keep')"
    ).fetchall()
    rev = {x["uid"]: x["verdict"] for x in conn.execute(
        "select uid,verdict from decision_reviews where verdict!=''")}

    # 按形态分组统计
    by_form = collections.Counter()
    # 漏判候选：按形态本应有证据，却被 review/hold 或 excluded
    leak = collections.defaultdict(list)
    for r in rows:
        eff = effective_chars(strip_boilerplate(r["tt"])[0])
        ocr_eff = ocr_evidence_chars(r["ocr"])
        form = form_of(r["media_kind"], eff, ocr_eff)
        by_form[form] += 1
        # 有可用文本证据（口播/OCR）却不在主卷
        has_text = (eff >= 40) or (ocr_eff >= 20)
        if has_text and r["decision_layer"] in ("review", "excluded"):
            key = (form, r["decision_layer"] + "/" + r["decision_status"])
            leak[key].append(r)

    print("=== 非 core/keep 的形态分布 ===")
    for k, v in by_form.most_common():
        print(f"  {v:5d}  {k}")

    print("\n=== 有文本证据却弃权/排除（潜在漏判）===")
    total = 0
    for k, v in sorted(leak.items(), key=lambda x: -len(x[1])):
        print(f"  {len(v):4d}  {k[0]} → {k[1]}")
        total += len(v)
    print(f"  合计 {total} 条")

    # 按 reason 拆
    print("\n=== 漏判候选的 reason_codes 分布 ===")
    rc = collections.Counter()
    for group in leak.values():
        for r in group:
            rc[r["rc"]] += 1
    for k, v in rc.most_common(10):
        print(f"  {v:4d}  {k}")

    # 摘要质量拆分
    print("\n=== 漏判候选摘要状态 ===")
    st = collections.Counter()
    for group in leak.values():
        for r in group:
            st[(r["sst"] or "无", r["faith"] or "空", r["uid"] in rev)] += 1
    for k, v in st.most_common(8):
        print(f"  {v:4d}  摘要={k[0]} faith={k[1]} 有人工={k[2]}")

    # 导出全部漏判候选
    allleak = [r for g in leak.values() for r in g]
    json.dump([{"uid": r["uid"], "native_id": r["native_id"], "title": r["title"],
                "layer": r["decision_layer"], "status": r["decision_status"],
                "reason": r["rc"], "sst": r["sst"], "faith": r["faith"],
                "rev": rev.get(r["uid"], ""), "media": r["media_kind"],
                "bucket": r["bucket"]}
               for r in allleak],
              open(ROOT / "output" / "leak-scan-20261208.json", "w"),
              ensure_ascii=False, indent=2)
    print(f"\n明细已写 output/leak-scan-20261208.json（{len(allleak)} 条）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
