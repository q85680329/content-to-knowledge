"""构建 NO_EVIDENCE 漏判白名单：① 判定过期 + ② 口径分叉（2026-12-08）。

只读：不改库。输出 config/state/noevidence-whitelist.json。

两类来源（均为 review/hold 且 reason_codes 含 NO_EVIDENCE）：
  ① 判定过期：原始字（transcript+summary）≥200 或 OCR ≥100，
     说明转录/摘要后来成功了，但判定层从未重算；
  ② 口径分叉：原始字 <200 但有效字 ≥40（has_verifiable_body 判 True），
     决策层用 RAW_MIN_BODY_CHARS=200 卡住，卷层用 MIN_SPEECH_CHARS=40 认为有证据。

两条硬门槛（两类都要满足，防止把不可信内容放进来）：
  - 摘要 status='ok' 且 faith_status='ok'（有可核验摘要、忠实度通过）；
  - decision_reviews 无人工结论（尊重人工真值）。

用法：python scripts/build_noevidence_whitelist.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402
from core.evidence import has_verifiable_body  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "config" / "state" / "noevidence-whitelist.json"


def main() -> int:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid,i.native_id,i.title,i.bucket,i.transcript_status,i.ocr_text,"
        " coalesce(t.text,'') tt,coalesce(s.status,'') sst,coalesce(s.summary,'') sm,"
        " coalesce(s.faith_status,'') faith"
        " from items i left join transcripts t on t.uid=i.uid and t.status='ok'"
        " left join summaries s on s.uid=i.uid and s.status='ok'"
        " where not (i.decision_layer='core' and i.decision_status='keep')"
        " and i.reason_codes like '%NO_EVIDENCE%'"
    ).fetchall()
    rev = {x["uid"] for x in conn.execute(
        "select uid from decision_reviews where verdict!=''")}

    g1, g2, skipped = [], [], []
    for r in rows:
        if r["uid"] in rev:
            skipped.append(("有人工结论", r))
            continue
        if not (r["sst"] == "ok" and r["faith"] == "ok"):
            skipped.append((f"摘要{sst if (sst:=r['sst']) else '无'}/faith{r['faith'] or '空'}", r))
            continue
        raw = len((r["tt"] or "") + (r["sm"] or ""))
        ocr = len((r["ocr_text"] or "").strip())
        eff = effective_chars(strip_boilerplate(r["tt"] or "")[0])
        if raw >= 200 or ocr >= 100:
            g1.append(r)
        elif has_verifiable_body(eff, r["ocr_text"] or ""):
            g2.append(r)
        else:
            skipped.append(("真无正文", r))

    print(f"① 判定过期：{len(g1)} 条")
    print(f"② 口径分叉：{len(g2)} 条")
    print(f"合计：{len(g1) + len(g2)} 条")
    print(f"跳过：{len(skipped)} 条")
    import collections
    for k, v in collections.Counter(s[0] for s in skipped).most_common():
        print(f"   {v:4d}  {k}")

    uids = sorted([r["uid"] for r in g1] + [r["uid"] for r in g2])
    OUT.write_text(json.dumps(uids, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n白名单已写 {OUT}（{len(uids)} 条）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
