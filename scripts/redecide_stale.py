#!/usr/bin/env python
"""证据变了就重判（幂等、便宜、守护每轮调用）。

病根（2026-12-08 实测）：`decided_at` 有 78% 停在 12-06 及更早，而转录 / OCR /
关键帧一直在补。用今天这份证据重算**旧口径**，806 条结论与库里对不上
（682 条从 core/keep 掉到 review）——不是谁改了口径，是**判完之后证据又变了，
而没有任何东西会重判它**。漏判的一大半来自这里。

做法：每条记一个证据指纹（`core.forms.decision_fingerprint`）。本脚本逐条比对：

  指纹变了 或 policy_version 不是当前版本  → 重判，写 5 列 + 指纹
  只有指纹变了（结论没变）                → 只更新指纹，不刷 `decided_at`
  都没变                                → 不动

人工裁定（`human_decisions` applied=1）一律以人工结论为准，不会被这里改掉。

用法：
    python scripts/redecide_stale.py                # 预览（不写库）
    python scripts/redecide_stale.py --apply        # 写库
    python scripts/redecide_stale.py --apply --limit 400
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from core.forms import decision_fingerprint  # noqa: E402
from core.store import utc_now  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"

SELECT_SQL = """
    select i.uid, i.title, i.media_kind, i.keyframe_status,
           coalesce(i.ocr_text, '')        as ocr_text,
           coalesce(i.image_urls, '')      as image_urls,
           coalesce(i.cover_url, '')       as cover_url,
           coalesce(i.keep_status, '')     as keep_status,
           coalesce(i.keep_score, -1)      as keep_score,
           coalesce(i.keep_reason, '')     as keep_reason,
           coalesce(i.transcript_status, '') as transcript_status,
           coalesce(i.decision_layer, '')  as decision_layer,
           coalesce(i.decision_status, '') as decision_status,
           coalesce(i.reason_codes, '')    as reason_codes,
           coalesce(i.policy_version, '')  as policy_version,
           coalesce(i.evidence_fp, '')     as evidence_fp,
           coalesce(t.text, '')            as transcript_text,
           coalesce(t.polished, '')        as polished,
           coalesce(s.summary, '')         as summary
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
    order by i.uid
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="证据指纹变化 → 重判（默认 dry-run）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="本次最多重判多少条")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    try:
        cols = {r[1] for r in conn.execute("pragma table_info(items)")}
        if "evidence_fp" not in cols:
            raise SystemExit("items 缺 evidence_fp 列，请先让 core.store.connect() 迁移到 v15")

        overrides = hd.load_overrides(conn)
        rows = conn.execute(SELECT_SQL).fetchall()
        stat: Counter = Counter()
        written = fp_only = 0
        now = utc_now()
        moves: Counter = Counter()

        for row in rows:
            fp = decision_fingerprint(row)
            stored_fp = str(row["evidence_fp"] or "")
            stale_policy = str(row["policy_version"] or "") != dp.POLICY_VERSION

            if not stale_policy and fp == stored_fp:
                stat["unchanged"] += 1
                continue

            over = overrides.get(str(row["uid"]))
            d = hd.override_decision(dp.decide(row), over)
            f = d.writable_fields()

            # 待补证据的条目（pending）不落层，只留原因码；指纹照写，避免每轮重复算。
            old_key = f"{row['decision_layer'] or '(空)'}/{row['decision_status'] or '(空)'}"
            new_key = (old_key if d.pending
                       else f"{f.get('decision_layer', '')}/{f.get('decision_status', '')}")
            if f.get("decision_layer") and (old_key != new_key):
                moves[f"{old_key} → {new_key}"] += 1

            stat["pending" if d.pending else "redecided"] += 1
            if not args.apply:
                continue
            if args.limit and written >= args.limit:
                stat["deferred"] += 1
                continue

            sets = [f"{k} = ?" for k in f]
            vals = list(f.values())
            if not d.pending:
                sets.append("decided_at = ?")
                vals.append(now)
            sets.append("evidence_fp = ?")
            vals.append(fp)
            vals.append(row["uid"])
            conn.execute(
                f"update items set {', '.join(sets)} where uid = ?", vals)
            written += 1
            fp_only += 1 if not f.get("decision_layer") else 0
            if written % 200 == 0:
                conn.commit()
        conn.commit()

        print(f"全库 {len(rows)} 条｜指纹未变 {stat['unchanged']}｜"
              f"需重判 {stat['redecided']}｜证据待补 {stat['pending']}"
              f"｜推迟 {stat['deferred']}")
        for k, v in moves.most_common(8):
            print(f"  {k}  {v}")
        if not args.apply:
            print("[dry-run] 未写库；加 --apply 执行")
        else:
            print(f"已写库 {written} 条（含仅更新指纹 {fp_only} 条）")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
