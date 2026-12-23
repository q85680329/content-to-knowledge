#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R198 夜间维护编排：一个入口串起整条维护链。

为什么要有这个脚本
------------------
维护动作散在四个脚本里（collect_inputs / enrich_retry / backup_db /
backup_guard），以前全靠人记顺序。R198 把它们编排成单入口，Windows 任务
计划程序只需要挂这一个命令，其余脚本继续独立可用。

编排步骤（固定顺序，前一步失败不阻断后续步骤，但会体现在报告里）：
  1. collect      一键收网：扫描 F 盘本地仓库新输入并入库（uid 幂等）
  2. enrich_retry 待补队列重试：seed + 补抓一批（默认 30 条）
  3. backup       数据库快照 + 校验（backup_db.py）
  4. rotate       备份轮转（backup_guard.py --rotate）——**默认 dry-run**，
                  只列出将删谁；真删必须显式传 --rotate-apply（不可恢复）
  5. selfcheck    全量自检（selfcheck.py，**不带 --fast**）——只读，覆盖
                  A~W 全部静态守卫。R223（2026-12-17）：守护每轮自检已改
                  --fast（只跑口径漂移 A+B+E），C~W 静态项此前无自动触发
                  路径，挂到本步骤兜底。放在四步之后：先完成救命的快照与
                  轮转，自检失败只体现在报告里，不拦备份。
                  R224/F5（2026-12-17）：selfcheck 内置签名缓存——源码+库
                  签名未变且上次全绿时秒级复用结论（日志出现「[F5] 签名缓存
                  命中」），不再每次登录都烧 18 分钟；需真跑时用 --force。

安全约定：
- 本脚本自身不做任何文件移动/删除；删除只发生在 backup_guard（其自身
  默认 dry-run、有 pick_keep 保留规则兜底），且需 --rotate-apply 放行。
- selfcheck 只读，不改库不改卷；它失败（rc=1）只记报告，不影响其余步骤。
- 步骤结果写入 output/nightly-report-<时刻>.md 和 nightly-latest.json，
  供控制台/人工查阅。

用法：
    python scripts/nightly_maintenance.py                 # 跑全部五步
    python scripts/nightly_maintenance.py --dry-run       # 只列计划不执行
    python scripts/nightly_maintenance.py --rotate-apply  # 轮转真删
    python scripts/nightly_maintenance.py --install-task  # 打印任务计划命令
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
PYTHON = sys.executable

# 每步超时（秒）。collect 含网络抓取，放宽到 40 分钟。
# selfcheck 全量曾实测 18 分钟（E5：万级条目下全量守卫耗时），给 20 分钟
# 余量；超时按失败记，不拦其余步骤。
STEP_TIMEOUTS = {
    "collect": 40 * 60,
    "enrich_retry": 15 * 60,
    "backup": 3 * 60,
    "rotate": 2 * 60,
    "selfcheck": 20 * 60,
}

TAIL_LINES = 12  # 报告里每步保留的输出尾部行数

# 允许的「带附注成功」退出码：
# collect=3 来自 ingest_sources 的 failed>0——那 18 条 30 字以下的定位/短笔记
# 永远过不了 min-chars 校验，每晚必然拒收，属预期噪音，不算失败（报告里仍可查）。
ACCEPTABLE_RC: dict[str, set[int]] = {"collect": {3}}


def is_failed(r: dict) -> bool:
    return r["rc"] != 0 and r["rc"] not in ACCEPTABLE_RC.get(r["step"], set())


