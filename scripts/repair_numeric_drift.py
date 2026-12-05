#!/usr/bin/env python
"""复判存量的「纠错数字漂移」标记：解除误报，保留真问题。

背景
----
2026-12-04 之前，core.hallucination.numeric_drift 只比对阿拉伯数字。
纠错模型把「500级」写成「五百级」、「13个案例」写成「三个案例」、
「4万多」写成「四万多」——同一个数的不同写法，被全部误判成「丢失数字」。
实测 110 条仅因数字漂移被标 suspect 的条目里，73 条是这类误报。

现在检测口径已改为 core.numeric 的归一化比较，本脚本用新口径复判存量：
  · 仅因数字漂移被标 suspect、且新口径不再命中 → 解除 suspect 标记（回 clean）
  · 新口径仍命中 → 保留 suspect，并写明是哪些数字丢了/新增

安全约束：
  1. 只处理「唯一标记就是数字漂移」的条目；混合其它标记的一律不动
     （复合污染优先级更高，人工判断不该被机器覆盖）。
  2. 只改 transcripts.halluc_status / halluc_note，不碰 items / summaries /
     keep_status，不碰云端 decision。
  3. 默认 dry-run，--apply 才落库。
  4. 解除 suspect 的条目，其云端复核队列行会被标记为 auto_cleared
     （见 --sync-cloud），让手机端不再重复看到它们。

用法：
  python scripts/repair_numeric_drift.py                # 只看会改什么
  python scripts/repair_numeric_drift.py --apply        # 落库
  python scripts/repair_numeric_drift.py --apply --sync-cloud
"""
from __future__ import annotations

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
sys.path.insert(0, str(ROOT))

from core.numeric import numeric_diff  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"
ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"

LOST_RATIO = 0.2
MIN_HITS = 3


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    with (ROOT / "logs" / "repair_drift.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def parse_flags(note: str) -> list[str]:
    try:
        data = json.loads(note or "{}")
    except (json.JSONDecodeError, TypeError):
        return []
    flags = data.get("flags") if isinstance(data, dict) else None
    return [str(f) for f in (flags or [])]


def build_note(flags: list[str], review: list[str]) -> str:
    return json.dumps({"flags": flags, "review": review[:6]}, ensure_ascii=False)


def classify(conn: sqlite3.Connection) -> tuple[list[dict], list[dict], list[dict]]:
    """返回 (误报可解除, 真问题保留, 其它标记不动)。"""
    rows = conn.execute(
        """
        select t.uid, t.text, t.polished, t.halluc_status, t.halluc_note,
               i.title, i.keep_status
        from transcripts t join items i on i.uid = t.uid
        where t.halluc_status = 'suspect'
        """
    ).fetchall()

    clearable: list[dict] = []
    genuine: list[dict] = []
    others: list[dict] = []
    for row in rows:
        flags = parse_flags(row["halluc_note"])
        drift_flags = [f for f in flags if "数字漂移" in f]
        if not drift_flags:
            others.append({"uid": row["uid"], "flags": flags})
            continue
        if len(flags) != len(drift_flags):
            # 混合标记：数字漂移 + 其它原因，人工判断优先，不动
            others.append({"uid": row["uid"], "flags": flags})
            continue

        raw = row["text"] or ""
        polished = row["polished"] or ""
        lost, added, total = numeric_diff(raw, polished)
        hit = total >= MIN_HITS and lost >= MIN_HITS and lost / total > LOST_RATIO
        detail = {
            "uid": row["uid"],
            "title": (row["title"] or "")[:80],
            "lost": lost,
            "added": added,
            "total": total,
            "keep_status": row["keep_status"],
        }
        if hit:
            genuine.append(detail)
        else:
            clearable.append(detail)
    return clearable, genuine, others


def sync_cloud(uids: list[str]) -> int:
    """把已解除的条目在云端标记为 auto_cleared，手机端不再重复显示。"""
    done = 0
    for uid in uids:
        try:
            payload = {"decision": "auto_cleared",
                       "decided_at": datetime.now().isoformat()}
            req = urllib.request.Request(
                f"{ENDPOINT}/.cloud/database/rest/review_queue"
                f"?uid=eq.{urllib.parse.quote(uid, safe='')}",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "x-wb-webapp-access-key": KEY,
                         "Prefer": "return=minimal"},
                method="PATCH",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status in (200, 201, 204):
                    done += 1
        except Exception:
            continue
    return done


def write_report(clearable: list[dict], genuine: list[dict], others: list[dict]) -> Path:
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"numeric-drift-repair-{datetime.now():%Y%m%d-%H%M}.md"
    lines = [
        "# 数字漂移复判报告",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。旧检测口径只比阿拉伯数字，",
        "> 把「500级→五百级」「13个案例→三个案例」这类写法变化误判成丢失数字。",
        "> 本次用统一归一化口径复判存量。",
        "",
        "## 概览",
        "",
        f"- 解除误报（回 clean）：**{len(clearable)}** 条",
        f"- 真问题（保留 suspect）：**{len(genuine)}** 条",
        f"- 含其它标记不动：**{len(others)}** 条",
        "",
    ]
    if genuine:
        lines += [
            "## 真问题明细（仍需人工裁决）",
            "",
            "| UID | 标题 | 丢失 | 新增 | 总数 |",
            "|---|---|---:|---:|---:|",
        ]
        for d in sorted(genuine, key=lambda x: -x["lost"]):
            title = d["title"].replace("|", "／")[:40]
            lines.append(f"| `{d['uid']}` | {title} | {d['lost']} | {d['added']} | {d['total']} |")
        lines.append("")
    if clearable:
        lines += [
            "## 已解除的误报（前 30 条）",
            "",
            "| UID | 标题 | 丢失 | 新增 | 总数 |",
            "|---|---|---:|---:|---:|",
        ]
        for d in clearable[:30]:
            title = d["title"].replace("|", "／")[:40]
            lines.append(f"| `{d['uid']}` | {title} | {d['lost']} | {d['added']} | {d['total']} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    (OUT_DIR / "numeric-drift-repair-latest.json").write_text(
        json.dumps({"clearable": clearable, "genuine": genuine,
                    "others_count": len(others)},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真的写回本地数据库")
    ap.add_argument("--sync-cloud", action="store_true",
                    help="同时把已解除条目在云端标记为 auto_cleared")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        clearable, genuine, others = classify(conn)
        log(f"复判：可解除 {len(clearable)} 条 / 真问题 {len(genuine)} 条 / 不动 {len(others)} 条")

        if args.apply and clearable:
            now = datetime.now().isoformat()
            for d in clearable:
                conn.execute(
                    "update transcripts set halluc_status='clean', halluc_note=? where uid=? "
                    "and halluc_status='suspect'",
                    (json.dumps({"flags": [], "review": [],
                                 "note": "数字漂移复核：写法变化，非内容漂移"},
                                ensure_ascii=False), d["uid"]),
                )
            conn.commit()
            log(f"已解除 {len(clearable)} 条数字漂移误报标记")

        if args.apply and args.sync_cloud and clearable:
            n = sync_cloud([d["uid"] for d in clearable])
            log(f"云端标记 auto_cleared {n}/{len(clearable)} 条")

        report = write_report(clearable, genuine, others)
        log(f"报告：{report}")
        if not args.apply:
            log("[DRY-RUN] 未写数据库，加 --apply 生效")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
