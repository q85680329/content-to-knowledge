"""流水线看门狗：定时检测守护卡死/掉线并自动干预。

信号（不依赖 psutil / PowerShell，纯标准库）：
  1. 端口 18735 **能否 bind**（绑不上 = 被占 = 守护持锁 = 存活）
     【R264 修正】原文写的是「能否连上」，与实际用的 bind 判据相反，
     也会误导人用 connect 去实现（Windows 残留监听会让 connect 假成功）。
  2. output/流水线进度报告.md 的 mtime = 守护心跳（每轮覆盖写）
  3. logs/child-*.log 的最新 mtime = 子进程活动

判定：
  - 有待办但端口可绑（= 没人占 = 守护不在） → 掉线，拉起看护
  - 端口被占但心跳 > STALE_MIN 分钟           → 卡死：级联终止守护进程树 → 拉起看护
  - 待办清零                                  → 不干预（正常收尾）

干预前后都写 watchdog.log + 告警（微信/面板），失败只记日志不影响主流程。
用法：python scripts/pipeline_watchdog.py [--once] [--dry-run]
常驻：python scripts/pipeline_watchdog.py（每 CHECK_MIN 分钟检查一次）
"""

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.daemon_ports import (  # noqa: E402  端口与存活判定单一来源（R264）
    DAEMON_LOCK_PORT as LOCK_PORT,
    WATCHDOG_LOCK_PORT,
)
from core.daemon_ports import daemon_alive as _daemon_alive  # noqa: E402
import socket  # noqa: E402  看门狗单实例锁（R279，2026-12-20）

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc_flags  # noqa: E402  统一的无窗口启动方式，见 proc_flags.py
LOG = ROOT / "logs" / "watchdog.log"
HEARTBEAT = ROOT / "output" / "流水线进度报告.md"
# LOCK_PORT 已从 core.daemon_ports 导入（见文件头），不再本地硬编码（R264）。
CHECK_MIN = 5
STALE_MIN = 25          # 心跳超过 25 分钟 = 卡死（转录单轮上限 55 分钟，故取子进程日志兜底）
CHILD_STALE_MIN = 20    # 所有子进程日志都超过 20 分钟没动 = 子进程也死了
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
SUPERVISOR = ROOT / "scripts" / "pipeline_supervisor.py"


def log(msg: str, level: str = "info", **fields) -> None:
    # Q85（2026-12-05）：走 core/logio 双写轮转；logio 不可用退回裸追加
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        sys.path.insert(0, str(ROOT))
        from core.logio import DualLogger
        DualLogger(LOG, step="watchdog").write(msg, level=level, **fields)
    except Exception:
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with LOG.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def alert(msg: str) -> None:
    """复用同步脚本的告警链路：本地日志 + 微信 + 云端面板。失败不影响看门狗。"""
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from refresh_new_favorites import alert as _alert
        _alert(msg)
    except Exception as exc:
        log(f"告警发送失败（不影响巡检）: {type(exc).__name__}")


def daemon_alive() -> bool:
    """守护存活 = 18735 端口已被占用（bind 失败）。

    【R264 2026-12-19】本地实现已删除，改用 core.daemon_ports.daemon_alive
    —— 与 pipeline_supervisor.daemon_alive 共用同一实现（此前两个同名函数
    判据相反：一个 bind、一个 connect）。

    用 bind 而非 netstat/connect：守护本身也是 bind 这个端口做单实例锁，
    口径完全一致；netstat 在受限会话里可能看不到监听，connect 在 Windows
    上残留监听也会假成功，只有 bind 的结果与守护自己的判断等价。
    """
    return _daemon_alive()


def daemon_pid() -> int | None:
    """仅在需要干预时从 netstat 拿 18735 监听者 PID。"""
    try:
        # creationflags 必须给：看门狗自身的控制台是「隐藏」的，
        # 裸起 netstat 会让系统给它新建一个**可见**控制台，每 5 分钟闪一次。
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             timeout=15,
                             creationflags=proc_flags.HIDDEN).stdout.decode("utf-8", errors="ignore")
        for line in out.splitlines():
            if f":{LOCK_PORT}" in line and "LISTENING" in line.upper():
                return int(line.split()[-1])
    except Exception:
        pass
    return None