def build_steps(*, backup_keep: int, rotate_apply: bool, enrich_limit: int,
                skip: set[str]) -> list[dict]:
    """组装步骤清单。单独抽出是为了可测试与 --dry-run 复用同一份计划。"""
    steps: list[dict] = []
    if "collect" not in skip:
        steps.append({"name": "collect", "title": "一键收网（新输入入库）",
                      "cmd": [PYTHON, str(ROOT / "scripts" / "collect_inputs.py"),
                              "--apply"]})
    if "enrich_retry" not in skip:
        steps.append({"name": "enrich_retry", "title": "待补队列重试",
                      "cmd": [PYTHON, str(ROOT / "scripts" / "enrich_retry.py"),
                              "--seed", "--apply", "--limit", str(enrich_limit)]})
    if "backup" not in skip:
        steps.append({"name": "backup", "title": "数据库快照+校验",
                      "cmd": [PYTHON, str(ROOT / "scripts" / "backup_db.py"),
                              "--keep", str(max(backup_keep, 10))]})
    if "rotate" not in skip:
        # 【契约】轮转默认只 dry-run，真删必须显式 --rotate-apply 放行。
        # Q198 守卫守着这条：夜间编排是无人值守入口，不得销毁备份。
        #
        # R243：备份目录只涨不消的根因不在这里，而在 backup_db.py 的
        # 「快照+清理」只扫 backups/ 一个目录——config/state/backups/ 无人管。
        # 有界增长在 backup_db 那层解决（移动到隔离区，可回退），不动本步骤。
        cmd = [PYTHON, str(ROOT / "scripts" / "backup_guard.py"),
               "--rotate", "--keep", str(backup_keep), "--keep-temps", "3"]
        if rotate_apply:
            cmd.append("--apply")
        steps.append({"name": "rotate", "title": "备份轮转"
                      + ("（真删）" if rotate_apply else "（dry-run）"),
                      "cmd": cmd})
    if "selfcheck" not in skip:
        # R223：不带 --fast = 全量自检（A~W）。这是 C~W 静态守卫在现网
        # 唯一的自动触发路径，绝不能在这里误传 --fast 让它退化成快模式。
        steps.append({"name": "selfcheck", "title": "全量自检（A~W 口径守卫）",
                      "cmd": [PYTHON, str(ROOT / "scripts" / "selfcheck.py")]})
    if "vault_health" not in skip:
        # M5（2026-12-23）：vault 只读体检报告（孤立页/重复概念/定义缺失/来源问题），
        # 随夜间维护定时刷新 99-规则/体检报告/最新体检报告.md，不改任何笔记。
        steps.append({"name": "vault_health", "title": "vault 体检报告（M5 只读）",
                      "cmd": [PYTHON, str(ROOT / "scripts" / "vault_health_report.py")]})
    return steps


def run_step(step: dict) -> dict:
    """执行一步，捕获输出尾部。永不抛异常——失败也是报告里的一行。"""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            step["cmd"], cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=STEP_TIMEOUTS[step["name"]],
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        tail = [ln for ln in out.splitlines() if ln.strip()][-TAIL_LINES:]
        return {"step": step["name"], "title": step["title"], "cmd": step["cmd"],
                "rc": proc.returncode, "seconds": round(time.monotonic() - t0, 1),
                "tail": tail}
    except subprocess.TimeoutExpired:
        return {"step": step["name"], "title": step["title"], "cmd": step["cmd"],
                "rc": 124, "seconds": round(time.monotonic() - t0, 1),
                "tail": [f"超时（>{STEP_TIMEOUTS[step['name']] // 60} 分钟）"]}
    except Exception as exc:  # noqa: BLE001
        return {"step": step["name"], "title": step["title"], "cmd": step["cmd"],
                "rc": -1, "seconds": round(time.monotonic() - t0, 1),
                "tail": [f"{type(exc).__name__}: {exc}"]}


