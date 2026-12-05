"""Q55（2026-12-05）：用 tenacity 统一「等写锁」的重试。

**为什么统一**：SQLite 写锁是本项目最常见的临时故障——守护的审查子进程
事务横跨几十次 LLM 调用，每 10 条才 commit，锁窗虽然只在 commit 瞬间出现，
但一旦撞上就得等。原来的写法在三处重复：

    for attempt in range(20):
        try:
            conn.execute(ddl)
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt == 19:
                raise
            time.sleep(30)

三份复制意味着改一处忘两处——而「等多久、重试几次」这种数字是最容易
被改坏的（改错就是「迁移卡 10 分钟」或「直接失败」）。

**行为完全不变**（计划要求「只做替换，不改行为」）：
- 只在错误信息含 "locked" 时重试；
- 固定 30s 间隔（tenacity 的 wait_fixed）；
- 最多 20 次；
- 非锁类错误立即抛出。
"""

from __future__ import annotations

import sqlite3
import time

from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_fixed,
)

# 等写锁的退避参数：20 次 × 30s ≈ 10 分钟。
# 守护的 commit 窗口很窄，总能在某个窗口挤进去。
LOCK_ATTEMPTS = 20
LOCK_WAIT_SECONDS = 30


def _is_locked(exc: BaseException) -> bool:
    """是不是「数据库被锁」这类可重试的临时错误。

    只看 "locked"：**非锁类错误立即抛出**——比如 SQL 语法错、约束冲突，
    重试 20 次也只是白等 10 分钟。
    """
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)


retry_on_lock = retry(
    retry=retry_if_exception(_is_locked),
    wait=wait_fixed(LOCK_WAIT_SECONDS),
    stop=stop_after_attempt(LOCK_ATTEMPTS),
    reraise=True,      # 重试用尽后抛原异常（不包成 RetryError）
)


@retry_on_lock
def _execute_locked(conn: sqlite3.Connection, sql: str, params=()) -> None:
    conn.execute(sql, params)
