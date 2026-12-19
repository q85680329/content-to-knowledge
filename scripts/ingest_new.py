#!/usr/bin/env python
"""增量采集一键闭环：新收藏 → 播放地址 → 交给守护消化。

此前增量要手动跑三步（refresh → sweep → 等守护），容易漏步骤导致新条目
没有播放地址、转录被迫走已被风控封锁的详情接口兜底。本脚本把前两步打包：

1. refresh_new_favorites.py —— 增量同步（自带"转录忙则等待"逻辑）
2. sweep_play_urls.py        —— 扫列表接口，给待转录条目回填播放地址
3. 检查守护进程是否在跑（端口 18735），在跑就自动接手后续转录/纠错/摘要

用法：
    python scripts/ingest_new.py                 # 完整闭环一次
    python scripts/ingest_new.py --skip-refresh  # 只补地址（同步刚跑过时）
    python scripts/ingest_new.py --max-items 100 # 限制本次同步条数
"""
from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
SCRIPTS = ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT))
from core.daemon_ports import DAEMON_LOCK_PORT as LOCK_PORT  # noqa: E402  端口单一来源（R264）
from core.daemon_ports import daemon_alive  # noqa: E402  存活判定单一来源（R264）
from refresh_new_favorites import transcriber_busy, wait_for_idle  # noqa: E402

LOG = ROOT / "logs" / "ingest.log"


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def daemon_running() -> bool:
    """守护是否在跑。

    【R264 2026-12-19】改用 core.daemon_ports.daemon_alive（bind 口径）。
    旧实现用 connect —— 那是 watchdog 注释里点名不可靠的口径（Windows
    残留监听会假成功）。
    """
    return daemon_alive()


def pending_counts() -> dict[str, int]:
    import sqlite3

    conn = sqlite3.connect(ROOT / "config" / "state" / "catalog.sqlite3", timeout=30)
    try:
        cur = conn.cursor()
        cur.execute(
            "select count(*) from items where transcript_status in "
            "('not_requested','failed') and media_kind != 'image'"
        )
        to_transcribe = cur.fetchone()[0]
        cur.execute(
            "select count(*) from items i where i.transcript_status in ('not_requested','failed') "
            "and (i.play_urls is null or i.play_urls = '')"
        )
        no_urls = cur.fetchone()[0]
    finally:
        conn.close()
    return {"to_transcribe": to_transcribe, "no_play_urls": no_urls}


def run_step(script: str, *args: str) -> int:
    cmd = [str(PY), str(SCRIPTS / script), *args]
    log(f"执行 {script} {' '.join(args)}".rstrip())
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    tail = (result.stdout or result.stderr or "")[-400:].strip()
    if tail:
        for line in tail.splitlines()[-6:]:
            log(f"  | {line}")
    log(f"{script} 完成 rc={result.returncode}")
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="增量采集一键闭环")
    parser.add_argument("--max-items", type=int, default=200)
    parser.add_argument("--skip-refresh", action="store_true", help="跳过同步，只回填地址")
    args = parser.parse_args()

    log("增量采集闭环开始")

    if not args.skip_refresh:
        if not wait_for_idle():
            log("转录忙，等待超时，本轮放弃（稍后再跑）")
            return 1
        rc = run_step("refresh_new_favorites.py", "--max-items", str(args.max_items))
        if rc != 0:
            log("同步失败，中止（地址回填仍可对已有条目进行）")
            # 不直接 return：同步失败可能是无新条目，回填照跑
    else:
        log("按要求跳过同步")

    # sweep 要开浏览器，转录在跑就等
    if not wait_for_idle():
        log("转录忙，等待超时，地址回填放弃（本轮）")
        return 1
    sweep_rc = run_step("sweep_play_urls.py")
    if sweep_rc != 0:
        log("⚠ 地址回填失败：新条目将走详情接口兜底（已被风控，大概率失败）")
        return 1

    counts = pending_counts()
    log(f"回填完成：待转录 {counts['to_transcribe']} 条，"
        f"其中缺地址 {counts['no_play_urls']} 条")

    if daemon_running():
        log("守护进程在跑，后续转录/纠错/摘要自动消化，闭环结束")
    else:
        log("⚠ 守护进程未运行（端口 18735 无监听），请启动 pipeline_supervisor.py 消化积压")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
