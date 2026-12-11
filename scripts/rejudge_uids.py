"""定向忠实度重判：按 uid 清单重判新摘要（2026-12-10 全库细节修复）。

为什么需要：save_summary 后 faith 被重置为 ''（待检），而
``faithfulness_check.py --rescore`` 的候选是 ``faith_status='suspect'``，
空状态两边都不算——新摘要不会被检。主流程 pick() 又是 random() 抽样，
无法定向。这里复用现码三件套（build_pack → check_pack → write_verdict），
只限定 uid 集合，不改任何口径。

用法：python scripts/rejudge_uids.py --uids output/xxx.txt [--apply]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.faithfulness_check as fc  # noqa: E402
from core.evidence import build_pack  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uids", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    uids = [
        ln.strip() for ln in Path(args.uids).read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    fc.ensure_columns(conn)

    suspect = unknown = ok = 0
    for index, uid in enumerate(uids, 1):
        row = conn.execute(
            "select s.summary, s.faith_status, s.status, i.title from summaries s "
            "join items i using(uid) where s.uid=?", (uid,)).fetchone()
        if not row or not (row["summary"] or "").strip():
            print(f"[{index}/{len(uids)}] {uid} 无摘要，跳过")
            continue
        if row["status"] == "no_body":
            print(f"[{index}/{len(uids)}] {uid} no_body，跳过")
            continue
        pack = build_pack(conn, uid)
        if pack is None:
            print(f"[{index}/{len(uids)}] {uid} 取不到证据，跳过")
            continue
        verdict_status, note = fc.check_pack(pack, row["summary"])
        tag = (verdict_status or "").lower()
        if tag == "ok":
            ok += 1
        elif tag == "suspect":
            suspect += 1
        else:
            unknown += 1
        print(f"[{index}/{len(uids)}] {uid} → {tag or '?'} | {note[:70]}")
        if args.apply and tag in ("ok", "suspect"):
            fc.write_verdict(
                conn, uid, verdict_status, note,
                evidence=(f"{fc.PROMPT_VERSION}|{note.split('证据=', 1)[-1]}"
                          if "证据=" in note else f"{fc.PROMPT_VERSION}|"))
            # 单条即提交：长事务会持 RESERVED 锁一整轮（305 条≈几小时），
            # 堵死 llm_cost 记账等一切其他写连接。
            conn.commit()
    conn.commit()
    print(f"\n合计：ok {ok} / suspect {suspect} / 其他 {unknown}"
          f"（{'已写库' if args.apply else 'dry-run'}）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
