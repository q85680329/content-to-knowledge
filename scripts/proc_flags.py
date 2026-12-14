#!/usr/bin/env python
"""后台进程统一的启动方式 —— 只为了一件事：**不弹控制台窗口**。

为什么单独抽一个模块（2026-12-05 桌面弹窗排查）
----------------------------------------------
venv 里的 Scripts\\python.exe 是个「转发器」（274KB，真正的解释器在
Python311 下）。它把参数转给基础解释器时**会把 CreateProcess 标志全部丢掉**，
于是：

  - 给 DETACHED_PROCESS（本意：不要控制台）
      → 转发器自己确实没有控制台，但基础解释器被转发时拿不到该标志，
        作为 console 程序它需要一个控制台，系统就**新建一个可见的**：
        桌面上凭空多出一个 Windows Terminal，标题是 python.exe 的完整路径，
        内容全黑（输出都重定向进日志了），关掉它还会把整条链路带走。
  - 给 CREATE_NO_WINDOW
      → 转发器拿到的是「隐藏控制台」，基础解释器**继承**这个隐藏控制台，
        于是整棵树都没有可见窗口（实测：只多一个不可见的 conhost）。

所以这里只给 CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP，**绝不给
DETACHED_PROCESS** —— 它和 CREATE_NO_WINDOW 互斥，一旦同时给，
CREATE_NO_WINDOW 被忽略，正好落回上面那条弹窗路径。

脱离会话/作业对象改用 CREATE_BREAKAWAY_FROM_JOB（包在 popen() 里）：
它不会清掉控制台标志，只是让子进程不被父进程的 job 一起回收。
个别环境不允许 breakaway（ERROR_ACCESS_DENIED）时自动退回不带它的版本。
"""
from __future__ import annotations

import os
import subprocess

HIDDEN = 0
BREAKAWAY = 0
if os.name == "nt":
    HIDDEN = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    BREAKAWAY = subprocess.CREATE_BREAKAWAY_FROM_JOB


def popen(args, **kwargs) -> subprocess.Popen:
    """以「无可见窗口 + 尽量脱离父 job」的方式起进程。

    所有拉起常驻进程（看护、守护、看门狗、进度上报、同步）的地方都必须走
    这里，别再各脚本自己拼 creationflags —— 漏一处，重启链路时就多一个窗口。
    """
    if os.name != "nt":
        return subprocess.Popen(args, **kwargs)
    try:
        return subprocess.Popen(args, creationflags=HIDDEN | BREAKAWAY, **kwargs)
    except OSError:
        # 父 job 不允许 breakaway 时会 ERROR_ACCESS_DENIED(5)，退回普通隐藏启动。
        return subprocess.Popen(args, creationflags=HIDDEN, **kwargs)


def startupinfo() -> "subprocess.STARTUPINFO | None":
    """SW_HIDE 兜底。CREATE_NO_WINDOW 只管 conhost；当系统把 Windows Terminal
    设成「默认终端」时，Terminal 会先给控制台程序开一个自己的窗口，这个标志
    对它无效，于是桌面仍会闪一下（2026-12-12 实测：powershell 每次探测闪一次）。
    再叠 STARTF_USESHOWWINDOW + SW_HIDE，窗口从创建时就是隐藏的。"""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return si


def run(args, **kwargs):
    """一次性命令的统一入口（与 popen 同源）。返回值同 subprocess.run。

    无人值守路径不要再裸调 subprocess.run：venv 的 python.exe 是转发器、
    Windows Terminal 又可能接管控制台，两层叠加就会在桌面上闪黑框。
    """
    if os.name != "nt":
        return subprocess.run(args, **kwargs)
    kwargs.setdefault("creationflags", HIDDEN)
    kwargs.setdefault("startupinfo", startupinfo())
    return subprocess.run(args, **kwargs)
