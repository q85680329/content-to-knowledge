#!/usr/bin/env python
"""全量重跑编排器的自动巡检 + 可逆自愈（2026-12-07）。

用户拍板：「边跑边找问题进行修复，长时间不动自动排查、进行修复优化调整」。

边界（铁律）
------------
1. **只修可逆问题**：卡死/进程掉线/ollama 掉线/HTTP 500 批量失败 → 自动处理。
2. **绝不碰生产数据**：不改 items/summaries/transcripts 一个字段，不删文件，
   不投 ima。数据层的问题只诊断 + 记录，等用户拍板。
3. **自愈手段有限且可审计**：重启编排器（断点续跑，已完成的 SKIP）、
   提示用户改参数。每次动作都写 output/full-refresh-watchdog.jsonl。

检测项
------
- 编排器进程存活（PID 文件 + 命令行匹配，防 venv 转发器双 PID 误判）
- 当前步骤日志是否增长（卡死判定：连续 N 分钟 size 不变）
- ollama 是否在推理（/api/ps）；掉了但环境还在 → 记录，不自动起
  （ollama 必须在用户交互会话，Agent 会话 spawn 必败 exit 5，铁律）
- 日志里的错误模式（HTTP 500 / database is locked / Traceback / OOM）
- 进度文件步骤是否推进

用法
----
    python scripts/full_refresh_watch.py --once     # 巡检一次并退出（前台）
    python scripts/full_refresh_watch.py            # 常驻巡检，每 60s 一次
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "logs"
OUT = ROOT / "output"
PROGRESS = OUT / "full-refresh-progress.json"
PIDFILE = OUT / "full-refresh-pid.txt"
EVENTS = OUT / "full-refresh-watchdog.jsonl"
STALL_MIN = 12          # 日志连续 12 分钟不增长 = 卡死
ERR_WINDOW = 40         # 只扫日志最后 40 行找错误
sys.stdout.reconfigure(encoding="utf-8")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def event(kind: str, detail: str, action: str = "") -> None:
    rec = {"at": now(), "kind": kind, "detail": detail, "action": action}
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    with EVENTS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{rec['at']}] {kind}: {detail}" + (f" → {action}" if action else ""), flush=True)


def progress() -> dict:
    try:
        return json.loads(PROGRESS.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"steps": [], "status": "unknown"}


def process_alive() -> bool:
    """编排器是否还活着。PID 文件存的是 venv 转发器 PID；转发器 + 基础解释器
    是同一对，任一存活都算编排器在跑。用命令行匹配双保险。"""
    try:
        pid = int(PIDFILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return False
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | "
             "Where-Object { $_.CommandLine -like '*full_refresh_force*' } | "
             "Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, timeout=20,
        )
        alive = {int(x) for x in out.stdout.split() if x.strip().isdigit()}
        return pid in alive or bool(alive)
    except (subprocess.TimeoutExpired, ValueError):
        return False


def current_log() -> tuple[Path | None, int, float]:
    """当前活跃步骤的日志 = 最近修改的 full-refresh-*.log（排除 orchestrator）。"""
    cands = [p for p in LOG_DIR.glob("full-refresh-*.log")
             if p.name not in ("full-refresh-orchestrator.log",
                               "full-refresh-watchdog.log")]
    if not cands:
        return None, 0, 0
    p = max(cands, key=lambda x: x.stat().st_mtime)
    st = p.stat()
    return p, st.st_size, st.st_mtime


def ollama_busy() -> tuple[bool, str]:
    try:
        out = subprocess.run(
            ["curl", "-s", "--max-time", "4", "http://127.0.0.1:11434/api/ps"],
            capture_output=True, text=True, timeout=8,
        )
        d = json.loads(out.stdout)
        models = d.get("models") or []
        return bool(models), ", ".join(
            f"{m.get('name', '?')}({round(m.get('size_vram', 0) / 1e9, 1)}GB)" for m in models)
    except Exception as e:
        return False, f"ollama 不可达: {type(e).__name__}"


def scan_errors(log: Path | None) -> list[str]:
    if log is None or not log.exists():
        return []
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-ERR_WINDOW:]
    except OSError:
        return []
    pats = [
        (r"HTTP Error 500|HTTPError", "HTTP 500"),
        (r"database is locked", "写锁冲突"),
        (r"Traceback|Error:|Exception", "异常堆栈"),
        (r"out of memory|CUDA out of memory|OOM", "显存不足"),
        (r"connection refused|ConnectionError", "连接拒绝"),
    ]
    return sorted({label for line in lines for pat, label in pats if re.search(pat, line)})


def inspect_once(state: dict) -> None:
    p = progress()
    done = len(p.get("steps", []))
    alive = process_alive()
    log, size, mtime = current_log()
    busy, ollama_desc = ollama_busy()
    errs = scan_errors(log)

    # 1) 完成
    if p.get("status") in ("done", "done_with_errors"):
        if not state.get("finished_reported"):
            event("编排完成", f"status={p['status']} 完成 {done}/10 步｜{p.get('summary', '')}")
            state["finished_reported"] = True
        return

    # 2) 进程掉线 → 重启（断点续跑，已完成的 SKIP）
    if not alive:
        if state.get("restarts", 0) >= 3:
            event("编排器掉线", "已重启 3 次仍掉线，停止自动重启，等人工介入", "不动作")
            return
        event("编排器掉线", f"已完成 {done}/10 步，检测到进程不在", "重启编排器（断点续跑）")
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import proc_flags
            PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
            lf = (LOG_DIR / "full-refresh-orchestrator.log").open("a", encoding="utf-8")
            pr = proc_flags.popen(
                [str(PY), str(ROOT / "scripts" / "full_refresh_force.py")],
                cwd=str(ROOT), stdout=lf, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, close_fds=True)
            lf.close()
            PIDFILE.write_text(str(pr.pid), encoding="utf-8")
            state["restarts"] = state.get("restarts", 0) + 1
            event("自愈", f"编排器已重启 PID={pr.pid}", "完成")
        except Exception as e:
            event("自愈失败", f"{type(e).__name__}: {e}", "等人工介入")
        return

    # 3) 卡死判定：日志 N 分钟不增长 且 ollama 空闲
    stalled_min = (time.time() - mtime) / 60 if mtime else 999
    if stalled_min >= STALL_MIN and not busy:
        key = f"{log.name if log else 'none'}:{size}"
        if state.get("stall_key") != key:
            state["stall_key"] = key
            event("疑似卡死", f"{log.name if log else '无日志'} {stalled_min:.0f} 分钟未增长，"
                             f"ollama 空闲（{ollama_desc}）", "首报，下一轮复查")
        else:
            event("确认卡死", f"{log.name} {stalled_min:.0f} 分钟无进展且 ollama 空闲",
                  "等人工介入（不自动杀进程：可能正在长事务/写卷）")
        return

    # 4) 日志有错误模式 → 记录（数据层不自动改）
    if errs:
        key = f"{log.name if log else 'none'}:{','.join(errs)}"
        if state.get("err_key") != key:
            state["err_key"] = key
            event("日志错误模式", f"{log.name if log else '无日志'}: {', '.join(errs)}",
                  "已记录，观察是否自愈")

    # 5) 正常心跳（每 10 分钟记一次，证明巡检活着）
    last = state.get("last_beat", 0)
    if time.time() - last >= 600:
        state["last_beat"] = time.time()
        event("心跳", f"编排器存活｜步骤 {done}/10｜当前日志 {log.name if log else '无'} "
                      f"{size}B｜ollama {ollama_desc}｜错误模式 {errs or '无'}")


def main() -> int:
    ap = argparse.ArgumentParser(description="全量重跑自动巡检 + 可逆自愈")
    ap.add_argument("--once", action="store_true", help="只巡检一次")
    ap.add_argument("--interval", type=int, default=60, help="常驻巡检间隔秒（默认 60）")
    args = ap.parse_args()
    state: dict = {"restarts": 0, "last_beat": 0}
    if args.once:
        inspect_once(state)
        return 0
    event("巡检启动", f"间隔 {args.interval}s，卡死阈值 {STALL_MIN} 分钟", "常驻")
    while True:
        try:
            inspect_once(state)
        except Exception as e:
            event("巡检自身异常", f"{type(e).__name__}: {e}")
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