def write_report(results: list[dict], *, dry_run: bool) -> tuple[Path, Path]:
    """写 markdown 报告 + JSON 快照。返回 (md 路径, json 路径)。"""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M")
    failed = [r for r in results if is_failed(r)]
    lines = [
        f"# 夜间维护报告 · {now:%Y-%m-%d %H:%M}",
        "",
        f"- 结果：{'全部成功 ✓' if not failed else '失败 ' + str(len(failed)) + ' 步 ✗'}"
        + ("（dry-run：未执行任何步骤）" if dry_run else ""),
        f"- 步骤数：{len(results)}｜总耗时 "
        f"{sum(r['seconds'] for r in results):.0f} 秒",
        "",
    ]
    for r in results:
        mark = ("✓" if r["rc"] == 0 else "△") if not is_failed(r) else "✗"
        if dry_run:
            mark = "→"
        lines.append(f"## {mark} {r['title']}（{r['step']}）"
                     f" — rc={r['rc']}，{r['seconds']}s")
        lines.append("")
        lines.append("```")
        lines.extend(r["tail"] or ["（无输出）"])
        lines.append("```")
        lines.append("")
    md = OUTPUT / f"nightly-report-{stamp}.md"
    md.write_text("\n".join(lines), encoding="utf-8")

    js = OUTPUT / "nightly-latest.json"
    js.write_text(json.dumps({
        "time": now.isoformat(timespec="seconds"), "dry_run": dry_run,
        "failed": [r["step"] for r in failed], "results": results,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return md, js


def print_schtasks() -> int:
    """打印注册 Windows 登录自启的任务计划命令（不直接改系统）。"""
    script = ROOT / "scripts" / "nightly_maintenance.py"
    cmd = (f'schtasks /Create /TN "DouyinKB_NightlyMaintenance" /SC ONLOGON '
           f'/DELAY 0003:00 /TR "\'{PYTHON}\' \'{script}\'" /F')
    print("以管理员/当前用户身份运行以下命令即可挂开机自启：\n")
    print(cmd)
    print("\n删除自启：schtasks /Delete /TN \"DouyinKB_NightlyMaintenance\" /F")
    print("立即试跑：schtasks /Run /TN \"DouyinKB_NightlyMaintenance\"")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="R198 夜间维护编排（收网→重试→备份→轮转→全量自检→vault体检）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印计划并生成报告框架，不执行任何步骤")
    ap.add_argument("--backup-keep", type=int, default=10,
                    help="正式快照保留份数（rotate 与 backup 共用，最低 10）")
    ap.add_argument("--rotate-apply", action="store_true",
                    help="轮转真删（默认 dry-run 只列清单；不可恢复，慎用）")
    ap.add_argument("--enrich-limit", type=int, default=30,
                    help="待补队列本轮最多重试条数")
    ap.add_argument("--skip", nargs="*", default=[],
                    choices=["collect", "enrich_retry", "backup", "rotate", "selfcheck", "vault_health"],
                    help="跳过指定步骤")
    ap.add_argument("--install-task", action="store_true",
                    help="打印 Windows 任务计划程序注册命令（不改系统）")
    args = ap.parse_args()

    if args.install_task:
        return print_schtasks()

    steps = build_steps(backup_keep=args.backup_keep, rotate_apply=args.rotate_apply,
                        enrich_limit=args.enrich_limit, skip=set(args.skip))
    if args.dry_run:
        print("计划步骤：")
        for s in steps:
            print(f"  {s['name']:14} {' '.join(s['cmd'][2:])}")
        results = [{"step": s["name"], "title": s["title"], "cmd": s["cmd"],
                    "rc": 0, "seconds": 0, "tail": ["（dry-run 未执行）"]}
                   for s in steps]
        md, _js = write_report(results, dry_run=True)
        print(f"报告框架：{md}")
        return 0

    results = [run_step(s) for s in steps]
    md, js = write_report(results, dry_run=False)
    for r in results:
        mark = "✓" if r["rc"] == 0 else ("△" if not is_failed(r) else "✗")
        print(f"{mark} {r['title']} rc={r['rc']} ({r['seconds']}s)")
    print(f"报告：{md}\n快照：{js}")
    return 1 if any(is_failed(r) for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
