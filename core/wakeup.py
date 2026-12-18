"""Q74（2026-12-05）：收工即停 → 改成「收工不落单，新活有人接」。

**问题**：守护只处理已有条目，**不采集**。采集是
`refresh_new_favorites.py` 单独跑的（计划任务，通常一天一次）。
于是：用户新收藏一条 → 守护在 sleep 里 → 要等到下次计划任务才处理。

**解法**：守护的等待期分成「短睡 + 探活」两段——短睡后检查
「有没有新收藏」，有就立刻同步并处理；没有就继续长睡。

**为什么不直接让守护采集**：采集要开浏览器、走抖音接口，账号级风控很敏感
（实测详情接口已被封锁）。让守护每轮都探活会把风控打满——实测看护的
「冷却 180 分钟」就是这么来的。**折中**：等待期里低频探活（默认 10 分钟
一次），且探活本身是轻量的（只比对本地条目的 uid 集合，不拉详情）。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path


def newest_item_age(conn: sqlite3.Connection) -> float:
    """库里最新一条收藏的「年龄」（秒）。库里空则返回很大值。"""
    row = conn.execute(
        "select max(last_seen) from items where last_seen != ''"
    ).fetchone()
    latest = (row[0] or "") if row else ""
    if not latest:
        return 1e12
    # last_seen 形如 2026-12-05T13:10:47+00:00
    try:
        from datetime import datetime, timezone
        ts = datetime.fromisoformat(latest.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except ValueError:
        return 1e12


def has_new_items(conn: sqlite3.Connection, since_seconds: float) -> bool:
    """最近 since_seconds 秒内有没有新条目进来。"""
    age = newest_item_age(conn)
    return age <= since_seconds


def should_sync_now(conn: sqlite3.Connection, *, interval: float = 600.0,
                    min_idle: float = 0.0) -> bool:
    """该不该现在去同步新收藏。

    - 库里最近有动静（min_idle 秒内有过新条目）→ 刚同步过，别再打接口
    - 距上次同步超过 interval → 该探活了
    """
    if has_new_items(conn, min_idle):
        return False
    return newest_item_age(conn) >= interval


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=唤醒等待旧入口；真相源 should_sync_now()
def sleep_with_watch(
    conn: sqlite3.Connection,
    seconds: float,
    *,
    interval: float = 600.0,
    tick: float = 30.0,
) -> bool:
    """分片睡眠，每 tick 检查一次是否该同步。

    返回 True 表示「期间发现有新收藏，该去同步了」。
    """
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(min(tick, max(0.0, end - time.time())))
        try:
            if should_sync_now(conn, interval=interval):
                return True
        except sqlite3.Error:
            continue
    return False
