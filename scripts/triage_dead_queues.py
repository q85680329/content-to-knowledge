#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""只读死信分流：把正文 dead 队列与转录 failed 条目按可重试 / 终态拆开给人看。

背景（R347 实测口径，2026-12-25 20:50）
----------------------------------------
- body_retry_queue: dead 31 条（attempts=8，已耗尽 enrich_retry 默认上限）；
- transcripts: failed 9 条（多已 attempts=3，错误为「取地址失败 / 下载失败」）。

两者不能混为一谈，更不能盲目重转：
- enrich_retry 本身已有指数退避与 max_attempts=8 降级 dead，说明这 31 条
  是「已重试到上限仍无有效正文」，再自动重试只是重复消耗配额；
- transcripts.failed 的错误文本明确带「风控限流 / 下载失败」，属 Q50 分类
  里的 throttled / transient，可退避后重入，但 attempts=3 的需人工放行。

公开依据
--------
- AWS SQS《Dead letter queues》+ redrive policy / maxReceiveCount：达到上限
  的消息进入 DLQ 供人工检视，而不是无限重试；
- 项目内 core/failure_class.py（Q50 三分类）是错误文本的单一判据来源。

安全约束：只读 `file:...?mode=ro` 打开数据库，不发网络请求，不改任何状态、
不碰四态 / ima / 业务决策；--apply 只原子写 Markdown 清单。

用法
----
  python scripts/triage_dead_queues.py              # 只读打印摘要与清单
  python scripts/triage_dead_queues.py --apply      # 另写 output/死信复核清单.md
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from core.failure_class import CATEGORY_CN, classify_failure  # noqa: E402
from enrich_retry import is_non_article_url  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "output" / "死信复核清单.md"

ACTION_CN = {
    "terminal": "终态｜不重试，人工确认后关闭",
    "throttled": "限流｜退避后按 Q50 重入转录队列",
    "transient": "临时｜可重试，人工确认后放行",
    "unknown": "正文质量/未知｜已达重试上限，人工确认走 OCR/UI 兜底或关闭",
}
ORDER = ("throttled", "transient", "unknown", "terminal")


def open_readonly(db: Path) -> sqlite3.Connection:
    """只读连接：uri mode=ro，绝不写生产库。"""
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _title_map(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {r[0]: (r[1] or "") for r in conn.execute("select uid, title from items")}
    except sqlite3.Error:
        return {}


def triage(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """返回按分类分组的条目；每条含 source / uid / title / attempts / error / action。"""
    conn.row_factory = sqlite3.Row
    titles = _title_map(conn)
    groups: dict[str, list[dict]] = {k: [] for k in ORDER}

    rows = conn.execute(
        """select uid, attempts, last_error, updated_at, url
           from body_retry_queue where status='dead' order by uid"""
    ).fetchall()
    for r in rows:
        err = r["last_error"] or ""
        cat = "terminal" if is_non_article_url(r["url"] or "") else classify_failure(err)
        groups[cat].append({
            "source": "body_retry_queue(dead)", "uid": r["uid"],
            "title": titles.get(r["uid"], ""), "attempts": r["attempts"],
            "error": err, "when": r["updated_at"], "action": ACTION_CN[cat],
        })

    rows = conn.execute(
        """select uid, attempts, error, created_at, platform
           from transcripts where status='failed' order by uid"""
    ).fetchall()
    for r in rows:
        err = r["error"] or ""
        cat = classify_failure(err)
        groups[cat].append({
            "source": "transcripts(failed)", "uid": r["uid"],
            "title": titles.get(r["uid"], ""), "attempts": r["attempts"],
            "error": err, "when": r["created_at"], "action": ACTION_CN[cat],
        })
    return groups


def render(groups: dict[str, list[dict]]) -> str:
    total = sum(len(v) for v in groups.values())
    lines = [
        f"# 死信复核清单 · {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"- 口径：`body_retry_queue.status='dead'` + `transcripts.status='failed'`，共 {total} 条；"
        "只读统计，未改数据库、未重转、未发网络请求。",
        "- 判据：`core.failure_class.classify_failure`（Q50 三分类）+ "
        "`enrich_retry.is_non_article_url`（非文章链接判终态）；"
        "AWS SQS DLQ / maxReceiveCount：达到重试上限的进人工复核，不无限重试。"
        "正文「提升不足 / 未取到有效正文」归 unknown，须人工区分已删文章与需微信客户端验证。",
        "",
    ]
    for cat in ORDER:
        items = groups.get(cat, [])
        if not items:
            continue
        lines += [f"## {CATEGORY_CN[cat]}（{len(items)} 条）", "",
                  "| 来源 | uid | 标题 | 次数 | 错误 | 建议动作 |",
                  "|---|---|---|---|---|---|"]
        for it in items:
            err = (it["error"] or "").replace("|", "\\|").replace("\n", " ")[:120]
            title = (it["title"] or "").replace("|", "\\|")[:48]
            lines.append(
                f"| {it['source']} | `{it['uid']}` | {title} | {it['attempts']} | "
                f"{err} | {it['action']} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="只读死信分流清单")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--apply", action="store_true", help="原子写清单文件；默认仅打印")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"数据库不存在：{db}")
        return 2
    conn = open_readonly(db)
    try:
        groups = triage(conn)
    finally:
        conn.close()
    text = render(groups)
    print(text)
    if args.apply:
        path = Path(args.out)
        atomic_write(path, text)
        print(f"清单已写：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