def pending_counts() -> dict:
    """待办统计。口径唯一来源 = `pipeline_supervisor.pending_counts()`。

    R21（2026-12-06）之前这里是**第四份口径**，而且「summarize」取的是
    「status='ok' 但 faith_status 为空」的条数 —— 那是**忠实度还没判**的存量，
    不是待摘要；又漏了 keep_status 过滤，drop 条目也被算进去。实测恒为 420，
    于是看门狗永远认为「还有活」：每 5 分钟判一次「守护掉线」→ 拉起看护 →
    看护按正确口径判 0 就退出，循环往复（日志刷屏，真掉线也被掩盖）。

    现在直接复用看护的计数（它已与守护对齐），只额外补 keyframes ——
    关键帧由守护自己循环处理，看护口径里没有这一项。
    """
    try:
        import pipeline_supervisor as sup   # 同目录脚本，sys.path 已在文件头加好
        counts = dict(sup.pending_counts())
    except Exception as exc:  # noqa: BLE001
        log(f"待办统计失败: {type(exc).__name__}")
        return {}

    # 2026-12-08：原来这里硬编码了「transcript_status='ok' + keep_status!='drop'」，
    # 与守护/脚本口径分叉（A17 后恒为 0，看门狗以为「关键帧无活」）。
    # 直接复用守护的计数函数——单源，改口径只改一处。
    try:
        import pipeline_daemon as dm
        counts["keyframes"] = int(dm.count_pending_keyframes())
    except Exception as exc:  # noqa: BLE001
        log(f"关键帧待办统计失败: {type(exc).__name__}")
        counts["keyframes"] = 0
    return counts


def age_minutes(path: Path) -> float | None:
    if not path.exists():
        return None
    return (time.time() - path.stat().st_mtime) / 60


