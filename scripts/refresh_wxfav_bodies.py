#!/usr/bin/env python
"""定向刷新微信收藏里"正文抓取失败/过短"的公众号条目（默认 dry-run）。

为什么需要它：ingest_sources 重复导入同 uid 会跳过（保护已有摘要/纠错），
所以已入库的低正文条目不会因为"以后开了自动补抓"自动更新。本脚本只处理
确实需要补的条目：platform=wechatfav + 公开 mp.weixin.qq.com 链接 +
正文 <300 字或含 Moect 的「未取得文章正文」提示。

安全约束（Q192）：
- 默认 dry-run，必须 --apply 才写；写前自动备份数据库；
- 只请求公开文章页（复用 enrich_wechat，无 Cookie/不碰微信库）；
- 只在新正文显著更好（+100 字且至少 1.5 倍）时才覆盖，失败保留原文；
- 写库只用 store.save_transcript，不碰四态/决策/ima/topic；
- 正文变了就把对应摘要标 needs_rewrite，由守护重生成，不在这里直接调 LLM。
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402
from core.body_improve import (  # noqa: E402  判据与阈值单一来源（R264）
    MIN_GAIN,
    MIN_RATIO,
)
from core.body_improve import is_improvement as _is_improvement  # noqa: E402
import enrich_wechat as ew  # noqa: E402
import ingest_generic as ig  # noqa: E402
import source_adapters as sa  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
FAIL_MARK = "未取得文章正文"
# 【R272 修正】候选阈值必须与实际补抓判据一致。
# 原值 300 与 enrich_wechat.MIN_ENRICH_CHARS（200）不一致 → 200~300 字之间的
# 条目会被本脚本**选中**，但 enrich_doc 内部 needs_enrich() 判为「不需要补抓」
# → 报出误导性的「未启用」（看着像脚本没开，实际是判据不匹配）。
# 统一成 200：候选 = 真会被补抓的那些。
MIN_OLD_CHARS = ew.MIN_ENRICH_CHARS
# MIN_GAIN / MIN_RATIO 已从 core.body_improve 导入（见文件头），不再本地硬编码（R264）。


def is_improvement(old: str, new: str) -> bool:
    """新正文必须显著更长才覆盖；纯图片/验证页/摘要都过不了这关。

    【R264 2026-12-19】本地实现已删除，改用 core.body_improve.is_improvement
    —— 与 scripts/enrich_retry.py 共用同一判据与同一组阈值
    （此前两个文件各写一份 MIN_GAIN/MIN_RATIO，自检守卫还把双写固化成标准）。
    """
    return _is_improvement(old, new)


def candidates(conn: sqlite3.Connection, only: set[str] | None = None) -> list[sqlite3.Row]:
    rows = conn.execute(
        """select i.uid, i.native_id, i.title, i.author, i.source_url, i.note_path,
                  t.text as body
           from items i join transcripts t on t.uid = i.uid
           where i.platform = 'wechatfav'
             and i.source_url like 'https://mp.weixin.qq.com/%'
             and (length(t.text) < ? or instr(t.text, ?) > 0)
           order by length(t.text)""",
        (MIN_OLD_CHARS, FAIL_MARK),
    ).fetchall()
    return [r for r in rows if not only or r["uid"] in only]


def refresh_one(conn: sqlite3.Connection, row: sqlite3.Row, *, apply: bool,
                pause: float, timeout: int) -> tuple[bool, str]:
    doc = sa.SourceDoc(
        text=row["body"] or "", title=row["title"] or "", author=row["author"] or "",
        url=row["source_url"] or "", platform="wechatfav",
        seed=f"refresh:{row['uid']}",
    )
    new_doc, info = ew.enrich_doc(doc, pause=pause, timeout=timeout)
    if not info["ok"]:
        # 【R272 修正】区分两种「没抓到」，别混成一句话：
        #   · 「未启用」= enrich_doc 的**初始 reason**，实际是
        #     needs_enrich() 判定为「不需要补抓」时的**未覆盖默认值**
        #     （reason 没被改写，看着像"功能没开"，实际是判据不匹配）。
        #     R272 实测：本脚本候选用 <300 字，而 needs_enrich 用 <200 字，
        #     于是 200~300 字之间的条目被本脚本选中、又被 needs_enrich 判掉 →
        #     报「未启用」，**误导**（看着像脚本坏了）。
        #   · 真正的失败是抓到了页面但没正文（验证页/已删除/图片页）。
        _reason = info.get("reason") or ""
        if _reason == "未启用":
            return False, ("不需补抓（正文已达 enrich 的阈值 "
                           f"{info.get('before')} 字），保留原正文")
        return False, f"补抓失败（{_reason[:80]}），保留原正文"
    if not is_improvement(doc.text, new_doc.text):
        return False, f"提升不足（{info['before']}→{info['after']} 字），保留原正文"
    if not apply:
        return True, f"将更新 {info['before']}→{info['after']} 字"
    text = new_doc.text
    store.save_transcript(
        conn, uid=row["uid"], native_id=row["native_id"], text=text,
        duration=0, model="enrich-refresh", status="ok",
        halluc_status="clean", halluc_note="公众号公开正文补抓，跳过幻觉检测",
        platform="wechatfav",
    )
    conn.execute(
        """update transcripts set polished=?, polish_status='ok',
               polish_model='enrich-refresh',
               polish_note='公开文章补抓正文，无需 LLM 纠错'
           where uid=?""", (text, row["uid"]))
    conn.execute(
        "update items set transcript_len=?, transcript_status='ok' where uid=?",
        (len(text), row["uid"]),
    )
    cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
    if "needs_rewrite" in cols:
        store.mark_needs_rewrite(conn, row["uid"])
    note_path = Path(row["note_path"] or "")
    if note_path.is_file():
        note_path.write_text(
            ig.make_note(row["uid"], row["native_id"], row["title"] or "",
                         row["author"] or "", row["source_url"] or "",
                         "wechatfav", text),
            encoding="utf-8",
        )
    conn.commit()
    return True, f"已更新 {info['before']}→{info['after']} 字（摘要待重写）"


def main() -> int:
    ap = argparse.ArgumentParser(description="定向刷新微信收藏公众号正文（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真正写库；不加则只预览")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--uid", action="append", default=[], help="只处理指定 uid（可重复）")
    ap.add_argument("--pause", type=float, default=0.35)
    ap.add_argument("--timeout", type=int, default=ew.DEFAULT_TIMEOUT)
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"数据库不存在：{db}")
        return 2
    only = set(args.uid) or None
    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = candidates(conn, only)
    print(f"候选 {len(rows)} 条｜模式 {'写库' if args.apply else 'dry-run（不写库）'}")
    if not rows:
        conn.close()
        return 0
    if args.apply:
        backup = db.with_name(db.name + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(db, backup)
        print(f"已备份数据库：{backup}")
    updated = 0
    for row in rows:
        try:
            changed, msg = refresh_one(conn, row, apply=args.apply,
                                       pause=args.pause, timeout=args.timeout)
            updated += int(changed)
            print(f"  [{'更新' if changed else '跳过'}] {row['title'][:34]}：{msg}")
        except Exception as exc:  # noqa: BLE001 单条失败不影响其它
            print(f"  [跳过] {row['title'][:34]}：{type(exc).__name__}: {exc}")
    conn.close()
    print(f"\n完成：{'更新' if args.apply else '预计更新'} {updated}/{len(rows)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
