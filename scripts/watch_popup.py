#!/usr/bin/env python
"""捕捉桌面上的控制台窗口闪光，记录「是谁弹的」。

为什么需要它（2026-12-12 弹窗审查）
------------------------------------
排查结论是「项目自己的链路不弹窗」：三个计划任务全是 pythonw、
一整轮流水线 + 一整轮看门狗期间 WinEventHook 抓到 0 个窗口事件。
但用户仍能看到黑框一闪而过，而闪光只有几百毫秒，人眼抓不到标题，
事后 tasklist 也查不到（进程已退）。

所以必须有一个常驻的记录者：它挂在 EVENT_OBJECT_SHOW 上，任何一个
控制台类窗口一出现就立刻抓 PID、映像路径、父进程号落盘。
下次再闪，日志里直接写着是谁。

用法：
    python scripts/watch_popup.py            # 常驻
    python scripts/watch_popup.py --minutes 30
    python scripts/watch_popup.py --dump     # 只打印当前可见控制台窗口然后退出

日志：logs/popup-watch.log（超过 1MB 自动轮转一份 .1）
"""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes as w
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "logs" / "popup-watch.log"
MAX_BYTES = 1024 * 1024

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

EVENT_OBJECT_SHOW = 0x8000
WINEVENT_OUTOFCONTEXT = 0x0000
OBJID_WINDOW = 0
CONSOLE_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS",
                   "PseudoConsoleWindow"}
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002

HOOKPROC = ctypes.WINFUNCTYPE(
    None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD)
# EnumWindows 的回调是两个参数，和事件钩子签名不同，不能混用
ENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("cntUsage", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * 260),
    ]


def image_path(pid: int) -> tuple[str, str]:
    """返回 (映像完整路径, 进程名)。拿不到就返回 ('?','?')，绝不抛异常。"""
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return "?", "?"
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = w.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            full = buf.value
            return full, full.rsplit("\\", 1)[-1]
        return "?", "?"
    finally:
        k32.CloseHandle(h)


def parent_pid(pid: int) -> tuple[int, str]:
    """用 Toolhelp 快照拿父进程号与父进程名。"""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == w.HANDLE(-1).value or snap is None:
        return 0, "?"
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        me = None
        pe = None
        if k32.Process32FirstW(snap, ctypes.byref(e)):
            while True:
                if e.th32ProcessID == pid:
                    me = (e.th32ParentProcessID, e.szExeFile)
                if me and e.th32ProcessID == me[0]:
                    pe = (e.th32ProcessID, e.szExeFile)
                if me and pe:
                    break
                if not k32.Process32NextW(snap, ctypes.byref(e)):
                    break
        if me:
            return me[0], (pe[1] if pe else "?")
        return 0, "?"
    finally:
        k32.CloseHandle(snap)


def win_text(hwnd, cls=True) -> str:
    buf = ctypes.create_unicode_buffer(512)
    if cls:
        u32.GetClassNameW(hwnd, buf, 512)
    else:
        u32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def rotate() -> None:
    try:
        if LOG.exists() and LOG.stat().st_size > MAX_BYTES:
            LOG.replace(LOG.with_suffix(".log.1"))
    except OSError:
        pass


def write(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    rotate()
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def dump() -> None:
    """打印当前所有控制台类窗口（含隐藏的），用于当场取证。"""
    rows = []

    def cb(hwnd, _):
        cls = win_text(hwnd)
        if cls in CONSOLE_CLASSES:
            pid = w.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            full, name = image_path(pid.value)
            ppid, pname = parent_pid(pid.value)
            rows.append((pid.value, ppid, pname, name, full,
                         bool(u32.IsWindowVisible(hwnd)), win_text(hwnd, False)))
        return True

    cbk = ENUMPROC(cb)
    u32.EnumWindows(cbk, 0)
    print(f"当前控制台类窗口 {len(rows)} 个：")
    for pid, ppid, pname, name, full, vis, title in rows:
        print(f"  pid={pid:<7} ppid={ppid:<7}({pname}) visible={vis!s:<5} "
              f"exe={name} title={title!r}")


def watch(minutes: float) -> None:
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    write(f"[{started}] 弹窗监视启动 (pid={ctypes.windll.kernel32.GetCurrentProcessId()})")
    hits = []

    def cb(hook, event, hwnd, idobj, idchild, thread, ts):
        if idobj != OBJID_WINDOW or not hwnd:
            return
        cls = win_text(hwnd)
        if cls not in CONSOLE_CLASSES:
            return
        pid = w.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        full, name = image_path(pid.value)
        ppid, pname = parent_pid(pid.value)
        title = win_text(hwnd, False)
        line = (f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 控制台窗口出现 "
                f"pid={pid.value} exe={name} ppid={ppid}({pname}) title={title!r} "
                f"path={full}")
        hits.append(line)
        write(line)
        print(line, flush=True)

    cbk = HOOKPROC(cb)
    hook = u32.SetWinEventHook(EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW,
                               None, cbk, 0, 0, WINEVENT_OUTOFCONTEXT)
    if not hook:
        write(f"[{started}] 钩子注册失败 err={ctypes.get_last_error()}")
        print("钩子注册失败")
        return

    end = time.time() + minutes * 60 if minutes > 0 else float("inf")
    msg = w.MSG()
    last_beat = time.time()
    try:
        while time.time() < end:
            while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.05)
            if time.time() - last_beat > 600:      # 10 分钟一次心跳
                last_beat = time.time()
                write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 心跳，累计命中 {len(hits)}")
    except KeyboardInterrupt:
        pass
    finally:
        u32.UnhookWinEvent(hook)
        write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 监视结束，共命中 {len(hits)}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--dump" in args:
        dump()
    else:
        mins = 0.0
        if "--minutes" in args:
            mins = float(args[args.index("--minutes") + 1])
        watch(mins)
