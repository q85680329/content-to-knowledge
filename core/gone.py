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
    """条目又回来了（用户加回收藏）→ 清掉标记。

    【唯一写点】清 gone_at 的 SQL 只此一处，批量恢复 `restore_on_reseen`
    也调它——避免同一事实两处表述（两段 UPDATE 各自演化，迟早分叉）。

    【提交策略】只有真的改了才 commit。批量恢复时绝大多数条目没被标过
    gone，逐条 UPDATE 的 rowcount 都是 0，不提交就没有写放大。
    """
    ensure_gone_columns(conn)
    cur = conn.execute(
        "update items set gone_at='' where uid=? and gone_at!=''", (uid,))
    changed = cur.rowcount > 0
    if changed:
        conn.commit()
    return changed


def restore_on_reseen(conn: sqlite3.Connection, seen_uids: set[str]) -> list[str]:
    """把「本次同步又看到了」的失效条目恢复（清 gone_at）。

    【为什么必须在这里恢复，而不是靠 md 存在与否】
    抖音笔记的 md 是**档案**：用户取消收藏不会删 md。所以「md 还在」不能证明
    条目仍被收藏；反过来「md 不在」也永远不会发生（取消收藏不删 md）——
    这就是 `catalog.rebuild()` 里「md 不在目录里 → 打 gone_at」判据在抖音侧
    永远空转的根因（core/catalog.py:192-214 有完整说明）。

    【可靠信号】采集侧这一轮在收藏夹里又看到了这条 = 用户把它加回收藏了。
    抖音 uid 恒为 `douyin:<aweme_id>`，且「取消收藏 → 加回」是同一个 aweme_id，
    所以 uid 相同即可判定为「同一条被重新收藏」，无需额外字段。

    【安全边界】
    - 只清 gone_at，不动四态/归卷/摘要——恢复后由正常判定链重新归位，
      避免「恢复」动作顺手改了不该改的判定。
    - 逐条走 `unmark_gone`（单条一提交，不持长事务）——rejudge_uids.py 曾因
      长事务持锁出过大问题，这里不再重复那个模式。
    - 返回实际恢复的 uid 列表，供调用方写日志/告警。

    【为什么不用 sync_gone 的 seen_uids 全量比对】
    全量比对要求采集侧给出**完整**收藏列表，而抖音采集是**增量滚动**
    （browser_collector._collect: `while len(collected) < max_items`），
    拿到的永远是前 N 条新收藏。把「只拉到前 300 条」当成全量，会把
    后面的老收藏全判成失效——历史上 B站 411 条被误杀就是这么来的
    （core/catalog.py:151 有案底）。所以这里只做「增量恢复」，不做「全量判失效」。
    """
    ensure_gone_columns(conn)
    if not seen_uids:
        return []
    restored: list[str] = []
    for uid in seen_uids:
        if unmark_gone(conn, uid):
            restored.append(uid)
    return restored


# 【R244 2026-12-18】采集侧「本轮看到的收藏」快照的字段名。
# 唯一来源 = 子项目 sync 输出的 JSON 摘要（douyin_favorites_knowledge/cli.py
# 的 seen_aweme_ids）。这里列成常量而不是散字面量，是为了将来子项目改字段名
# 时能一处改完，而不是全局搜字符串。
SEEN_AWEME_IDS_KEY = "seen_aweme_ids"

# 抖音 uid 前缀。抖音条目的 native_id 就是 aweme_id，uid 恒为 `douyin:<aweme_id>`。
DOUYIN_UID_PREFIX = "douyin:"


def seen_uids_from_sync_payload(payload: dict[str, Any]) -> set[str]:
    """从采集侧 sync 输出的 payload 里取「本轮收藏列表里真实存在的 uid」。

    【这个字段为什么必须由采集侧提供】
    抖音笔记的 md 是档案——用户取消收藏不会删 md；反过来，采集侧也会因为
    账本命中而**跳过**重新收藏的条目（不重写 md）。所以宿主侧从文件系统
    或从「md 有没有」都拿不到「收藏夹里现在有哪些」这个事实。只有采集器
    在浏览器里看到的收藏列表是权威的。

    【安全边界】
    - 只取字符串、只补 `douyin:` 前缀，取不到就是空集合（不做任何猜测）；
    - 不做全量比对：这个集合只用来「增量恢复」，绝不用于判失效
      （见 restore_on_reseen 的说明与 B站 411 条误杀案底）。
    """
    if not isinstance(payload, dict):
        return set()
    raw = payload.get(SEEN_AWEME_IDS_KEY)
    if not isinstance(raw, (list, tuple, set)):
        return set()
    uids: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            item = item.get("aweme_id")
        if not isinstance(item, str):
            continue
        native_id = item.strip()
        if not native_id:
            continue
        if native_id.startswith(DOUYIN_UID_PREFIX):
            uids.add(native_id)
        else:
            uids.add(f"{DOUYIN_UID_PREFIX}{native_id}")
    return uids


def restore_from_sync_payload(
    conn: sqlite3.Connection, payload: dict[str, Any]
) -> list[str]:
    """采集侧同步后的**唯一**恢复入口：用户「加回收藏」→ 自动清 gone_at。

    调用方：
    - `core/cli.py cmd_sync`（knowledge.cmd sync 全量链路）
    - `scripts/refresh_new_favorites.py`（12:30/21:30 定时增量刷新）

    返回实际恢复的 uid 列表（空列表 = 本轮没有需要恢复的）。
    """
    return restore_on_reseen(conn, seen_uids_from_sync_payload(payload))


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


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=标记侧空转；恢复侧真相源 restore_on_reseen/restore_from_sync_payload
def gone_uids(conn: sqlite3.Connection) -> set[str]:
    """已失效条目的 uid 集合（建卷时要排除）。"""
    ensure_gone_columns(conn)
    return {
        r[0] for r in conn.execute(
            "select uid from items where gone_at is not null and gone_at != ''")
    }
