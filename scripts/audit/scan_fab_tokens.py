#!/usr/bin/env python
"""Q74 全库扫描：摘要里的版本号/产品名是否有证据依据（只读，零写库）。

复用 faithfulness_check.fabricated_tokens（与 check_pack 判定链同源），
对进卷且有可核验正文的 ok 摘要全量跑一遍。查无依据的 token 逐条列出，
供人工复核后再决定是否写 suspect。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.evidence import build_pack, has_verifiable_body  # noqa: E402
from core.store import in_volume_where  # noqa: E402
from faithfulness_check import fabricated_tokens  # noqa: E402


def main() -> int:
    conn = sqlite3.connect(ROOT / "config/state/catalog.sqlite3")
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)
    rows = conn.execute(
        f"select s.uid, i.native_id, s.summary, s.faith_status, i.title "
        f"from summaries s join items i using(uid) "
        f"where {iv} and s.status='ok' and ifnull(s.summary,'')!=''").fetchall()
    print(f"扫描 {len(rows)} 条进卷 ok 摘要……")
    hits = 0
    for r in rows:
        pack = build_pack(conn, r["uid"])
        if pack is None:
            continue
        # 与 check_pack 同门禁：正文无可核验的本来就该 suspect，不在此重复报
        if not has_verifiable_body(pack.effective_speech_chars, pack.ocr_text):
            continue
        claims = fabricated_tokens(pack, r["summary"])
        if not claims:
            continue
        hits += 1
        print(f"\n[{r['native_id']}] faith={r['faith_status'] or '-'} | {(r['title'] or '')[:30]}")
        print(f"    摘要: {r['summary'][:110]}")
        for c in claims:
            print(f"    ⚑ {c['claim']}")
    print(f"\n命中 {hits} 条 / {len(rows)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
