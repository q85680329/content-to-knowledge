"""拉取手机端复核决定并写回本地知识库。

云端 review_queue.decision：
  keep → 清 faith_status='ok' / halluc_status='clean'，条目回主卷
  drop → items.keep_status='drop'（全链路排除），向量索引下次 --refresh 自动清理
执行后把云端 decision 改成 applied_keep / applied_drop，避免重复执行。

用法：python scripts/apply_review_decisions.py [--dry-run] [--limit N]
"""

import argparse
import json
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with (ROOT / "logs" / "review_apply.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def cloud_request(path: str, method: str = "GET", payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{ENDPOINT}/.cloud/database/rest/{path}",
        data=data,
        headers={"Content-Type": "application/json", "x-wb-webapp-access-key": KEY,
                 "Prefer": "return=representation"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else []


def fetch_decisions(limit: int) -> list[dict]:
    # 只取用户已决定、尚未执行的
    rows = cloud_request(
        "review_queue?decision=in.(keep,drop)&select=uid,decision,title&limit=" + str(limit)
    )
    return rows or []


def apply_local(uid: str, decision: str) -> bool:
    conn = sqlite3.connect(DB, timeout=30)
    try:
        cur = conn.cursor()
        if decision == "keep":
            # 清质检标记，回主卷；保留摘要/转录正文
            cur.execute("update summaries set faith_status='ok', faith_note='复核通过' "
                        "where uid=? and faith_status='suspect'", (uid,))
            cur.execute("update transcripts set halluc_status='clean', halluc_note='复核通过' "
                        "where uid=? and halluc_status='suspect'", (uid,))
        else:
            cur.execute("update items set keep_status='drop', keep_reason='手机复核丢弃' "
                        "where uid=?", (uid,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def mark_applied(uid: str, decision: str) -> None:
    cloud_request(
        f"review_queue?uid=eq.{urllib.parse.quote(uid, safe='')}",
        method="PATCH",
        payload={"decision": f"applied_{decision}", "decided_at": datetime.now().isoformat()},
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    args = ap.parse_args()

    try:
        rows = fetch_decisions(args.limit)
    except Exception as exc:
        log(f"拉取决定失败: {type(exc).__name__}（不影响流水线，下次重试）")
        return 1
    if not rows:
        log("没有待执行的用户复核决定")
        return 0
    if args.dry_run:
        log(f"[DRY-RUN] 待执行 {len(rows)} 条: {[r['uid'][:30] for r in rows[:5]]}")
        return 0

    ok = 0
    for r in rows:
        uid, decision = r["uid"], r["decision"]
        try:
            apply_local(uid, decision)
            mark_applied(uid, decision)
            ok += 1
        except Exception as exc:
            log(f" 执行失败 {uid}: {type(exc).__name__}")
    log(f"复核决定执行完成：{ok}/{len(rows)} 条（keep 回主卷 / drop 排除）")
    return 0 if ok == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
