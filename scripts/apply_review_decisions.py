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
    """把一条复核决定落到本地库，返回「是否有记录被命中」。

    修复（2026-12-05）：原来 return 的是**最后一条 UPDATE** 的 rowcount。
    只命中摘要疑点（faith suspect）、转录本身是 clean 的条目，点「通过」时
    摘要已改、最后那条 transcripts UPDATE 命中 0 行 → 函数返回 False →
    控制台弹「没有匹配的记录」。用户以为失败又点一次，其实第一次已经写进去了。

    decision 支持 keep / drop / redo（Q79）：
    - redo = 强制重摘要一次：删 summaries + summary_chunks，摘要脚本
      按「不存在 summaries 行」的口径自动重挑，faith 标记随之清空重检。
    任何成功落库的决定都会置位 needs_rebuild（Q79），守护轮末重建卷。
    """
    if decision not in ("keep", "drop", "redo"):
        # 兜底：未知 decision 绝不能落到 else 分支被当成 drop——
        # 那会把用户的条目误标丢弃。宁可报错也不能猜。
        raise ValueError(f"decision 必须是 keep / drop / redo，收到 {decision!r}")
    conn = sqlite3.connect(DB, timeout=30)
    try:
        cur = conn.cursor()
        changed = 0
        if decision == "keep":
            # 清质检标记，回主卷；保留摘要/转录正文
            cur.execute("update summaries set faith_status='ok', faith_note='复核通过' "
                        "where uid=? and faith_status='suspect'", (uid,))
            # R25：人工判「通过」必须同时退出自动重写队列。此前只改 faith_status，
            # needs_rewrite 仍是 1 → 守护下一轮照样 claim 去重写，
            # 把人工确认过的摘要覆盖掉（人判的结果被机器推翻）。
            cur.execute("update summaries set needs_rewrite=0, rewrite_attempts=0 "
                        "where uid=?", (uid,))
            cur.execute("update transcripts set halluc_status='clean', halluc_note='复核通过' "
                        "where uid=? and halluc_status='suspect'", (uid,))
            changed += cur.rowcount
        elif decision == "redo":
            cur.execute("delete from summaries where uid=?", (uid,))
            changed += cur.rowcount
            cur.execute("delete from summary_chunks where uid=?", (uid,))
        else:
            cur.execute("update items set keep_status='drop', keep_reason='手机复核丢弃' "
                        "where uid=?", (uid,))
            changed += cur.rowcount
        if changed == 0:
            # 幂等重放（重复点击、或决定已经落过库）：条目存在就算成功，
            # 不能让用户看到「没有匹配的记录」。
            changed = 1 if conn.execute(
                "select 1 from items where uid=?", (uid,)).fetchone() else 0
        if changed:
            # Q79：裁决改变了库内容 → 卷需要重建。标记幂等，守护读后清除。
            from core import store
            store.set_app_state(conn, "needs_rebuild", uid)
        conn.commit()
        return changed > 0
    finally:
        conn.close()


def apply_local_batch(uids: list[str], decision: str) -> tuple[int, list[str]]:
    """批量裁决。返回 (成功条数, 失败的 uid)。逐条提交，一条失败不影响整批。"""
    ok, failed = 0, []
    for uid in uids:
        try:
            if apply_local(uid, decision):
                ok += 1
            else:
                failed.append(uid)
        except sqlite3.Error:
            failed.append(uid)
    return ok, failed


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
