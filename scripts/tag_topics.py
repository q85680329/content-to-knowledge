#!/usr/bin/env python
"""轻量主题标注：把归一化文本的领域判定写进 topic_entries + intent_source。

**为什么不用 topic_grow.assign()**
assign() 只处理「已进卷 + 有摘要」的条目（in_volume_where + summaries），
而新导入的条目是 hold 待审、还没摘要，assign 覆盖不到。本模块在导入落库后
立即跑，只按标题/正文的规则判定（不依赖摘要/LLM/四态），让每条新收藏一进来
就有可见分类。判定口径复用 plan_structure.classify()，与存量同规则。

**写什么**
- items.intent_source：matched/default/unjudged（Q67 口径，单列 update）
- topic_entries：uid → topic_id，on conflict 覆盖（幂等，重导会刷新分类）

**办公 / 商业的可见分类（R32）**
- design 域且命中 PPT/演示/模板/述职等 → 「办公与演示」，否则 → 「设计与影像」
- business 域 → 「商业与零售」
- 其余域 → 既有主题（沿用 topic_grow 的 domain→topic 映射的常用部分）
- 判不出 → 不写 topic_entries，intent_source=unjudged（进待归类，不硬塞）

**边界**：不碰四态/keep_*/POLICY_VERSION；不写 items 的其他列；不改 ima；
dry_run 全程只读。本模块不负责建主题（seed 由 topic_grow seed 负责），
找不到目标主题时明确报错，避免静默丢分类。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import plan_structure as ps  # noqa: E402
from core import store  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

# 办公信号：design 域里命中这些词归「办公与演示」而非「设计与影像」。
OFFICE_RE = re.compile(
    r"ppt|演示|幻灯片|述职|汇报|模板|版式|排版|wps|excel|表格|文档|办公|封面|作品集", re.I
)

# 领域 → 主题名。与 topic_grow 的 domain→group→topic 常用映射一致，
# 叠加 R32 的办公/商业细分。未列出的域返回 None（不硬塞）。
DOMAIN_TO_TOPIC = {
    "ai": "AI 与效率",
    "music": "音乐与乐器",
    "hardware": "数码与工具",
    "game": "数码与工具",
    "design": "设计与影像",
    "video": "设计与影像",
    "fashion": "生活与形象",
    "home": "生活与形象",
    "food": "生活与形象",
    "fitness": "生活与形象",
    "outdoor": "户外与出行",
    "auto": "户外与出行",
    "movie": "影视与读书",
    "reading": "影视与读书",
    "sports": "体育与竞技",
    "health": "健康与育儿",
    "fixit": "家居维修",
    "business": "商业与零售",
}
OFFICE_TOPIC = "办公与演示"
BUSINESS_TOPIC = "商业与零售"


def topic_for(title: str, text: str) -> tuple[str | None, dict]:
    """按规则判定 (主题名, classify 结果)。主题名为 None 表示判不出，不硬塞。"""
    cls = ps.classify_item(title, (text or "")[:800] or title)
    domains = cls.get("domains") or []
    if not domains:
        return None, cls
    domain = domains[0]
    if domain == "design" and OFFICE_RE.search(f"{title} {text[:400]}"):
        return OFFICE_TOPIC, cls
    if domain == "business":
        return BUSINESS_TOPIC, cls
    return DOMAIN_TO_TOPIC.get(domain), cls


def _topic_id(conn: sqlite3.Connection, name: str) -> int | None:
    row = conn.execute("select id from topics where name=?", (name,)).fetchone()
    return int(row[0]) if row else None


def tag_one(conn: sqlite3.Connection, uid: str, title: str, text: str,
            *, dry_run: bool = False) -> dict:
    """给单条落库条目写分类。返回 {topic, intent_source, written}。"""
    topic_name, cls = topic_for(title, text)
    source = cls.get("intent_source", "unjudged")
    if dry_run:
        return {"topic": topic_name, "intent_source": source, "written": False}
    # intent_source 单列更新（不动 upsert_item 的 17 列，不碰四态）
    conn.execute("update items set intent_source=? where uid=?", (source, uid))
    if topic_name:
        tid = _topic_id(conn, topic_name)
        if tid is None:
            raise ValueError(f"主题 {topic_name!r} 不存在，请先运行 topic_grow seed")
        conn.execute(
            "insert into topic_entries(uid, topic_id, score, reason, assigned_at)"
            " values (?, ?, ?, ?, ?)"
            " on conflict(uid) do update set topic_id=excluded.topic_id,"
            " score=excluded.score, reason=excluded.reason, assigned_at=excluded.assigned_at",
            (uid, tid, 0.9, "导入规则：领域判定命中", store.utc_now()),
        )
    conn.commit()
    return {"topic": topic_name, "intent_source": source, "written": True}


def tag_uids(conn: sqlite3.Connection, rows: list[tuple[str, str, str]],
             *, dry_run: bool = False) -> dict:
    """批量标注 rows=[(uid, title, text)]。返回统计。"""
    stats = {"tagged": 0, "unjudged": 0, "failed": 0}
    for uid, title, text in rows:
        try:
            res = tag_one(conn, uid, title, text, dry_run=dry_run)
            if res["topic"]:
                stats["tagged"] += 1
            else:
                stats["unjudged"] += 1
        except Exception as exc:  # noqa: BLE001 单条隔离
            stats["failed"] += 1
            print(f"  ? 标注失败 {uid}: {type(exc).__name__}: {exc}")
    return stats


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="给已入库条目按规则补主题分类")
    ap.add_argument("--db", default=str(ROOT / "config" / "state" / "catalog.sqlite3"))
    ap.add_argument("--platform", default="", help="只处理该 platform，如 wechatfav")
    ap.add_argument("--only-empty", action="store_true", help="只处理还没有 topic_entries 的条目")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    sql = ("select i.uid, i.title, "
           "(select t.text from transcripts t where t.uid=i.uid limit 1) as text "
           "from items i where 1=1")
    params: list = []
    if args.platform:
        sql += " and i.platform=?"
        params.append(args.platform)
    if args.only_empty:
        sql += " and not exists (select 1 from topic_entries e where e.uid=i.uid)"
    rows = [(r["uid"], r["title"] or "", r["text"] or "")
            for r in conn.execute(sql, params)]
    print(f"待标注 {len(rows)} 条（platform={args.platform or 'all'}）")
    stats = tag_uids(conn, rows, dry_run=args.dry_run)
    conn.close()
    print("标注汇总:", stats)
    if args.dry_run:
        print("（dry-run：均未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
