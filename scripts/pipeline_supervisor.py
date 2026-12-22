#!/usr/bin/env python
"""流水线看护进程：守护进程死了自动拉起，失败条目自动重试，最后出报告。

用户要求（2026-12-03）：
1. 中途卡住/崩溃 → 自动重启重试；
2. 全部跑完后给出成功/失败清单，附日志。

工作机制
--------
- 通过 127.0.0.1:18735 探测守护进程是否存活（与 daemon 的单实例锁同一端口）。
- daemon 退出后：若仍有待办 → 重新拉起（最多 MAX_RESTARTS 次）。
- 若退出原因是连续无进展（rc=1）且存在 status='failed' 的转录 →
  把这些失败条目重置回 not_requested 触发重试波次（最多 RETRY_WAVES 次）。
  失败条目的媒体文件未被删除，重试不重复下载。
- 待办清零（或重试波次用尽）→ 调 final_report.py 生成清单报告后退出。

用法：python scripts/pipeline_supervisor.py
日志：logs/supervisor.log
"""

from __future__ import annotations

import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc_flags  # noqa: E402  统一的无窗口启动方式，见 proc_flags.py

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.failure_class import classify_failure  # noqa: E402  Q50 失败三分类
from core import store  # noqa: E402  重写队列唯一口径（count_rewrites）
from core.daemon_ports import (  # noqa: E402  端口与存活判定单一来源（R264）
    DAEMON_LOCK_PORT as LOCK_PORT,
    SUPERVISOR_LOCK_PORT as SUP_LOCK_PORT,
)
from core.daemon_ports import daemon_alive as _daemon_alive  # noqa: E402
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
DB = ROOT / "config" / "state" / "catalog.sqlite3"


