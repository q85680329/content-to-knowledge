import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.store import in_volume_where  # noqa: E402

c = sqlite3.connect("config/state/catalog.sqlite3")
c.row_factory = sqlite3.Row
iv = in_volume_where("i", include_asset=True)

print("=== 摘要含「关键帧」11 条")
for r in c.execute(
        f"select i.native_id, substr(i.title,1,28) t, s.status, s.faith_status, "
        f"substr(s.summary,1,90) sm from summaries s join items i using(uid) "
        f"where {iv} and s.summary like '%关键帧%'"):
    print(f"  {r['native_id']} | {r['t']} | {r['status']}/{r['faith_status'] or '-'}")
    print(f"      {r['sm']}")

print("\n=== no_body 但 faith 非空 4 条")
for r in c.execute(
        "select i.native_id, substr(i.title,1,30) t, s.faith_status, substr(s.faith_note,1,60) n "
        "from summaries s join items i using(uid) "
        "where s.status='no_body' and s.faith_status is not null and s.faith_status <> ''"):
    print(f"  {r['native_id']} | {r['t']} | {r['faith_status']} | {r['n']}")

print("\n=== no_body 状态对比备份库")
bk = sqlite3.connect("config/state/backups/catalog-20261210-2115-pre-summary-defects.sqlite3")
bk.row_factory = sqlite3.Row
old = {r["uid"]: r["status"] for r in bk.execute("select uid,status from summaries")}
new = {r["uid"]: r["status"] for r in c.execute("select uid,status from summaries")}
changed = [(u, old[u], new[u]) for u in old if u in new and old[u] != new[u]]
print(f"状态变化 {len(changed)} 条")
for u, o, n in changed:
    r = c.execute("select native_id from items where uid=?", (u,)).fetchone()
    print(f"  {r['native_id'] if r else u}  {o} → {n}")
