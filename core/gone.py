"""Q68 / Q51（2026-12-05）：失效检测 —— 取消收藏 / 视频被删的条目。

**问题**：此前 `catalog.rebuild()` 把「从知识库消失的条目」**直接 delete**
——用户取消收藏或视频被删，条目连同摘要、转录、主题归属**全部消失**，
不可恢复。而这个项目的前提是「收藏是资产，删不得」。

**改法**：
1. `items.gone_at` 字段：标记失效时刻，不是删除；
2. `rebuild()` 遇到消失的条目 → 打 gone_at 标记并**保留记录**；
3. 建卷时排除 gone_at 的条目（它们已经不在 ima 里了）；
4. 用户把收藏加回来 → gone_at 清空，自动回到主卷。

**为什么不用「探测链接是否 404」**（Karakeep/ArchiveBox 的做法）：
实测抖音的**详情接口已被账号级风控封锁**（见 transcribe_batch.fetch_urls
的注释：2026-04 修复时详情接口被封，2 小时窗口导致每波必败）。
拿不到 ≠ 失效，用它判定会产生大量假失效。
本项目的可靠信号是**「同步时它不在收藏列表里了」**——采集侧本来就要拉
全量收藏，比对 uid 集合是准确的。

**Q51 归档快照**：Karakeep 的思路是「收藏时存整页快照 + 视频副本 + 截图」。
本项目已经有视频副本（media/douyin/）与关键帧截图（OCR 后落 items.ocr_text），
缺的是**整页快照**。抖音是 SPA，静态快照拿不到有意义的内容，
所以这一半标记为「不适用」，在文档里说明理由。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any


def ensure_gone_columns(conn: sqlite3.Connection) -> None:
    """加 gone_at 字段（幂等）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    if "gone_at" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN gone_at TEXT DEFAULT ''")
        conn.commit()


def mark_gone(conn: sqlite3.Connection, uid: str) -> bool:
    """标记条目已失效（取消收藏 / 被删）。返回是否真的改了。"""
    ensure_gone_columns(conn)
    cur = conn.execute(
        "update items set gone_at=? where uid=? and (gone_at is null or gone_at='')",
        (datetime.now(timezone.utc).isoformat(timespec="seconds"), uid),
    )
    conn.commit()
    return cur.rowcount > 0


def unmark_gone(conn: sqlite3.Connection, uid: str) -> bool:
    """条目又回来了（用户加回收藏）→ 清掉标记。"""
    ensure_gone_columns(conn)
    cur = conn.execute(
        "update items set gone_at='' where uid=? and gone_at!=''", (uid,))
    conn.commit()
    return cur.rowcount > 0


def sync_gone(
    conn: sqlite3.Connection,
    seen_uids: set[str],
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """用「本次同步看到的 uid 集合」比对库内记录，标出失效的条目。

    - seen 里有、库里没有 → 新条目（由 upsert 处理）
    - 库里有、seen 里没有 → **失效**（取消收藏或被删）→ 标 gone_at

    注意：只处理「曾经成功同步过」的条目。`transcript_status='not_requested'`
    且从未处理过的条目可能只是还没被采集到，不能算失效。
    """
    ensure_gone_columns(conn)
    gone: list[str] = []
    restored: list[str] = []
    for row in conn.execute(
        "select uid, gone_at, transcript_status from items"
    ).fetchall():
        uid = row["uid"]
        was_gone = (row["gone_at"] or "").strip()
        if uid in seen_uids:
            if was_gone:
                restored.append(uid)
            continue
        # 不在本次同步里 → 可能失效
        # 判据收紧：只有「已经处理过」（转录 ok/empty、摘要 ok、或已落图）
        # 的条目才算失效——从未处理过的条目可能只是还没轮到。
        if (row["transcript_status"] or "") in ("not_requested",):
            continue
        if not was_gone:
            gone.append(uid)

    if apply:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for uid in gone:
            conn.execute("update items set gone_at=? where uid=?", (now, uid))
        for uid in restored:
            conn.execute("update items set gone_at='' where uid=?", (uid,))
        conn.commit()
    return {"gone": gone, "restored": restored,
            "gone_count": len(gone), "restored_count": len(restored)}


def gone_uids(conn: sqlite3.Connection) -> set[str]:
    """已失效条目的 uid 集合（建卷时要排除）。"""
    ensure_gone_columns(conn)
    return {
        r[0] for r in conn.execute(
            "select uid from items where gone_at is not null and gone_at != ''")
    }
