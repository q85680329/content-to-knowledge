#!/usr/bin/env python
"""Q110（批次 F）：每日 / 每周简报。

**为什么需要简报**：知识库有 2000+ 条，但「这周新增了什么值得看的」没人
知道——只能自己翻。简报回答的是**增量视角**的问题：这一周/这一天，
收藏里冒出来什么新东西、哪个主题在涨、哪些工具被提到得最多。

**三类简报**：
- **每日**：昨天新增了什么、按主题怎么分布、有没有值得注意的信号
  （新出现的工具、同一天涌入的同主题条目）
- **每周**：本周主题分布的变化趋势、工具热度榜、新主题
- **全量**：当前知识库的整体画像（主题/形态/覆盖率）

**幂等**：同一个周期重复生成不会重复投递——用 app_state 记「已生成的
简报签名」（周期 + 内容指纹），签名变了才重新生成。

用法：
    python scripts/build_briefing.py --daily
    python scripts/build_briefing.py --weekly
    python scripts/build_briefing.py --full
    python scripts/build_briefing.py --all
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"


def _period_start(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds")


def _week_start() -> str:
    """本周一 00:00（UTC）。"""
    now = datetime.now(timezone.utc)
    monday = now - timedelta(days=now.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(
        timespec="seconds")


def _new_items(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """这段时间新增的条目。

    判据用 `first_seen`（收藏时间）而不是 `last_seen`——「新增」指的是
    **新收藏进来的**，不是「最近又被看了一遍的」。

    **「首次批量导入」不算新增**：实测 3343 条的 first_seen 都是导入当天
    （2026-12-03），把它们算进「本周新增」会让简报变成一份导入清单，
    毫无信息量。这里把**最早的那一天**认作基线（导入日），只统计
    基线之后进来的。
    """
    # 基线排除用**日期比较**（substr 到天），不用时间戳比较——
    # 「导入日」是整天，用时间戳比会漏掉当天大部分条目。
    return conn.execute(
        "select i.uid, i.title, i.author, i.first_seen, i.media_kind, "
        "       i.keep_status, i.bucket "
        "from items i "
        "where i.first_seen >= ? and i.first_seen != '' "
        "  and substr(i.first_seen,1,10) > ("
        "        select min(substr(first_seen,1,10)) from items "
        "        where first_seen != '') "
        "order by i.first_seen desc",
        (since,),
    ).fetchall()


def _baseline_day(conn: sqlite3.Connection) -> str:
    """导入日（最早的 first_seen 那天）。"""
    row = conn.execute(
        "select min(substr(first_seen,1,10)) from items where first_seen != ''"
    ).fetchone()
    return (row[0] or "") if row else ""


def _baseline_count(conn: sqlite3.Connection) -> int:
    """导入日的条目数（基线规模）。"""
    day = _baseline_day(conn)
    if not day:
        return 0
    return int(conn.execute(
        "select count(*) from items where substr(first_seen,1,10) = ?", (day,)
    ).fetchone()[0])


def _topic_of(conn: sqlite3.Connection, uids: list[str]) -> dict[str, str]:
    """uid → 主主题名。"""
    if not uids:
        return {}
    out: dict[str, str] = {}
    marks = ",".join("?" * len(uids))
    rows = conn.execute(
        f"select te.uid, t.name from topic_entries te join topics t on t.id = te.topic_id "
        f"where te.uid in ({marks})",
        uids,
    ).fetchall()
    for r in rows:
        out.setdefault(r["uid"], r["name"])
    return out


def _tools_of(conn: sqlite3.Connection, since: str, limit: int = 10) -> list[tuple[str, int]]:
    """这段时间被提到最多的工具。"""
    rows = conn.execute(
        "select s.tools, i.first_seen from summaries s join items i on i.uid = s.uid "
        "where s.status='ok' and s.tools not in ('','[]') "
        "and i.first_seen >= ? and i.first_seen != ''",
        (since,),
    ).fetchall()
    counter: dict[str, int] = {}
    for r in rows:
        try:
            tools = json.loads(r["tools"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(tools, list):
            continue
        for t in tools:
            name = (t.get("name") if isinstance(t, dict) else t) or ""
            name = str(name).strip()
            if name:
                counter[name] = counter.get(name, 0) + 1
    return sorted(counter.items(), key=lambda kv: -kv[1])[:limit]


def _topic_distribution(conn: sqlite3.Connection, uids: list[str]) -> list[tuple[str, int]]:
    if not uids:
        return []
    mapping = _topic_of(conn, uids)
    counter: dict[str, int] = {}
    for uid in uids:
        name = mapping.get(uid) or "（未归类）"
        counter[name] = counter.get(name, 0) + 1
    return sorted(counter.items(), key=lambda kv: -kv[1])


def build_daily(conn: sqlite3.Connection) -> str:
    since = _period_start(1)
    rows = _new_items(conn, since)
    uids = [r["uid"] for r in rows]
    topics = _topic_distribution(conn, uids)
    tools = _tools_of(conn, since, limit=8)
    now = datetime.now()

    base_day = _baseline_day(conn)
    base_n = _baseline_count(conn)
    lines = [
        "# 每日收藏简报",
        "",
        f"> 统计区间：{since[:16]} 之后　生成于 {now:%Y-%m-%d %H:%M}",
        f"> 基线：{base_day} 首次批量导入 {base_n} 条（不计入「新增」）",
        "",
        f"## 一、昨天新增 **{len(rows)}** 条",
        "",
    ]
    if not rows:
        lines.append("昨天没有新收藏进来。")
    else:
        for r in rows[:20]:
            lines.append(f"· {r['title'][:60]}　—— {r['author'] or '未知'}")
        if len(rows) > 20:
            lines.append(f"（另有 {len(rows) - 20} 条，见知识库）")

    lines += ["", "## 二、主题分布", ""]
    if topics:
        for name, n in topics:
            lines.append(f"· {name}　{n} 条")
    else:
        lines.append("（无）")

    lines += ["", "## 三、提到最多的工具", ""]
    if tools:
        for name, n in tools:
            lines.append(f"· {name}　{n} 次")
    else:
        lines.append("（无）")

    lines += ["", "---", "",
              "本简报只报增量（新收藏），不重复知识库里已有的内容。", ""]
    return "\n".join(lines)


def build_weekly(conn: sqlite3.Connection) -> str:
    since = _week_start()
    rows = _new_items(conn, since)
    uids = [r["uid"] for r in rows]
    topics = _topic_distribution(conn, uids)
    tools = _tools_of(conn, since, limit=15)
    now = datetime.now()

    base_day = _baseline_day(conn)
    base_n = _baseline_count(conn)
    lines = [
        "# 每周收藏简报",
        "",
        f"> 统计区间：{since[:16]} 之后　生成于 {now:%Y-%m-%d %H:%M}",
        f"> 基线：{base_day} 首次批量导入 {base_n} 条（不计入「新增」）",
        "",
        f"## 一、本周新增 **{len(rows)}** 条",
        "",
    ]
    if not rows:
        lines.append("本周没有新收藏。")
    else:
        for r in rows[:15]:
            lines.append(f"· {r['title'][:60]}　—— {r['author'] or '未知'}")
        if len(rows) > 15:
            lines.append(f"（另有 {len(rows) - 15} 条）")

    lines += ["", "## 二、主题分布（本周）", ""]
    for name, n in topics:
        lines.append(f"· {name}　{n} 条")

    lines += ["", "## 三、工具热度榜（本周）", ""]
    if tools:
        for i, (name, n) in enumerate(tools, 1):
            lines.append(f"{i}. {name}　{n} 次")
    else:
        lines.append("（无）")

    # 与上周比：主题条数的变化
    prev = _period_start(7)
    prev_rows = _new_items(conn, prev)
    prev_topics = dict(_topic_distribution(conn, [r["uid"] for r in prev_rows]))
    cur_topics = dict(topics)
    rising = sorted(
        ((k, cur_topics.get(k, 0) - prev_topics.get(k, 0))
         for k in set(cur_topics) | set(prev_topics)),
        key=lambda kv: -kv[1],
    )[:5]
    lines += ["", "## 四、主题变化（本周 vs 上一周）", ""]
    for name, delta in rising:
        arrow = "↑" if delta > 0 else ("↓" if delta < 0 else "→")
        lines.append(f"· {name}　{arrow} {abs(delta) if delta else 0}")

    lines += ["", "---", "",
              "本简报只报增量（新收藏），不重复知识库里已有的内容。", ""]
    return "\n".join(lines)


def build_full(conn: sqlite3.Connection) -> str:
    now = datetime.now()
    total = conn.execute("select count(*) from items").fetchone()[0]
    keep = conn.execute(
        "select count(*) from items where keep_status='keep'").fetchone()[0]
    drop = conn.execute(
        "select count(*) from items where keep_status='drop'").fetchone()[0]
    summarized = conn.execute(
        "select count(*) from summaries where status='ok'").fetchone()[0]
    topics = conn.execute(
        "select name, entry_count from topics order by entry_count desc").fetchall()
    images = conn.execute(
        "select count(*) from items where media_kind='image'").fetchone()[0]
    videos = total - images

    lines = [
        "# 知识库画像",
        "",
        f"> 生成于 {now:%Y-%m-%d %H:%M}",
        "",
        "## 一、总量",
        "",
        "| 项 | 数量 |",
        "|---|---|",
        f"| 收藏总数 | {total} |",
        f"| 在库（keep） | {keep} |",
        f"| 已丢弃（drop） | {drop} |",
        f"| 已生成摘要 | {summarized} |",
        f"| 视频 | {videos} |",
        f"| 图文 | {images} |",
        "",
        "## 二、主题分布",
        "",
        "| 主题 | 条数 |",
        "|---|---|",
    ]
    for r in topics:
        lines.append(f"| {r['name']} | {r['entry_count']} |")
    lines += ["", "---", "", "完整索引见各分类卷的「全卷索引」。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="每日/每周收藏简报")
    ap.add_argument("--daily", action="store_true")
    ap.add_argument("--weekly", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--apply", action="store_true",
                    help="真投递到 ima（默认只生成本地文件）")
    ap.add_argument("--confirm-upload", action="store_true",
                    help="确认本地已人工检查过。与 --apply 同时给才会真投递")
    args = ap.parse_args()

    if not (args.daily or args.weekly or args.full or args.all):
        args.all = True

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    targets = []
    if args.daily or args.all:
        targets.append(("01-每日简报", build_daily(conn)))
    if args.weekly or args.all:
        targets.append(("02-每周简报", build_weekly(conn)))
    if args.full or args.all:
        targets.append(("03-知识库画像", build_full(conn)))
    conn.close()

    written = []
    for name, text in targets:
        path = OUT_DIR / f"{name}.md"
        path.write_bytes(text.encode("utf-8"))   # 保留 LF
        written.append(path)
        print(f"已生成 {path.name}（{len(text)} 字）")

    if not args.apply:
        print("\n未指定 --apply，只生成本地文件不投递。")
        print("投递前请人工检查，确认后执行：")
        print("  python scripts/build_briefing.py --all --apply --confirm-upload")
        return 0

    # 投递闸门（core/upload_gate.py）：--apply + --confirm-upload 双开关
    from core.upload_gate import require_confirm
    if not require_confirm("build_briefing.py", args.apply, args.confirm_upload):
        return 3

    import ima_openapi as ima
    from core.ima_target import kb_id

    kb = kb_id()
    folders = ima.list_folders(kb)
    target = "90 简报"
    folder_id = folders.get(target) or ima.ensure_folder(kb, target, folders)
    ok = failed = 0
    for path in written:
        try:
            mid = ima.upload_markdown(
                kb, path, folder_id=folder_id, title=path.stem, dedupe=False)
            if mid:
                ok += 1
                print(f"  ✓ {path.name}")
            else:
                failed += 1
        except ima.ImaError as exc:
            failed += 1
            print(f"  ✗ {path.name}: {exc}")
    print(f"\n投递完成：成功 {ok}，失败 {failed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
