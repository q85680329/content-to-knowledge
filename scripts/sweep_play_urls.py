#!/usr/bin/env python
"""扫收藏列表接口，把播放地址批量写回 items 表。

背景（2026-12-04）：/aweme/v1/web/aweme/detail/ 被账号级风控封锁（200 空响应），
但收藏列表接口 /aweme/v1/web/aweme/listcollection/ 一直正常，且响应自带
video.play_addr.url_list。本脚本翻完整个收藏列表，把每条待转录条目的
播放地址（最多 4 条）+ 采集时间写回 items.play_urls / items.play_urls_at，
供 transcribe_batch 直接取用，彻底绕开详情接口。

用法：
    python scripts/sweep_play_urls.py            # 全量扫描
    python scripts/sweep_play_urls.py --max-pages 10   # 限制页数（调试）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "douyin-favorites-to-knowledge" / "src"))

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "play_urls" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN play_urls TEXT DEFAULT ''")
    if "play_urls_at" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN play_urls_at TEXT DEFAULT ''")
    conn.commit()


def pending_ids(conn: sqlite3.Connection, only: set[str] | None = None,
                scope: str = "pending") -> set[str]:
    """按 scope 决定扫哪些条目。

    pending（原默认）：只扫待转录的。
    keyframe：视频帧 OCR 待处理的视频——本地媒体已随 _trash 清理，且旧地址
              会过期（12-04 签发的实测 403），不刷新就下不到帧。
    all：全部条目。
    --ids 给定时优先，用于精确修复。
    """
    if only:
        return only
    if scope == "keyframe":
        sql = ("select native_id from items where media_kind = 'video'"
               " and decision_layer != 'excluded'"
               " and (keyframe_status = '' or keyframe_status is null)")
    elif scope == "all":
        sql = "select native_id from items"
    else:
        sql = "select native_id from items where transcript_status = 'not_requested'"
    return {r[0] for r in conn.execute(sql).fetchall()}


def save_urls(conn: sqlite3.Connection, hits: dict[str, list[str]]) -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    cur = conn.cursor()
    n = 0
    for native_id, urls in hits.items():
        cur.execute(
            "update items set play_urls = ?, play_urls_at = ? where native_id = ?",
            (json.dumps(urls[:4]), now, native_id),
        )
        n += cur.rowcount
    conn.commit()
    return n


async def sweep(max_pages: int, page_size: int, only: set[str] | None = None,
                scope: str = "pending") -> None:
    from douyin_favorites_knowledge.browser_collector import BrowserCollector

    conn = sqlite3.connect(DB, timeout=30)
    ensure_columns(conn)
    wanted = pending_ids(conn, only, scope)
    print(f"待覆盖条目：{len(wanted)} 条", flush=True)

    found: dict[str, list[str]] = {}
    swept = 0
    collector = BrowserCollector()
    await collector.open(headless=True)
    try:
        await collector.navigate()
        cursor = 0
        for page in range(1, max_pages + 1):
            result = await collector.fetch_page(cursor=cursor, count=page_size)
            if not result.get("ok"):
                print(f"第 {page} 页返回异常：{result}", flush=True)
                break
            for item in result["items"]:
                swept += 1
                nid = item["aweme_id"]
                if nid in wanted and nid not in found and item.get("play_urls"):
                    found[nid] = item["play_urls"]
            if page % 10 == 0:
                print(
                    f"  已扫 {page} 页 / {swept} 条，命中 {len(found)}/{len(wanted)}",
                    flush=True,
                )
            if not result.get("has_more"):
                print("列表已到末尾", flush=True)
                break
            cursor = int(result.get("cursor") or 0)
            await asyncio.sleep(0.8)
    finally:
        await collector.close()

    n = save_urls(conn, found)
    conn.close()
    missed = len(wanted) - len(found)
    print(f"扫描完成：翻页 {page} 页 / 列表 {swept} 条，命中并入库 {n} 条，未命中 {missed} 条",
          flush=True)
    if missed:
        print("未命中多为图文/失效条目，转录阶段会按原逻辑兜底", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="扫收藏列表回填播放地址")
    parser.add_argument("--max-pages", type=int, default=300)
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument(
        "--ids", default="",
        help="只回填这些 native_id（逗号分隔），用于修复已转写条目",
    )
    parser.add_argument(
        "--scope", default="pending", choices=("pending", "keyframe", "all"),
        help="pending=待转录（原默认）｜keyframe=视频帧待处理｜all=全部",
    )
    args = parser.parse_args()
    only = {x.strip() for x in args.ids.split(",") if x.strip()} or None
    asyncio.run(sweep(args.max_pages, args.page_size, only, args.scope))


if __name__ == "__main__":
    main()
