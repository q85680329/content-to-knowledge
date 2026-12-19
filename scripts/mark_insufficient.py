"""R262：把「证据不足」的存量 suspect 条目改标为 insufficient。

## 背景

2026-12-18 用户拍板：人工复核队列 6 条全部是「证据不足」（正文本身就没内容
可核），不是「摘要可能有编造」。两件事性质不同，混在一个状态里就是纯假待办。
本脚本把这类条目的 ``faith_status`` 从 'suspect' 改为 'insufficient'。

## 判据：现码重算，不看旧 note

**不按 note 字面量分类**（项目既有教训：``write_verdict`` 注释明确写过
「不再用 note 里有没有『正文无可核验内容』这种字面量」——note 是判定当时的
快照，可能已过时；R240 的整套机制就是为此而生）。

判据统一用 ``core.evidence.has_verifiable_body()``（纯函数，40/20/3 阈值），
对每条 suspect 条目**用现码重算**证据闸门：
- 现码判「仍无可核验正文」→ 证据不足 → 改标 insufficient
- 现码判「已够证据」→ 结论已过时，**不动**（交 faith_freshness 重判机制）

## 写入纪律

- 只改 ``summaries.faith_status`` 一个字段，**不动** faith_note / faith_evidence
  （判定文字与指纹是证据新鲜度机制的输入，改了等于毁掉重判依据）
- 不动四态、不动摘要正文、不动 needs_rewrite
- 先备份生产库，再写库
- 默认 dry-run，加 --apply 才写

用法：
    python scripts/mark_insufficient.py --dry-run
    python scripts/mark_insufficient.py --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.evidence import build_pack, has_verifiable_body  # noqa: E402
from core.store import (  # noqa: E402
    FAITH_STATUS_INSUFFICIENT,
    FAITH_STATUS_SUSPECT,
    backup_database,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_DIR = ROOT / "config" / "state" / "backups"


def backup_db() -> Path | None:
    """备份生产库（含 WAL 一致性快照）。返回备份路径。

    【R264 2026-12-19】本地备份实现已删除，改用 core.store.backup_database
    —— 那是项目既有的单一真相源（7 个调用点都在用），且比本地副本更完善
    （会把快照设成 journal_mode=delete，不留 -wal/-shm 侧车）。
    此前本文件与 scripts/migrate_deadletter_dedup.py 各写一份同样的
    backup API 样板，只差文件名标签——第三份重复实现。
    """
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    dst = BACKUP_DIR / f"catalog-{stamp}-pre-r262-insufficient.sqlite3"
    backup_database(DB, dst)
    return dst


def scan(conn: sqlite3.Connection) -> dict:
    """只读扫描：列出待改标 / 不改标的条目。"""
    rows = conn.execute(
        """
        select s.uid, i.title, i.decision_layer, i.decision_status,
               s.faith_status, s.faith_note, s.faith_evidence, s.needs_rewrite
        from summaries s join items i on i.uid = s.uid
        where s.faith_status = ?
        order by i.decision_layer, s.uid
        """,
        (FAITH_STATUS_SUSPECT,),
    ).fetchall()

    to_mark: list[dict] = []
    skip: list[dict] = []
    for r in rows:
        pack = build_pack(conn, r["uid"])
        if pack is None:
            skip.append({"uid": r["uid"], "title": (r["title"] or "")[:60],
                         "reason": "证据包缺失，无法重算"})
            continue
        if has_verifiable_body(pack.effective_speech_chars, pack.ocr_text):
            skip.append({
                "uid": r["uid"], "title": (r["title"] or "")[:60],
                "reason": "现码重算已够证据（结论已过时，交 faith_freshness 重判）",
                "speech": pack.effective_speech_chars,
            })
            continue
        to_mark.append({
            "uid": r["uid"],
            "title": (r["title"] or "")[:60],
            "layer": r["decision_layer"],
            "status": r["decision_status"],
            "needs_rewrite": r["needs_rewrite"],
            "speech": pack.effective_speech_chars,
        })
    return {"checked": len(rows), "to_mark": to_mark, "skip": skip}


def apply_marks(conn: sqlite3.Connection, uids: list[str]) -> int:
    """改标写库。只改 faith_status 一个字段。"""
    changed = 0
    for uid in uids:
        cur = conn.execute(
            "update summaries set faith_status=? where uid=? and faith_status=?",
            (FAITH_STATUS_INSUFFICIENT, uid, FAITH_STATUS_SUSPECT),
        )
        changed += cur.rowcount
    conn.commit()
    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description="存量证据不足条目改标 insufficient")
    ap.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    res = scan(conn)
    conn.close()

    print(f"suspect 存量：{res['checked']} 条")
    print(f"→ 改标 insufficient：{len(res['to_mark'])} 条")
    by_layer: dict[str, int] = {}
    for item in res["to_mark"]:
        by_layer[item["layer"]] = by_layer.get(item["layer"], 0) + 1
    print(f"   分层：{by_layer}")
    print(f"→ 不动：{len(res['skip'])} 条")
    for item in res["skip"][:10]:
        print(f"   [{item['reason']}] {item['uid']}")

    if not args.apply:
        print("\n(dry-run，加 --apply 才写库)")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    # 真写：先备份
    bk = backup_db()
    print(f"\n已备份生产库：{bk}")
    conn = sqlite3.connect(str(DB), timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        changed = apply_marks(conn, [i["uid"] for i in res["to_mark"]])
        print(f"已改标 {changed} 条 → insufficient")
    finally:
        conn.close()

    # 写后复核
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    row = conn.execute(
        "select faith_status, count(*) from summaries group by 1").fetchall()
    print("写后 faith_status 分布：", [(r[0] or "(空)", r[1]) for r in row])
    q = conn.execute(
        "select count(*) from items i join summaries s on s.uid=i.uid "
        "where s.faith_status='suspect' and i.decision_layer in ('core','review')"
    ).fetchone()[0]
    print(f"写后进卷 suspect 剩余：{q} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
