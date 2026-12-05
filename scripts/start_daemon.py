#!/usr/bin/env python
"""拉起整条常驻链路：看护 → 守护（以及可选的看门狗、进度上报）。

为什么用这个脚本而不是命令行直接跑
----------------------------------
1. 会话回收：直接 `python xxx.py &` 起的进程在会话结束/任务取消后会被杀，
   表现是「跑着跑着就没了」。必须用 DETACHED_PROCESS 让它脱离会话。
2. 端口互斥：看护/守护各有单实例锁，重复拉起会互相顶掉。
   本脚本先查端口，已有实例在跑就不重复拉。
3. 中文输出乱码：子进程 stdout 重定向到文件时若用管道模式，
   Windows 下会按 GBK 编码，中文可能变成乱码。统一用
   CREATE_NEW_PROCESS_GROUP + 单独的 stdout/stderr 文件句柄。

用法：python scripts/start_daemon.py [--with-watchdog] [--with-progress]
"""
from __future__ import annotations

import argparse
import io
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
LOG_DIR = ROOT / "logs"


# pythonw 下 sys.stdout/stderr 是 None，reconfigure 直接抛 AttributeError，
# 进程会在第一行就退出（表现为「点了启动没反应」）。用带 reconfigure 的哑流兜住。
class _NullStream(io.StringIO):
    def reconfigure(self, *args, **kwargs):
        return None


if sys.stdout is None:
    sys.stdout = _NullStream()
if sys.stderr is None:
    sys.stderr = _NullStream()
sys.stdout.reconfigure(encoding="utf-8")

DAEMON_PORT = 18735
SUP_PORT = 18736


def port_in_use(port: int) -> bool:
    """用 bind 判端口占用（不用 connect：Windows 残留监听会让 connect 假成功）。

    不能设 SO_REUSEADDR——Windows 上它允许抢占已被监听的地址，
    实测设了它，bind 在端口被占时依然成功，判定会永远是「未占用」。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def spawn(script: str, log_name: str) -> int:
    """以脱离会话的方式起一个后台进程。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / log_name
    flags = 0
    if os.name == "nt":
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.DETACHED_PROCESS
                 | subprocess.CREATE_NO_WINDOW)
    out = open(log_path, "a", encoding="utf-8")
    err = open(log_path, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [str(PY), str(ROOT / "scripts" / script)],
        cwd=str(ROOT),
        stdout=out,
        stderr=err,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    out.close()
    err.close()
    return proc.pid


def main() -> int:
    ap = argparse.ArgumentParser(description="拉起常驻链路")
    ap.add_argument("--with-watchdog", action="store_true", help="同时拉起看门狗")
    ap.add_argument("--with-progress", action="store_true", help="同时拉起进度上报")
    ap.add_argument("--force", action="store_true", help="忽略端口检查，强制再拉一个")
    args = ap.parse_args()

    started: list[str] = []

    # 看护优先：它会自己拉守护
    if port_in_use(SUP_PORT) and not args.force:
        print("看护已在运行（端口 18736 占用），跳过")
    else:
        pid = spawn("pipeline_supervisor.py", "supervisor_console.log")
        started.append(f"看护 supervisor pid={pid}")
        print(f"已拉起看护 supervisor（pid={pid}）")

    if args.with_watchdog and not port_in_use(18800):
        pid = spawn("pipeline_watchdog.py", "watchdog_console.log")
        started.append(f"看门狗 watchdog pid={pid}")
        print(f"已拉起看门狗 watchdog（pid={pid}）")

    if args.with_progress:
        pid = spawn("publish_progress.py", "progress_console.log")
        started.append(f"进度上报 pid={pid}")
        print(f"已拉起进度上报（pid={pid}）")

    if not started:
        print("全部已在运行，未重复拉起")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
