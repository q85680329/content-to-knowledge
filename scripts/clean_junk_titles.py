"""E 段：清洗库内 312 条带平台垃圾尾巴的标题（2026-12-10）。

卷面早已由 build_kb 剥掉，所以读者看不到；但 items.title 是脏的，
摘要生成读的就是它（4 条摘要因此把「版本过低，升级后可展示全部信息」
写成视频观点）。写入侧已在 core.store.upsert_item 接上同一份规则，
本脚本只负责把存量洗一遍。

只改 title，不动层态、不动摘要、不动其他字段。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.textutil import JUNK_TAIL, strip_junk_tail  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, native_id, title from items where title like '%版本过低%'").fetchall()
    print(f"待清洗 {len(rows)} 条")
    changed = 0
    for r in rows:
        new = strip_junk_tail(r["title"] or "")
        if new == (r["title"] or ""):
            continue
        changed += 1
        if changed <= 6:
            print(f"  {r['native_id']}")
            print(f"    前: {(r['title'] or '')[:70]}")
            print(f"    后: {new[:70]}")
        if apply:
            conn.execute("update items set title=? where uid=?", (new, r["uid"]))
    print(f"\n实际改动 {changed} 条")
    if apply:
        conn.commit()
        left = conn.execute(
            "select count(*) from items where title like '%版本过低%'").fetchone()[0]
        print(f"清洗后仍含「版本过低」：{left} 条（应只剩清洗后为空的空串，或标题被剥光的）")
        for r in conn.execute(
                "select native_id, title from items where title like '%版本过低%' limit 10"):
            print(f"  残留 {r['native_id']}  {r['title'][:60]}")
    else:
        print("（dry-run；加 --apply 写库）")


if __name__ == "__main__":
    main()