def newest_child_log_age() -> float | None:
    logs = sorted((ROOT / "logs").glob("child-*.log"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return age_minutes(logs[0]) if logs else None


def kill_daemon_tree(pid: int) -> bool:
    """级联终止守护及其子进程（/T 杀进程树）。孤儿 whisper 会占显存，必须一次清干净。"""
    try:
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=30,
                           creationflags=proc_flags.HIDDEN)
        ok = r.returncode == 0
        err = r.stderr.decode("gbk", errors="ignore") or r.stderr.decode("utf-8", errors="ignore")
        log(f"终止守护进程树 pid={pid}: {'成功' if ok else '失败 ' + err.strip()[:100]}")
        return ok
    except Exception as exc:
        log(f"终止守护失败: {type(exc).__name__}")
        return False


def start_supervisor() -> None:
    try:
        proc_flags.popen(
            [str(PY), str(SUPERVISOR)], cwd=str(ROOT),
            stdout=(ROOT / "logs" / "watchdog_autostart.log").open("a", encoding="utf-8"),
            stderr=subprocess.STDOUT,
        )
        log("已拉起看护进程（会自动接管守护）")
    except Exception as exc:
        log(f"拉起看护失败: {type(exc).__name__}")


def check_once(dry_run: bool = False) -> None:
    # 复核闭环：**先**把手机/控制台的决定落库，再统计待办。
    # R25：此前顺序反了 —— 决定是在 counts 之后才执行的，它置位的
    # needs_rebuild 这一轮根本看不到；而「待办清零」又会直接 return，
    # 于是「流水线已收工 + 用户点了 keep/drop」时，卷永远不会重建，
    # 要等第二天手工跑。顺序换过来，重建标记才会进 backlog。
    try:
        subprocess.run(
            [str(PY), str(ROOT / "scripts" / "apply_review_decisions.py")],
            cwd=str(ROOT), capture_output=True, timeout=120,
            # 本条是「每 5 分钟一次」的闪窗主源：PY 是 venv 的 python.exe 转发器，
            # 不给 CREATE_NO_WINDOW 时转发器会让基础解释器新建一个可见控制台。
            # 见 proc_flags.py 顶部注释（2026-12-05 已记录该机制，此处漏配）。
            creationflags=proc_flags.HIDDEN,
        )
    except Exception:
        pass  # 复核执行失败只写自己的日志，下次巡检再试

    counts = pending_counts()
    backlog = sum(counts.values()) if counts else 0
    alive = daemon_alive()
    child = newest_child_log_age()
    hb = age_minutes(HEARTBEAT)
    log(f"巡检：守护存活={'是' if alive else '否'} "
        f"子进程日志={f'{child:.1f}min前' if child is not None else '无'} "
        f"进度报告={f'{hb:.1f}min前' if hb is not None else '无'}")
    log(f"待办={counts} 合计={backlog}")

    if backlog == 0:
        log("待办清零，不干预（正常收尾）")
        return

    if not alive:
        if dry_run:
            log("[DRY-RUN] 守护掉线，本应拉起看护")
            return
        log("守护掉线，拉起看护")
        alert("后台整理停了一下，我已经检测到并自动重启了，不用管～")
        start_supervisor()
        return

    # 守护活着时，唯一可靠的卡死信号是「所有子进程日志都长时间没动」。
    # 转录一轮 55 分钟内进度报告本来就不更新，绝不能拿它当卡死依据。
    if child is not None and child > CHILD_STALE_MIN:
        pid = daemon_pid()
        if pid is None:
            log("卡死但拿不到守护 PID，跳过本轮（下轮重试）")
            return
        if dry_run:
            log(f"[DRY-RUN] 卡死：子进程日志 {child:.0f}min 无更新，本应终止 PID={pid} 并拉起看护")
            return
        log(f"守护卡死（子进程日志 {child:.0f}min 无更新），执行干预")
        alert("后台整理好像卡住了，我已经自动重启它，正在接着处理，不用管～")
        if kill_daemon_tree(pid):
            time.sleep(3)
        else:
            alert("自动重启没成功，我这边会继续盯着，实在不行你回来说一声「重启后台」")
        start_supervisor()


def acquire_watchdog_lock() -> "socket.socket | None":
    """看门狗单实例锁（R279，2026-12-20）。

    start_daemon.py 用端口 18800 判「看门狗已在运行」，但此前 watchdog 从不
    bind 它 → 判断永远 False → 每次 start_daemon 都重复拉一个看门狗（实测
    同时有 4 个进程 = 2 组）。这里补上真正的持锁，与守护/看护同一思路：
    socket 由系统释放，进程崩溃不留死锁文件；不设 SO_REUSEADDR（Windows 上
    它允许抢占已监听地址，互斥会失效）。
    """
    guard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        guard.bind(("127.0.0.1", WATCHDOG_LOCK_PORT))
        guard.listen(1)
        return guard
    except OSError:
        guard.close()
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="只检查一次（供外部调度）")
    parser.add_argument("--dry-run", action="store_true", help="只报告不干预")
    args = parser.parse_args()
    if args.once:
        check_once(args.dry_run)
        return 0
    # 常驻模式才抢锁：单次检查（--once）供外部调度，不应被锁挡住。
    wd_lock = acquire_watchdog_lock()
    if wd_lock is None:
        log("已有看门狗在运行（端口 18800 被占用），本次退出")
        return 0
    log(f"看门狗启动（每 {CHECK_MIN} 分钟巡检一次，冷却阈值 {STALE_MIN} 分钟）")
    while True:
        try:
            check_once(args.dry_run)
        except Exception as exc:
            log(f"巡检异常（下轮继续）: {type(exc).__name__}")
        time.sleep(CHECK_MIN * 60)


if __name__ == "__main__":
    sys.exit(main())
