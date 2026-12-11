#!/usr/bin/env python
"""把本地流水线进度快照上报到云端，供手机/网页面板实时查看。

为什么需要
----------
管道跑在你自己电脑上（笔记本关机就停），管理面板却托管在云端
（douyin-kb-admin.app.workbuddy.host）。云端网页读不到你本机的 localhost，
所以「网页看实时进度」唯一的路是：本机主动把快照推到云端，面板轮询拉取。

推什么
------
每次调用把下面这些读成一个 JSON 快照 POST 到云端 events 表，
kind='progress'（与既有的 kind='sync'/'alert' 并列，互不干扰）：

  counts   各环节待办数（转录/纠错/摘要/抽检/关键帧/价值审查）
  rates    最近 1 小时的推进速率（条/小时），用来判断「还在动还是卡住了」
  latest   当前正在跑的子脚本 + 最近几行日志尾部
  health   磁盘剩余、ollama 可达性、守护是否存活

幂等：只追加新快照，不覆盖历史。面板取最新一条。
失败只记本地日志，绝不影响流水线主流程。

用法：
  python scripts/publish_progress.py            # 上报一次
  python scripts/publish_progress.py --loop 60  # 每 60 秒上报一次（常驻）
  python scripts/publish_progress.py --dry-run  # 只打印快照内容
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
LOG_DIR = ROOT / "logs"
sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(ROOT))
from core import store  # noqa: E402  待重写口径唯一来源（与守护/看护共用）

CLOUD_ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
CLOUD_KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"


def log(msg: str) -> None:
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


def _scalar(conn: sqlite3.Connection, sql: str, params=()) -> int:
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    except Exception:
        return 0


def collect_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """各环节待办数。口径与 pipeline_daemon.count_pending* 完全一致。"""
    return {
        "待转录": _scalar(conn, """
            select count(*) from items where transcript_status='not_requested'
              and (keep_status is null or keep_status != 'drop')"""),
        "待纠错": _scalar(conn, """
            select count(*) from transcripts t join items i on i.uid=t.uid
            where t.status='ok' and t.chars>0
              and t.polish_status in ('not_requested','failed')
              and coalesce(i.keep_status,'')!='drop'"""),
        # 待摘要：唯一口径在 core.store.count_summary_pending（排除 no_body /
        # gave_up / drop）。原来这里自己写了一段「没有 ok 摘要」的 SQL，
        # 比守护多算 8 条，控制台进度与守护日志长期对不上。
        "待摘要": store.count_summary_pending(conn),
        # 待重写：判 suspect 的摘要。这批都有 ok 摘要，上面的「待摘要」看不到它们，
        # 所以必须单列——否则面板显示待办 0 而守护在跑重写，人无法判断进度。
        "待重写": store.count_rewrites(conn),
        "待价值审查": _scalar(conn, """
            select count(*) from items
            where (keep_status='' or keep_status is null)
              and transcript_status in ('not_requested','ok','empty')"""),
        # 【2026-12-07】改与守护同口径（进卷）。原来这里还是 keep_status!='drop'，
        # 而 faithfulness_check.pending_count 已切成进卷口径 → 面板与守护报的
        # 不是同一个数，看面板会以为「守护漏跑了」。
        "待忠实度抽检": _scalar(conn, f"""
            select count(*) from summaries s
            join transcripts t on t.uid=s.uid and t.status='ok' and t.chars>0
            join items i on i.uid=s.uid
            where s.status='ok' and (s.faith_status='' or s.faith_status is null)
              and {store.in_volume_where('i')}"""),
        "待关键帧": _scalar(conn, """
            select count(*) from items i
            where i.media_kind='video' and i.transcript_status='ok'
              and coalesce(i.keep_status,'')!='drop'
              and (i.keyframe_status='' or i.keyframe_status is null)"""),
        "已转录": _scalar(conn, "select count(*) from items where transcript_status='ok'"),
        "已摘要": _scalar(conn, "select count(*) from summaries where status='ok'"),
        "价值过滤剔除": _scalar(conn, "select count(*) from items where keep_status='drop'"),
        "待复核": _scalar(conn, f"""
            -- 必须去重：同一条目既可能判摘要忠实度 suspect、又可能判转录幻觉
            -- suspect。原实现是两条 count 相加，同一 uid 被算两次，面板显示
            -- 1015 而复核队列只有 981，人一对账就发现「数不准」。
            select count(*) from items i
            where {store.in_volume_where('i')}
              and (
                exists (select 1 from summaries s
                        where s.uid = i.uid and s.status = 'ok'
                          and s.faith_status = 'suspect')
                or exists (select 1 from transcripts t
                           where t.uid = i.uid and t.status = 'ok'
                             and t.halluc_status = 'suspect')
              )"""),
    }


def collect_rates(conn: sqlite3.Connection) -> dict[str, int]:
    """最近 1 小时的推进速率（条/小时）。用来判断「还在动」还是「卡住了」。"""
    one_hour = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    return {
        "转录条/时": _scalar(conn,
            "select count(*) from transcripts where created_at>=?", (one_hour,)),
        "摘要条/时": _scalar(conn,
            "select count(*) from summaries where created_at>=?", (one_hour,)),
        "抽检条/时": _scalar(conn,
            "select count(*) from summaries where faith_status!='' "
            "and created_at>=?", (one_hour,)),
    }


def _tail(path: Path, lines: int = 12) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return [ln for ln in text.splitlines() if ln.strip()][-lines:]


_proc_cache: dict = {"at": 0.0, "lines": []}


def python_cmdlines(ttl: float = 5.0) -> list[str]:
    """一次拿到所有 python 进程的命令行，5 秒内复用。

    原本健康检查和「正在跑什么」各起一次 powershell，一次快照要 2 秒以上；
    合并成一次后，两个问题共用同一份进程快照，结论也不会自相矛盾。
    """
    now = time.time()
    if now - _proc_cache["at"] < ttl:
        return _proc_cache["lines"]
    lines: list[str] = []
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             # 必须先把控制台输出编码改成 UTF-8：Windows PowerShell 5.1 在
             # 重定向时按 ANSI(GBK) 写，命令里一旦出现中文路径（本项目大量中文
             # 标题/目录），Python 侧按 UTF-8 解码就会在读取线程里抛
             # UnicodeDecodeError，stdout 变成空/残缺——症状是「守护明明在跑，
             # 面板显示已停止、进行中为空」。这个异常不会冒到调用方。
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" "
             "| ForEach-Object { $_.CommandLine }"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
        ).stdout
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    except Exception:
        lines = []
    _proc_cache["at"] = now
    _proc_cache["lines"] = lines
    return lines


_SCRIPT_RE = re.compile(r"scripts[\\/]([a-z_0-9]+)\.py")


def collect_latest() -> dict:
    """当前正在跑什么 + 最近日志。

    只看日志时间是不够的：脚本跑完，日志的 mtime 还会新 5 分钟，
    于是「已结束」会被显示成「正在执行」。这里再对一遍进程，两边都成立才算在跑。
    """
    running = set()
    for line in python_cmdlines():
        m = _SCRIPT_RE.search(line)
        if m:
            running.add(m.group(1))

    active: list[dict] = []
    finished: list[dict] = []
    for child in sorted(LOG_DIR.glob("child-*.log")):
        try:
            age = time.time() - child.stat().st_mtime
        except OSError:
            continue
        if age >= 300:
            continue
        stem = child.stem.replace("child-", "")
        item = {"script": stem, "秒前更新": int(age), "尾部": _tail(child, 6)}
        (active if stem in running else finished).append(item)

    pipeline_tail = _tail(LOG_DIR / "pipeline.log", 10)
    return {
        "进行中": active,
        "最近结束": finished,
        "流水线日志": pipeline_tail,
    }


def collect_health() -> dict:
    """磁盘、ollama、守护存活、图片链接到期风险。"""
    import shutil
    try:
        free_gb = round(shutil.disk_usage(ROOT).free / 1e9, 1)
    except OSError:
        free_gb = -1
    ollama_ok = False
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=4) as r:
            ollama_ok = r.status == 200
    except Exception:
        ollama_ok = False
    daemon_alive = any("pipeline_daemon" in ln for ln in python_cmdlines())

    # 图片链接到期风险：读 image_link_audit.py 落的最新缓存，不在这里重扫
    # 51 卷（进度接口 8s 内会被反复调用，扫卷会把面板拖慢）。
    img_due, img_next, img_stale = 0, "", 0
    try:
        cache = ROOT / "config" / "state" / "image-audit-latest.json"
        if cache.exists():
            data = json.loads(cache.read_text(encoding="utf-8"))
            img_due = int(data.get("within_30d", 0)) + int(data.get("within_7d", 0))
            img_stale = int(data.get("stale", 0))
            img_next = str(data.get("next_expiry", ""))
    except (OSError, ValueError, TypeError):
        pass

    return {
        "磁盘剩余GB": free_gb,
        "ollama可达": ollama_ok,
        "守护在跑": daemon_alive,
        "图片将过期": img_due,
        "图片已过期": img_stale,
        "图片最近到期日": img_next,
    }


def build_snapshot() -> dict:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        snap = {
            "kind": "progress",
            "status": "ok",
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "counts": collect_counts(conn),
            "rates": collect_rates(conn),
            "latest": collect_latest(),
            "health": collect_health(),
        }
    finally:
        conn.close()
    counts = snap["counts"]
    pending = sum(counts[k] for k in ("待转录", "待纠错", "待摘要", "待重写",
                                      "待忠实度抽检", "待关键帧"))
    snap["message"] = (
        f"待办 {pending} 条｜已转录 {counts['已转录']}｜已摘要 {counts['已摘要']}"
        f"｜待复核 {counts['待复核']}"
    )
    snap["meta"] = json.dumps(snap, ensure_ascii=False)
    return snap


def publish(snap: dict) -> bool:
    payload = json.dumps({
        "kind": "progress",
        "status": snap["status"],
        "message": snap["message"],
        "meta": snap["meta"],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{CLOUD_ENDPOINT}/.cloud/database/rest/events",
        data=payload,
        headers={
            "x-wb-webapp-access-key": CLOUD_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status // 100 == 2


def main() -> int:
    ap = argparse.ArgumentParser(description="上报流水线实时进度到云端")
    ap.add_argument("--loop", type=int, default=0, help="循环上报间隔秒（0=只报一次）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不上报")
    args = ap.parse_args()

    while True:
        try:
            snap = build_snapshot()
            if args.dry_run:
                print(json.dumps(snap, ensure_ascii=False, indent=2))
            else:
                ok = publish(snap)
                log(("已上报：" if ok else "上报失败：") + snap["message"])
        except Exception as exc:  # 上报失败绝不影响主流程
            log(f"进度上报异常（不影响流水线）：{type(exc).__name__}: {exc}")
        if not args.loop:
            break
        time.sleep(max(10, args.loop))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
