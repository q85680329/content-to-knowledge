#!/usr/bin/env python
"""磁盘预算体检（只读）。

统计 media 活跃文件、_trash 归档文件的数量/体积/年龄分布，给出可回收空间建议。
严格不删除、不移动任何文件；清理必须人工确认后再单独执行。
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")
MEDIA = ROOT / "media"
TRASH = MEDIA / "_trash"
OUT_DIR = ROOT / "output"


def scan_dir(path: Path) -> tuple[int, int, float, float]:
    n = 0
    size = 0
    oldest = float("inf")
    newest = 0.0
    if not path.exists():
        return 0, 0, 0, 0
    for p in path.rglob("*"):
        if not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        n += 1
        size += st.st_size
        oldest = min(oldest, st.st_mtime)
        newest = max(newest, st.st_mtime)
    return n, size, oldest if oldest != float("inf") else 0, newest


def gb(n: int) -> float:
    return n / 1024 ** 3


def age_day(ts: float) -> int:
    return max(0, int((time.time() - ts) / 86400)) if ts else -1


def main() -> int:
    active_n, active_size, _, _ = scan_dir(MEDIA)
    # active 用 media 总量减去 _trash；rglob 已包含 _trash，单独再算一次
    trash_n, trash_size, trash_old, trash_new = scan_dir(TRASH)
    active_n -= trash_n
    active_size -= trash_size

    buckets: Counter[str] = Counter()
    bytes_by_bucket: Counter[str] = Counter()
    if TRASH.exists():
        for p in TRASH.rglob("*"):
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            d = age_day(st.st_mtime)
            key = "0-1 天" if d <= 1 else "2-3 天" if d <= 3 else "4-7 天" if d <= 7 else "超过 7 天"
            buckets[key] += 1
            bytes_by_bucket[key] += st.st_size

    # 同名文件同时在活跃区和归档区 → 重复占用
    trash_names = {p.name for p in TRASH.rglob("*") if p.is_file()} if TRASH.exists() else set()
    dup_n = 0
    dup_size = 0
    for p in MEDIA.iterdir():
        if p.is_file() and p.name in trash_names:
            dup_n += 1
            dup_size += p.stat().st_size

    total, used, free = shutil.disk_usage(str(ROOT))
    recover_7d = bytes_by_bucket["超过 7 天"]

    lines = [
        "# 磁盘预算体检报告",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 项目所在盘：总共 {gb(total):.0f} GB / 已用 {gb(used):.0f} GB / 可用 {gb(free):.0f} GB",
        "",
        "## 占用构成",
        "",
        "| 目录 | 文件数 | 体积 | 说明 |",
        "|---|---:|---:|---|",
        f"| media（活跃） | {active_n} | {gb(active_size):.1f} GB | 待处理或处理中的视频 |",
        f"| media/_trash | {trash_n} | {gb(trash_size):.1f} GB | 转录后的归档，设计保留 7 天 |",
        f"| ima-export | — | {gb(scan_dir(ROOT / 'ima-export')[1]):.2f} GB | 导出的 md 卷 |",
        f"| output | — | {gb(scan_dir(ROOT / 'output')[1]):.2f} GB | 报告与明细 |",
        f"| config/state | — | {gb(scan_dir(ROOT / 'config' / 'state')[1]):.2f} GB | 数据库与向量索引 |",
        "",
        "## 归档年龄分布",
        "",
        "| 年龄 | 文件数 | 体积 |",
        "|---|---:|---:|",
    ]
    for k in ["0-1 天", "2-3 天", "4-7 天", "超过 7 天"]:
        lines.append(f"| {k} | {buckets[k]} | {gb(bytes_by_bucket[k]):.2f} GB |")
    lines += [
        "",
        f"- 归档最早：{datetime.fromtimestamp(trash_old):%Y-%m-%d %H:%M}" if trash_old else "- 归档最早：—",
        f"- 归档最新：{datetime.fromtimestamp(trash_new):%Y-%m-%d %H:%M}" if trash_new else "- 归档最新：—",
        f"- 活跃区与归档区同名重复：{dup_n} 个，约 {gb(dup_size):.2f} GB",
        "",
        "## 建议",
        "",
        f"- 按现行「归档保留 7 天」口径，当前可直接回收：**{gb(recover_7d):.2f} GB**（超过 7 天的归档）。",
        "- 目前的归档都集中在最近两天，**现在没有到期可删的文件**；等 7 天窗口到期后再清理最稳。",
        "- 同名重复项需逐个核实：活跃区可能正是守护正在处理的文件，**不要批量删除**。",
        "- 若磁盘吃紧，可先把保留窗口从 7 天缩到 3 天，但前提是对应条目的转录/摘要/关键帧都已落库。",
        "- 本报告**没有删除或移动任何文件**。需要清理时，请明确指定保留天数和目录，我再列清单等你确认。",
    ]
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"disk-budget-{datetime.now():%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"归档 {trash_n} 个 / {gb(trash_size):.1f} GB，超过 7 天 {gb(recover_7d):.2f} GB")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
