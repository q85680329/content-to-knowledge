#!/usr/bin/env python
"""等关键帧消化完、守护空闲后，重建导出卷与向量索引（不上传 ima）。

为什么需要它
------------
导出卷生成于上午，向量索引也落后；但关键帧还在跑，此时重建会拿到半截数据，
还会和 OCR 抢 GPU。这个脚本只做守候 + 触发，不做任何状态修改或上传。

触发条件（两条同时满足）：
1. 关键帧待办数 = 0（口径与 pipeline_daemon.count_pending_keyframes 一致）；
2. 所有 child-*.log 超过 N 分钟没有更新（说明守护本轮已收尾）。

执行顺序：build_kb.py --export → build_vector_index.py --refresh。
向量脚本需要 numpy，自动选用 anaconda 的 Python。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
LOG_DIR = ROOT / "logs"
LOG = LOG_DIR / "rebuild_when_idle.log"
REPORT = ROOT / "output" / "rebuild-when-idle-report.md"
VEC_SCRIPT = ROOT / "scripts" / "build_vector_index.py"


def _vector_python() -> Path:
    """向量索引需要 numpy，本机默认 Python 未必有。

    优先级：环境变量 VECTOR_INDEX_PYTHON > 用户目录下的 conda > 当前解释器。
    不写死路径，换机器后能自动适配（旧版硬编码了 C:\\Users\\<name>\\anaconda3）。
    """
    override = os.environ.get("VECTOR_INDEX_PYTHON")
    if override:
        return Path(override)
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    for name in ("anaconda3", "miniconda3", "miniforge3"):
        cand = home / name / ("python.exe" if os.name == "nt" else "bin/python")
        if cand.exists():
            return cand
    return Path(sys.executable)


ANACONDA = _vector_python()


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG_DIR.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def pending_keyframes() -> int:
    if not DB.exists():
        return -1
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return int(conn.execute("""
            select count(*) from items i
            where i.media_kind = 'video'
              and i.transcript_status = 'ok'
              and coalesce(i.keep_status, '') != 'drop'
              and (i.keyframe_status = '' or i.keyframe_status is null)
        """).fetchone()[0])
    finally:
        conn.close()


def last_child_age_min() -> float:
    logs = list(LOG_DIR.glob("child-*.log"))
    if not logs:
        return 0.0
    newest = max(p.stat().st_mtime for p in logs)
    return (time.time() - newest) / 60


def run_cmd(cmd: list[str], timeout: int = 7200) -> tuple[int, str]:
    log("执行：" + " ".join(cmd))
    try:
        res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"超时 {timeout}s"
    out = (res.stdout or b"").decode("utf-8", errors="ignore")
    err = (res.stderr or b"").decode("utf-8", errors="ignore")
    text = (out + err).strip()
    for line in text.splitlines()[-12:]:
        log("  | " + line[:220])
    log(f"完成 rc={res.returncode}")
    return res.returncode, text[-4000:]


def vector_python() -> str:
    try:
        import numpy  # noqa: F401
        return sys.executable
    except ImportError:
        return str(ANACONDA) if ANACONDA.exists() else sys.executable


def write_report(steps: list[tuple[str, int, str]]) -> None:
    kf = pending_keyframes()
    vec = ROOT / "config" / "state" / "vector_index.sqlite3"
    n = 0
    if vec.exists():
        c = sqlite3.connect(f"file:{vec.as_posix()}?mode=ro", uri=True)
        try:
            n = c.execute("select count(*) from vector_index").fetchone()[0]
        finally:
            c.close()
    lines = [
        "# 重建结果（导出 + 向量）",
        "",
        f"- 完成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 关键帧待办：{kf}",
        f"- 向量索引条数：{n}",
        "",
        "| 步骤 | 返回码 | 输出摘要 |",
        "|---|---:|---|",
    ]
    for name, rc, text in steps:
        lines.append(f"| {name} | {rc} | {text[:180].replace(chr(10), ' ')} |")
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"报告：{REPORT}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--poll", type=int, default=60, help="轮询间隔秒，默认 60")
    ap.add_argument("--idle-minutes", type=float, default=3.0, help="守护空闲判定分钟数")
    ap.add_argument("--max-hours", type=float, default=12.0, help="最长等待小时数")
    ap.add_argument("--dry-run", action="store_true", help="只检查一次是否就绪")
    args = ap.parse_args()

    deadline = time.time() + args.max_hours * 3600
    log(f"守候启动：关键帧待办=0 且 child 日志静默 ≥{args.idle_minutes} 分钟后重建")
    while True:
        kf = pending_keyframes()
        age = last_child_age_min()
        log(f"关键帧待办 {kf}，child 日志静默 {age:.1f} 分钟")
        if kf == 0 and age >= args.idle_minutes:
            break
        if args.dry_run:
            log("dry-run：未执行重建")
            return 0
        if time.time() > deadline:
            log(f"等待超过 {args.max_hours} 小时，放弃；可手动重跑本脚本")
            return 2
        time.sleep(args.poll)

    steps: list[tuple[str, int, str]] = []
    rc, text = run_cmd([sys.executable, "scripts/build_kb.py", "--export"])
    steps.append(("导出卷 build_kb --export", rc, text))
    if rc != 0:
        log("导出失败，跳过向量重建")
        write_report(steps)
        return rc

    rc2, text2 = run_cmd([vector_python(), str(VEC_SCRIPT), "--refresh"])
    steps.append(("向量重建 build_vector_index --refresh", rc2, text2))
    write_report(steps)
    return 0 if rc2 == 0 else rc2


if __name__ == "__main__":
    raise SystemExit(main())
