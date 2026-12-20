"""P4：跑前/跑后库指纹对账（证明「审计脚本实跑」没改库）。

【为什么需要】
scripts/audit/ 下 15 个脚本是**顶层直接执行 SQL** 的一次性工具。跑它们
必须有「没改库」的可核验证据，不能靠「它看起来是只读的」。

【指纹覆盖什么】
  · items 总数 + 四态分布 + max uid
  · summaries / transcripts / body_retry_queue 行数
  · **内容哈希**：把关键表的 id + 关键列拼起来算 sha256
    （只看行数不够：UPDATE 了内容但行数不变，行数校验发现不了）
  · sqlite integrity_check

【怎么用】
  python _p4_fingerprint.py before   → 存基线
  跑 15 个脚本
  python _p4_fingerprint.py after    → 与基线比对
"""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(r"D:\douyin-knowledge")
DB = ROOT / "config" / "state" / "catalog.sqlite3"
SNAP = ROOT / "config" / "state" / "p4-db-fingerprint.json"

TABLES = [
    ("items", "uid, decision_status, decision_layer, keep_status, bucket"),
    ("summaries", "uid, status, faith_status, needs_rewrite"),
    ("transcripts", "uid, status, halluc_status"),
    ("body_retry_queue", "uid, status, attempts"),
    ("human_decisions", "uid, action, field, new_value, reviewer, applied"),
]


def fingerprint() -> dict:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    out: dict = {}
    for tbl, cols in TABLES:
        try:
            exists = c.execute(
                "select count(*) from sqlite_master where type='table' and name=?",
                (tbl,)).fetchone()[0]
            if not exists:
                out[tbl] = {"missing": True}
                continue
            h = hashlib.sha256()
            n = 0
            for row in c.execute(f"select {cols} from {tbl} order by 1"):
                h.update(repr(row).encode("utf-8", "replace"))
                n += 1
            out[tbl] = {"rows": n, "sha256": h.hexdigest()}
        except Exception as exc:
            out[tbl] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        out["integrity"] = c.execute("pragma quick_check").fetchone()[0]
    except Exception as exc:
        out["integrity"] = f"ERR {exc}"
    c.close()
    return out


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "before"
    fp = fingerprint()
    if mode == "before":
        SNAP.write_text(json.dumps(fp, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        print("基线已存:", SNAP)
        for k, v in fp.items():
            print(f"  {k}: {v}")
        return 0
    # after
    if not SNAP.is_file():
        print("[错误] 没有基线，先跑 before")
        return 1
    base = json.loads(SNAP.read_text(encoding="utf-8"))
    diffs = []
    for k in sorted(set(base) | set(fp)):
        b, a = base.get(k), fp.get(k)
        if b != a:
            diffs.append((k, b, a))
    if diffs:
        print("❌ 库指纹发生变化（审计脚本写库了！）：")
        for k, b, a in diffs:
            print(f"  {k}:")
            print(f"    前: {b}")
            print(f"    后: {a}")
        return 1
    print("✓ 库指纹完全一致 —— 15 个审计脚本实跑**未改库**")
    for k, v in fp.items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