def _ro_conn() -> sqlite3.Connection:
    """S5：只读统一入口（mode=ro + Row 工厂，与 console/daemon 同形）。"""
    conn = sqlite3.connect(f"file:{Path(DB).as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


LOG_FILE = ROOT / "logs" / "supervisor.log"

# LOCK_PORT / SUP_LOCK_PORT 已从 core.daemon_ports 导入（见文件头），不再本地硬编码。
# 看护自己的单实例锁端口与守护的 18735 区分开。
# 2026-12-04 23:08 教训：watchdog 与 supervisor 都去拉守护，
# 两个 supervisor 实例同时抢同一个守护锁 → 互相 rc=5 → 10 次「崩溃」
# 额度在 20 秒内烧光 → 看护放弃 → 流水线彻底停下。
# 看护之间也要互斥：同一时刻只允许一个 supervisor 在拉守护。
MAX_RESTARTS = 10        # daemon 崩溃后最多拉起次数（防死循环烧 GPU）
RETRY_WAVES = 5          # 失败转录的重试波次上限（过夜覆盖）
# 单条转录最多试几次。此前这个上限只存在于 failure_class.should_retry
# 的函数签名里（从未被调用），实际是「看护重启就重新计数」的无限重试。
MAX_TRANSCRIPT_ATTEMPTS = 3
RETRY_COOLDOWN_MIN = 45  # 首波冷却基数；后续波次逐波加长（45/90/135/180 分钟）
CHECK_INTERVAL = 60      # 存活探测间隔（秒）
MAX_TOTAL_HOURS = 24     # 看护总时长上限，防止永远挂机


def log(msg: str, level: str = "info", **fields) -> None:
    # Q85（2026-12-05）：走 core/logio 双写轮转（txt 10MB×5 + JSONL 侧车）；
    # 时间戳统一为完整日期，控制台告警的时间解析（console_server.py:184）
    # 正好匹配该格式。logio 不可用时退回裸追加。
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        from core.logio import DualLogger
        DualLogger(LOG_FILE, step="supervisor").write(msg, level=level, **fields)
    except Exception:
        try:
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def daemon_alive() -> bool:
    """守护是否存活。

    【R264 2026-12-19】本地实现已删除，改用 core.daemon_ports.daemon_alive
    （bind 口径）。

    旧实现用 `socket.create_connection` 探测——**这正是
    pipeline_watchdog.daemon_alive 的注释里点名不可靠的口径**：
    「connect 在 Windows 上残留监听也会假成功，只有 bind 的结果与守护自己
    的判断等价」。

    后果不是理论上的：残留监听让 connect 假成功 → supervisor 误判
    「守护活着」→ 不拉守护 → 流水线停摆；而 watchdog 用 bind 判出来是
    「不在」→ 两个进程对同一件事各说各话。禁错清单 §7.6-B 记着同族案底
    （各写一份活实例判定，合起来死循环，2026-12-05 停摆原因）。

    现在两者共用 core.daemon_ports 的唯一实现（bind 口径，与守护自己的
    单实例锁判断等价）。
    """
    return _daemon_alive()


def pending_counts() -> dict[str, int]:
    """待办计数。**唯一来源 = 守护各阶段的 count_pending_* 函数**。

    2026-12-05/12-06 反复踩的坑：看护、看门狗各抄一份口径，每次都少排除
    一个终态（gave_up / no_body / filtered / attempts 到顶），于是
    「守护判 0、看护判有活」，两个进程对同一句话各说各话，流水线永远停不下来。

    R25：不再抄 SQL。除 `failed`（转录重试波次，守护自身不计数）外，
    全部直接调 pipeline_daemon 的计数函数——同一个函数，不可能再分叉。

    `topics` 故意不计入：主题归属是逐条 LLM，模型离线时永远归不完，
    计进去会让看门狗每 5 分钟拉起一次守护（空转）。它由守护收尾时
    有界排空，不属于「必须清零才能收工」的阶段。
    """
    import pipeline_daemon as daemon

    transcribe, polish, summarize = daemon.count_pending()
    conn = _ro_conn()
    try:
        # 只数**可重试**的失败：transcripts 表里 417 条 status='failed' 中，
        # 405 条对应 filtered、10 条 skipped_no_video——都是终态，重试一万次
        # 也不会有结果。口径必须与 reset_failed_for_retry() 完全一致。
        # Q103：再叠上 attempts 上限——试满 3 次的视为放弃，不再进待办。
        failed = int(conn.execute(
            "select count(*) from transcripts t "
            "join items i on i.uid = t.uid "
            "where t.status = 'failed' "
            "and i.transcript_status not in "
            "    ('ok', 'empty', 'filtered', 'skipped_no_video') "
            "and coalesce(t.attempts, 0) < ?",
            (MAX_TRANSCRIPT_ATTEMPTS,),
        ).fetchone()[0])
    finally:
        conn.close()

    return {
        "transcribe": int(transcribe),
        "failed": failed,
        "polish": int(polish),
        "summarize": int(summarize),
        "rewrite": daemon.count_pending_rewrite(),
        "images": daemon.count_pending_images(),
        "keyframes": daemon.count_pending_keyframes(),
        "faith": daemon.count_pending_faith(),
        "halluc": daemon.count_pending_halluc(),
        # 复核裁决置位的重建标记：守护已退出时，没有任何其它路径会重建卷，
        # 控制台改完 keep/drop 后卷会一直停在旧版。计进待办 = 拉起守护一次。
        "rebuild": 1 if daemon.needs_rebuild_flag() else 0,
    }


def has_work(counts: dict[str, int]) -> bool:
    """是否还有需要守护处理的工作（`rebuild` 也算：拉起后由守护重建卷）。"""
    return any(int(v) > 0 for v in counts.values())


def reset_failed_for_retry() -> int:
    """把转录失败条目重置回待转录，触发重试波次。返回重置条数。

    转录失败时 items.transcript_status 本就停留在 not_requested（守护每轮
    自然重试），所以本函数实际是防御性空转。绝不能只按 transcripts.status=
    'failed' join 就改——filtered 终态条目（历史失败后被过滤掉的）也有 failed
    转录行，会被错误复活成 not_requested+drop 幽灵积压（2026-12-04 20:20
    排障：274 条终态被打碎成 410 条幽灵）。必须保护终态。

    【Q50 2026-12-05】**失败三分类**：终态失败（视频已删、格式不支持、
    内容不可用）**不再重置**——重试一万次结果一样，而每次重试都要走一遍
    下载+解码，白白耗时间还让日志被无意义的错误刷满。

    分类口径见 core/failure_class.py：
      throttled 限流 → 重试（退避后）
      transient 临时 → 重试（立即）
      terminal  终态 → **不重试**
    """
    # S5：本函数会 update + commit，必须用读写连接（store.connect 统一迁移/PRAGMA）。
    # 不能用 _ro_conn()——mode=ro 下 update 会抛 readonly database。
    with store.connect(Path(DB)) as conn:
        rows = conn.execute(
            "select t.uid, t.error, coalesce(t.attempts, 0) as attempts "
            "from transcripts t "
            "join items i on i.uid = t.uid "
            "where t.status='failed' "
            "and i.transcript_status not in "
            "    ('ok', 'empty', 'filtered', 'skipped_no_video') "
            "and coalesce(t.attempts, 0) < ?",
            (MAX_TRANSCRIPT_ATTEMPTS,),
        ).fetchall()
        retryable: list[str] = []
        terminal = 0
        for r in rows:
            if classify_failure(r["error"] or "") == "terminal":
                terminal += 1
                continue
            retryable.append(r["uid"])
        if terminal:
            log(f"终态失败 {terminal} 条不再重试（重试无意义）")
        # 透明度：因次数用尽而放弃的也要报出来，否则「failed 从 2 变 0」
        # 看起来像修好了，其实是放弃了。
        given_up = conn.execute(
            "select count(*) from transcripts t join items i on i.uid = t.uid "
            "where t.status='failed' "
            "and i.transcript_status not in "
            "    ('ok', 'empty', 'filtered', 'skipped_no_video') "
            "and coalesce(t.attempts, 0) >= ?",
            (MAX_TRANSCRIPT_ATTEMPTS,),
        ).fetchone()[0]
        if given_up:
            log(f"已放弃 {given_up} 条（试满 {MAX_TRANSCRIPT_ATTEMPTS} 次仍失败）")
        if not retryable:
            return 0
        cur = conn.execute(
            "update items set transcript_status='not_requested' "
            "where uid in (%s)" % ",".join("?" * len(retryable)),
            retryable,
        )
        conn.commit()
        return int(cur.rowcount)


def start_daemon() -> subprocess.Popen:
    """拉起守护。

    为什么必须把守护的输出落到文件（2026-12-05 修复）
    ------------------------------------------------
    原来 stdout/stderr 全给 DEVNULL，守护启动即崩时**一点现场都不留**：
    看护日志只有一行「rc=5」，既不知道异常类型，也不知道是哪一行。
    于是整整一个多小时里，看护每 30 秒拉一次、每次秒退，而日志
    看起来像「已有实例在跑」——流水线静默停摆却没有任何线索。

    现在把两路输出都写进 logs/daemon-child.log，崩了就能直接看到
    traceback。用 "w" 覆盖而不是追加：这个文件只服务于「最近一次启动」，
    留着历史反而让人误读成本次现场（child-*.log 那边踩过同样的坑）。
    """
    log("拉起守护进程 pipeline_daemon.py …")
    # 注意：本模块只有 LOG_FILE（supervisor.log），没有 LOG_DIR；
    # 守护子日志与它同目录，用 LOG_FILE.parent 取，别再引用不存在的常量。
    child_log = LOG_FILE.parent / "daemon-child.log"
    child_log.parent.mkdir(parents=True, exist_ok=True)
    handle = open(child_log, "w", encoding="utf-8")
    proc = proc_flags.popen(
        [str(PY), str(ROOT / "scripts" / "pipeline_daemon.py")],
        cwd=str(ROOT),
        stdout=handle,
        stderr=subprocess.STDOUT,
        # 必须走 proc_flags：守护要拿到「隐藏控制台」，其下的 ffmpeg / whisper
        # 全都继承它，才不会在转录时一个个弹出黑窗口（2026-12-05 排查）。
    )
    # 句柄要等子进程退出后才能关；挂在 Process 上，随对象回收一起关掉，
    # 避免 Popen 期间句柄泄漏导致下次 "w" 打不开（Windows 上会 PermissionError）。
    proc._log_handle = handle  # noqa: SLF001
    return proc


def daemon_port_busy() -> bool:
    """探测守护锁端口是否真的被占用。

    不能靠退出码判断「是不是已有实例」：守护在端口被占时返回 0，
    而看护曾把 rc=5 当成「端口被占」放过——但当前代码根本不产生 5，
    于是真崩溃被当成正常，不计崩溃额度、无限重试（2026-12-05 停摆原因）。
    端口状态是唯一可靠信号，直接探。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        return False
    except OSError:
        return True
    finally:
        sock.close()


def acquire_supervisor_lock() -> socket.socket | None:
    """看护单实例锁。拿不到就说明已有 supervisor 在跑，本次直接退出。

    端口占用是「已有实例」的可靠信号：socket 由系统释放，
    进程崩溃不会留下死锁文件（与守护用同一个思路）。
    """
    guard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # 不设 SO_REUSEADDR：Windows 上它允许抢占已被监听的地址，
    # 互斥会失效（与守护的 acquire_lock 同一个坑）。
    try:
        guard.bind(("127.0.0.1", SUP_LOCK_PORT))
        guard.listen(1)
        return guard
    except OSError:
        guard.close()
        return None


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="流水线看护进程")
    ap.add_argument(
        "--waves", type=int, default=None,
        help=f"覆盖失败转录的重试波次（默认 {RETRY_WAVES}）。"
             "已知失败条目已试过若干波时，可用 1 避免多花数小时冷却空等。",
    )
    args = ap.parse_args()
    retry_waves = RETRY_WAVES if args.waves is None else max(0, args.waves)

    sup_lock = acquire_supervisor_lock()
    if sup_lock is None:
        log("已有看护进程在运行（端口 18736 被占用），本次退出")
        return 0

    started = time.time()
    deadline = started + MAX_TOTAL_HOURS * 3600
    restarts = 0
    waves_used = 0
    idle_zero = 0   # 连续「正常收工」次数，用于发现两侧口径分叉导致的空转（见 rc==0 分支）
    log(f"看护进程启动（最多重启 {MAX_RESTARTS} 次 / 重试波次 {retry_waves} / 时长上限 {MAX_TOTAL_HOURS}h）")

    counts = pending_counts()
    log(f"初始待办：{counts}")

    while time.time() < deadline:
        counts = pending_counts()

        if not has_work(counts):
            if counts["failed"] and waves_used < retry_waves:
                waves_used += 1
                if waves_used > 1:
                    cooldown = RETRY_COOLDOWN_MIN * waves_used
                    log(f"第 {waves_used}/{retry_waves} 波重试前冷却 {cooldown} 分钟"
                        f"（等待抖音风控解除，逐波加长）")
                    time.sleep(cooldown * 60)
                n = reset_failed_for_retry()
                log(f"第 {waves_used}/{retry_waves} 波重试：{n} 条失败转录重置回待转录")
                continue
            # 打印 failed 的去向：「全部待办清零」在 counts['failed']=417 时
            # 是一句误导的话——那 417 条是 filtered 终态条目残留的失败转录行，
            # 不属于任何阶段的待办，也不该被重试。不写清楚，下一个人看到
            # 「清零」和「失败 417」会以为又有一处口径打架。
            tail = ""
            if counts["failed"]:
                tail = (f"（另有 {counts['failed']} 条失败转录属于 filtered/终态条目，"
                        f"不重试，见 reset_failed_for_retry 的终态保护）")
            log(f"全部待办清零，停止看护，生成最终报告 …{tail}")
            subprocess.run([str(PY), str(ROOT / "scripts" / "final_report.py")],
                           cwd=str(ROOT),
                           # 同 watchdog：venv 的 python.exe 是转发器，
                           # 不给隐藏标志就会在收工时闪一个控制台窗口。
                           creationflags=proc_flags.HIDDEN)
            log("最终报告已生成，看护进程退出")
            return 0

        if daemon_alive():
            time.sleep(CHECK_INTERVAL)
            continue

        # 守护进程不在：有活就拉起
        log(f"守护进程未在运行，当前待办：{counts}")
        if counts["failed"] and counts["transcribe"] == 0 and waves_used < retry_waves:
            waves_used += 1
            n = reset_failed_for_retry()
            log(f"第 {waves_used}/{retry_waves} 波重试：{n} 条失败转录重置回待转录")

        run_started = time.time()
        before = (counts["transcribe"] + counts["failed"] + counts["polish"]
                  + counts["summarize"] + counts["rewrite"] + counts["images"])
        proc = start_daemon()
        rc: int | None = None
        # 等 daemon 起来并持有端口，之后由它自己干活；它退出（或被看护循环
        # 探测到死亡）后回到循环顶部重新评估。
        while True:
            try:
                rc = proc.wait(timeout=CHECK_INTERVAL)
                log(f"守护进程退出，rc={rc}")
                break
            except subprocess.TimeoutExpired:
                if time.time() >= deadline:
                    log("达到看护时长上限，让守护进程继续自行运行，看护退出")
                    return 0
                # 进程还活着就继续陪跑；若进程死了但端口还没释放，也会在
                # 下一轮 daemon_alive() 检测中纠正。
                if proc.poll() is not None:
                    break

        # 区分四种退出：正常收工 / 有进展 / 风控退 / 真崩溃
        ran_seconds = time.time() - run_started
        after_total = sum(pending_counts().values())

        if rc == 0:
            # 守护只在两种情况下返回 0：① 全部加工完成（退出前已重建卷）；
            # ② 端口锁被别的实例占着，本次让位直接退出。两者都不是崩溃。
            #
            # 2026-12-05 实测教训：这一段原来落到最后的 else 分支，把「完工」
            # 当成「异常退出」。完工退出通常只有 150 秒左右，够不上
            # 「运行 ≥15 分钟算正常」的豁免线，于是每次都记一次崩溃：
            #   · 02:18 完工 → 02:21 完工 → … → 02:37 攒满 10 次
            #   · 看护自己宣布「已崩溃重启 10 次仍异常」并罢工
            # 而日志里每一行都是 rc=0——退出码说没事，判定说有事。
            restarts = 0
            if daemon_port_busy():
                log("守护进程 rc=0 退出但端口 18735 仍被占用——已有实例在跑，让位等待")
                time.sleep(30)
            else:
                idle_zero += 1
                log(f"守护进程正常收工（运行 {ran_seconds:.0f}s，待办 {before}→{after_total}），"
                    f"不计崩溃额度")
                if idle_zero >= 3 and has_work(pending_counts()):
                    # 收工了却又说有活：只可能是两侧口径分叉（本次已把
                    # pending_counts 对齐到守护）。冷却而非空转，避免烧 CPU。
                    log("⚠ 连续 3 次「正常收工」但仍有待办——两侧口径疑似再次分叉，"
                        "冷却 5 分钟重试（现场见 logs/daemon-child.log）")
                    time.sleep(300)
                    idle_zero = 0
                else:
                    time.sleep(5)
        elif ran_seconds >= 900 or after_total < before:
            # 干了 ≥15 分钟活，或待办总量发生了变化（哪怕是把失败条目
            # 从待转录挪进了 failed，也说明流水线在推进状态机），
            # 崩溃计数清零重新计。
            if restarts:
                log(f"守护进程本轮运行 {ran_seconds / 60:.0f} 分钟"
                    f"（待办 {before}→{after_total}），重启计数清零")
            restarts = 0
        elif rc == 1:
            # 无进展 + rc=1 自杀退出 = 抖音风控封禁的典型表现。
            # 长冷却等风控解除，不烧崩溃重启额度（2026-12-04 01:17 教训：
            # 秒拉起 10 次在 20 秒内烧光额度导致看护放弃）。
            #
            # 2026-12-04 23:07 补充：rc=1 现在也可能是「个别条目反复失败
            # 导致某阶段卡住」。守护已改成这种情况不退出，但保留 rc=1
            # 作为硬故障（登录态失效/磁盘红线）的退出码，所以这里仍按
            # 冷却处理——只是把冷却缩短到 30 分钟，因为硬故障已由守护
            # 自己在日志里明确报出。
            cooldown_min = 30
            log(f"守护进程 {ran_seconds:.0f}s 内无进展退出，冷却 {cooldown_min} 分钟后重试")
            log("（若日志显示「未检测到登录态失效/磁盘告警」，则是坏数据卡住"
                "某个阶段，已降频继续跑，无需人工干预）")
            time.sleep(cooldown_min * 60)
        elif rc == 5:
            # 历史分支：早期守护用 5 表示「端口锁被占用」。当前代码那条
            # 路径返回 0，所以 5 只可能来自别处（崩溃/启动器异常）。
            # 因此这里不再当成「正常」放过，改成按端口实况判定：
            #   · 端口真被占 → 确实已有实例，不计崩溃额度；
            #   · 端口空闲   → 是启动失败，必须计入崩溃额度并留现场。
            if daemon_port_busy():
                log("守护进程 rc=5 且端口 18735 被占用——确已有实例在跑，不计崩溃额度")
                time.sleep(30)
            else:
                restarts += 1
                log(f"守护进程 rc=5 但端口 18735 空闲——属启动失败，"
                    f"崩溃计数 {restarts}/{MAX_RESTARTS}（现场见 logs/daemon-child.log）")
                if restarts >= MAX_RESTARTS:
                    log(f"已崩溃重启 {restarts} 次仍异常，停止看护；转入最终报告")
                    subprocess.run([str(PY), str(ROOT / "scripts" / "final_report.py")],
                                   cwd=str(ROOT),
                                   creationflags=proc_flags.HIDDEN)
        else:
            restarts += 1
            log(f"守护进程异常退出（运行 {ran_seconds:.0f}s），"
                f"崩溃计数 {restarts}/{MAX_RESTARTS}")
            if restarts >= MAX_RESTARTS:
                log(f"已崩溃重启 {restarts} 次仍异常，停止看护；转入最终报告")
                subprocess.run([str(PY), str(ROOT / "scripts" / "final_report.py")],
                               cwd=str(ROOT),
                               creationflags=proc_flags.HIDDEN)
                return 1
            time.sleep(30)

    log("达到时长上限，看护进程退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
