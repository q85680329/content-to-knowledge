#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""开机采集总入口：一次拉齐所有来源，再交给常驻守护加工。

设计约束
--------
- 只做「采集 + 拉起」，不做转录 / 摘要 / 建卷（那是守护的职责）。
- 各源串行执行，避免抖音浏览器 profile 与数据库写锁冲突。
- 单源失败不影响其他源；失败写报告，登录失效额外推告警。
- 成功后写去重标记，抑制守护当天 12:30 / 21:30 / 23:00 的重复采集窗口。

用法
----
  python scripts/startup_collect_all.py            # 正式执行
  python scripts/startup_collect_all.py --dry-run  # 只打印计划，不执行
"""
from __future__ import annotations

import argparse
import random
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.failure_class import classify_failure  # noqa: E402

PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
LOG = ROOT / "logs" / "startup_collect.log"
OUTPUT = ROOT / "output"
STATE = ROOT / "config" / "state"
BIG_MARKER = STATE / ".last_big_refresh"
BILI_MARKER = STATE / ".last_bili_refresh"

# (key, 中文名, 脚本, 参数, 超时秒)
STEPS = [
    ("obsync", "公众号文章（Obsync 云端队列）", "obsync_manual_pull.py", [], 10 * 60),
    ("local", "本地 / WPS / 百度网盘目录", "collect_inputs.py", ["--apply"], 40 * 60),
    ("douyin", "抖音收藏", "refresh_new_favorites.py", ["--max-items", "300"], 75 * 60),
    ("bili", "B站收藏", "bilibili_import.py", ["--favorites", "600"], 30 * 60),
    ("daemon", "拉起后续流水线", "start_daemon.py",
     ["--with-watchdog", "--with-progress"], 5 * 60),
]

DOUYIN_LOGIN_MARKERS = (
    "login_required", "login is required", "登录已过期", "登录已失效",
    "登录过期", "请先登录",
)
BILI_LOGIN_MARKERS = (
    "nav 未返回 mid", "检查扫码是否成功", "未登录", "二维码已失效",
    "扫码超时", "生成二维码失败", "扫码成功但没拿到 SESSDATA",
)

# R347：开机采集的瞬态网络超时步骤级退避（公开依据：AWS Durable Execution
# SDK《Retry Strategies》exponentialBackoff + jitter；AWS SQS DLQ 只把可重试
# 故障退回队列，终态/登录失效不重试）。
# 范围仅 obsync / bili 两个网络型云端源：local(rc=3) 是源正文质量终态，
# douyin 用时 75min、daemon 是常驻进程拉起，均不重复跑。
RETRYABLE_STEP_KEYS = frozenset({"obsync", "bili"})
STEP_RETRIES = 2
STEP_BASE_SEC = 6.0
STEP_CAP_SEC = 45.0
NETWORK_MARKERS = (
    "timed out", "timeout", "超时", "connection", "连接",
    "remote disconnected", "connectionreset", "urlerror", "eof occurred",
)


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def alert(msg: str, tech: str = "") -> None:
    """复用抖音同步脚本的告警通道（Server酱 / 飞书 / 云端事件）。

    config/alert_channels.json 里已配置 Server酱，手机微信能收到。
    没有配置渠道时只落 logs/sync_alerts.log，不阻断采集。
    """
    try:
        from refresh_new_favorites import alert as _alert
        _alert(msg, tech=tech)
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ 告警发送失败（不影响采集）: {type(exc).__name__}")


def atomic_write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(value, encoding="utf-8")
    tmp.replace(path)


def contains_any(text: str, markers: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(m.lower() in low for m in markers)


def douyin_login_failed(text: str) -> bool:
    return contains_any(text, DOUYIN_LOGIN_MARKERS)


def bili_login_failed(text: str) -> bool:
    """只在失败输出里判凭证失效，不把正常日志里的「复用已存凭证」误判。"""
    return contains_any(text, BILI_LOGIN_MARKERS)


def is_retryable_step(key: str, rc: int, tail: str) -> bool:
    """仅网络型云端源、仅瞬态超时/连接故障可退避重试；登录失效与终态一律不重试。"""
    if key not in RETRYABLE_STEP_KEYS or rc == 0:
        return False
    # 整体超时（rc=124）说明已耗尽步骤预算，再跑只会双倍耗时。
    if rc == 124:
        return False
    text = tail or ""
    if bili_login_failed(text) or douyin_login_failed(text):
        return False
    if classify_failure(text) == "terminal":
        return False
    low = text.lower()
    return any(m in low for m in NETWORK_MARKERS)


def retry_delay(attempt: int, *, rng=None) -> float:
    """等抖动指数退避：attempt 从 1 起，上限 STEP_CAP_SEC。"""
    ceiling = min(STEP_CAP_SEC, STEP_BASE_SEC * (2 ** max(0, int(attempt) - 1)))
    return ceiling / 2 + (rng or random).uniform(0, ceiling / 2)


def run_step(step: tuple, *, retries: int = STEP_RETRIES, rng=None) -> dict:
    key, title, script, args, timeout = step
    cmd = [str(PY), str(ROOT / "scripts" / script), *args]
    retries = max(0, int(retries))
    seconds = 0
    used_retries = 0
    for attempt in range(1, retries + 2):
        log(f"开始 {title}: {script} {' '.join(args)}"
            + (f"（退避重试 {used_retries}/{retries}）" if used_retries else ""))
        started = datetime.now()
        try:
            proc = subprocess.run(
                cmd, cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
            rc = proc.returncode
            tail = "\n".join(
                ln for ln in ((proc.stdout or "") + (proc.stderr or "")).splitlines() if ln.strip()
            )[-4000:]
        except subprocess.TimeoutExpired:
            rc = 124
            tail = f"超时（>{timeout // 60} 分钟）"
        except Exception as exc:  # noqa: BLE001
            rc = -1
            tail = f"{type(exc).__name__}: {exc}"
        seconds += int((datetime.now() - started).total_seconds())
        log(f"完成 {title}: rc={rc}，耗时 {seconds}s"
            + (f"（第 {attempt} 次尝试）" if attempt > 1 else ""))
        if attempt <= retries and is_retryable_step(key, rc, tail):
            delay = retry_delay(attempt, rng=rng)
            used_retries += 1
            log(f"⚠ {title} 瞬态网络故障，{delay:.1f}s 后退避重试"
                f"（{used_retries}/{retries}）：{tail.strip().splitlines()[-1][:120]}")
            time.sleep(delay)
            continue
        break
    return {"key": key, "title": title, "script": script, "rc": rc,
            "seconds": seconds, "tail": tail, "retries": used_retries}


def write_report(results: list[dict]) -> Path:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = OUTPUT / f"开机采集报告-{stamp}.md"
    lines = [
        f"# 开机采集报告 · {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"- 步骤：{len(results)}｜失败：{sum(1 for r in results if r['rc'] != 0)}",
        "",
    ]
    for r in results:
        mark = "✓" if r["rc"] == 0 else "✗"
        retry_tag = f"，含 {r['retries']} 次退避重试" if r.get("retries", 0) else ""
        lines += [
            f"## {mark} {r['title']}（rc={r['rc']}，{r['seconds']}s{retry_tag}）",
            "",
            "```",
            r["tail"] or "（无输出）",
            "```",
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不执行")
    args = ap.parse_args()

    if args.dry_run:
        print("开机采集计划：")
        for key, title, script, params, timeout in STEPS:
            print(f"  {key:8} {title:28} {script} {' '.join(params)}  (≤{timeout // 60}min)")
        return 0

    log("=== 开机采集总入口启动 ===")
    results: list[dict] = []
    today = datetime.now().strftime("%Y-%m-%d")

    for step in STEPS:
        key = step[0]
        result = run_step(step)
        results.append(result)

        if key == "douyin":
            if result["rc"] == 0:
                # 当天 12:30 / 21:30 兜底窗口不再重复拉抖音。
                # 用 -all 哨兵值，daemon 的 big_refresh_marker_matches() 认识它。
                atomic_write(BIG_MARKER, f"{today}-all")
            elif douyin_login_failed(result["tail"]):
                alert(
                    "抖音登录失效，开机采集已跳过抖音。请在电脑上重新登录："
                    "cd /d/douyin-knowledge && douyin.cmd login",
                    tech=result["tail"],
                )

        if key == "bili":
            if result["rc"] == 0:
                atomic_write(BILI_MARKER, today)
            else:
                if bili_login_failed(result["tail"]):
                    msg = (
                        "B站凭证失效，开机采集已跳过B站。请在电脑上重新扫码："
                        "cd /d/douyin-knowledge && "
                        "./douyin-favorites-to-knowledge/.venv/Scripts/python.exe "
                        "scripts/bilibili_import.py --relogin --favorites 600"
                    )
                else:
                    msg = "B站收藏采集失败，详情看 logs/child-bilibili_import.log。"
                alert(msg, tech=result["tail"])

    report = write_report(results)
    failed = [r["title"] for r in results if r["rc"] != 0]
    log(f"=== 开机采集结束：失败 {len(failed)} 项｜报告 {report.name} ===")
    return 0  # 失败隔离：退出码保持 0，不让 Windows 任务误判成需要重试


if __name__ == "__main__":
    raise SystemExit(main())
