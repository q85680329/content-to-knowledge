#!/usr/bin/env python
"""全量强制重跑加工层 + 重建卷（2026-12-07 用户拍板「带 force 真·彻底」）。

用户选定：带 force 全量重做 + 后台跑 + 进度报告。本脚本是那个后台编排器。

设计要点
--------
1. **不投 ima**：全程只 --export 本地卷，没有 --apply/--confirm-upload。
2. **依赖顺序**：纠错 → 摘要 → 幻觉规则重扫 → 忠实度规则重判 → 关键帧 →
   A17 增量打标 → 简报 → 建卷 → 预览 → 图片体检。每一步必须在上一步之后。
3. **可中断续跑**：每步完成写 output/full-refresh-progress.json（含步骤索引、
   状态、时间戳、各步 rc）。中断后重跑会从第一个未完成步骤继续。
4. **转录不 force**：transcribe_batch 没有 --force；2396 条 ok 转录是终态，
   不重跑（脚本本身也不支持）。2 条 failed 交给守护常态补，不在本轮。
5. **ollama 串行**：纠错/摘要都调 qwen3.5，用 subprocess 串行执行，不并发。
6. **一步失败不停全局**：记录 rc 后继续下一步，最后汇总；这样单个脚本的
   偶发失败不影响其余步骤产出，用户能从进度文件看到全部结果。

用法
----
    python scripts/full_refresh_force.py            # 后台编排（被 start 拉起）
    python scripts/full_refresh_force.py --status   # 只看进度（前台）
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
LOG_DIR = ROOT / "logs"
PROGRESS = ROOT / "output" / "full-refresh-progress.json"
BASELINE = ROOT / "output" / "baseline-before-fullforce-20261207.json"

sys.stdout.reconfigure(encoding="utf-8")

# (name, argv) —— argv 不含解释器与脚本名
STEPS = [
    # 2026-12-07 13:51 最终定 workers=2（提速约 30%）。
    # 13:45 首试 workers=2 见长文 reject 增加，13:48 一度误判为「并发有害」回退 1；
    # 13:51 实测 workers=1 同一条也偶发 reject（temperature=0.2 采样波动），
    # 证明 reject 与并发无关，回退理由不成立。
    # 同时在 polish_transcript.py 修了「rejected 写空 polished」的真 bug：
    # force 重跑被拒时保留旧稿，workers=2 的采样波动不再造成数据损失。
    ("纠错--force", ["polish_transcript.py", "--force", "--workers", "2"]),
    ("摘要--force", ["summarize_batch.py", "--force", "--workers", "2"]),
    ("幻觉规则重扫", ["detect_hallucination.py", "--rescan-clean", "--limit", "0"]),
    ("忠实度规则重判", ["faithfulness_check.py", "--rejudge-rules", "--apply", "--limit", "0"]),
    # 关键帧脚本无 force：1979 条 done 是终态，硬重置会几千次 ffmpeg+视觉模型、
    # 破坏终态设计。--all（不带 --retry-failed）补 1404 条未做的；4 条 failed 下一轮。
    ("关键帧--all", ["generate_video_keyframes.py", "--all", "--limit", "0"]),
    ("A17增量打标", ["shadow_decision.py", "--apply", "--only-unmarked"]),
    ("简报重建", ["build_briefing.py", "--all"]),
    ("建卷--export", ["build_kb.py", "--export"]),
    ("预览重建", ["build_preview.py"]),
    ("图片体检", ["image_link_audit.py"]),
]


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_progress() -> dict:
    if PROGRESS.exists():
        try:
            return json.loads(PROGRESS.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return {"started_at": now(), "status": "running", "steps": [], "summary": ""}


def save_progress(p: dict) -> None:
    PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")


def run_step(name: str, argv: list[str], p: dict) -> int:
    log_path = LOG_DIR / f"full-refresh-{name.split('--')[0]}.log"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [str(PY), str(SCRIPTS / argv[0]), *argv[1:]]
    print(f"[{now()}] START {name}: {' '.join(argv)}", flush=True)
    started = time.time()
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n=== {now()} {name} ===\n")
        fh.flush()
        r = subprocess.run(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT)
    secs = round(time.time() - started, 1)
    entry = {"name": name, "rc": r.returncode, "secs": secs,
             "at": now(), "log": f"logs/{log_path.name}"}
    p["steps"].append(entry)
    save_progress(p)
    print(f"[{now()}] DONE  {name}: rc={r.returncode} {secs}s", flush=True)
    return r.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="全量强制重跑加工层 + 重建卷")
    ap.add_argument("--status", action="store_true", help="只看进度")
    args = ap.parse_args()

    if args.status:
        if not PROGRESS.exists():
            print("尚无进度文件")
            return 0
        p = load_progress()
        print(f"状态: {p.get('status')}｜开始: {p.get('started_at')}")
        for i, s in enumerate(p["steps"], 1):
            print(f"  {i:>2}. {s['name']:<16} rc={s['rc']} {s['secs']}s  {s['at']}")
        print(f"完成 {len(p['steps'])}/{len(STEPS)} 步")
        if p.get("summary"):
            print(p["summary"])
        return 0

    if not PY.exists():
        print(f"venv 解释器不存在: {PY}")
        return 1
    p = load_progress()
    # 【2026-12-07 修】断点续跑只认 rc==0 的步骤为「已完成」。
    # 原实现把失败步骤（rc!=0）也放进 done，巡检器自愈重启时会 SKIP 掉它们，
    # 导致失败步骤永远不重试、用户也看不到重试机会。失败记录仍留在
    # p["steps"] 里供审计（--status 可见），只是不进 done 集合。
    done = {s["name"] for s in p["steps"] if s.get("rc") == 0}
    failed: list[str] = []
    for name, argv in STEPS:
        if name in done:
            print(f"SKIP  {name}（已完成）", flush=True)
            continue
        rc = run_step(name, argv, p)
        if rc != 0:
            failed.append(f"{name}(rc={rc})")
    p["status"] = "done" if not failed else "done_with_errors"
    p["finished_at"] = now()
    p["summary"] = ("全部完成" if not failed
                    else f"有失败步骤: {', '.join(failed)}")
    save_progress(p)
    print(f"[{now()}] 编排结束：{p['summary']}", flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
