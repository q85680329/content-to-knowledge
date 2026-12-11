"""一次性定向忠实度重判：配合 resummarize_ocr_coverage.py 的 5 条 OCR 摘要。

这 5 条重摘要后按现码 Q70 语义被重置为 faith_status=''（待检），但
faithfulness_check 普通模式的 pick() 是随机抽样、--uids 只在 --rescore
（针对 suspect）生效——等守护不保证下一轮判到这 5 条。本脚本复用现码
build_pack / check_pack / write_verdict，只判这 5 条，不改通用代码。

默认 dry-run 只打印判定不写库；--apply 才落 verdict。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.evidence import build_pack  # noqa: E402
from scripts import faithfulness_check as fc  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
UIDS = [
    "douyin:7200133808400764198",
    "douyin:7584095529685028148",
    "douyin:7618166156272094473",
    "douyin:7593925733848763686",
    "douyin:7637441878819900712",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    fc.ensure_columns(conn)
    print(f"=== {'APPLY' if args.apply else 'DRY-RUN'} | 忠实度定向重判 {len(UIDS)} 条 ===")
    ok = suspect = unknown = 0
    for uid in UIDS:
        s = conn.execute("select summary, faith_status from summaries where uid=?", (uid,)).fetchone()
        if not s:
            print(f"  !! {uid} 无摘要行"); continue
        pack = build_pack(conn, uid)
        try:
            status, note = fc.check_pack(pack, s["summary"] or "") if pack else ("unknown", "证据包缺失")
        except Exception as exc:  # noqa: BLE001
            status, note = "unknown", f"判定异常：{type(exc).__name__}"
        if status == "unknown":
            unknown += 1
        elif status == "suspect":
            suspect += 1
        else:
            ok += 1
        mark = {"ok": "✓", "suspect": "✗", "unknown": "?"}[status]
        print(f"  {mark} {uid} [旧={s['faith_status']}] {note[:90]}")
        if args.apply and status != "unknown":
            evidence = (f"{fc.PROMPT_VERSION}|{note.split('证据=', 1)[-1]}"
                        if "证据=" in note else f"{fc.PROMPT_VERSION}|")
            fc.write_verdict(conn, uid, status, note, evidence=evidence)
            conn.commit()
    conn.close()
    print(f"完成：ok {ok} / suspect {suspect} / 未判定 {unknown}"
          + ("" if args.apply else "（dry-run，未写库）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
