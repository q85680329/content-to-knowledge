#!/usr/bin/env python
"""读取人工标注的 CSV，计算分类客观准确率（只读）。

支持两种表：
1. 项目原有 `review/03-分类金标准标注.csv`：填「正确分类（请填）」，
   与「当前分类」逐字比较。
2. 新格式：填「是否认可」（是/否），不认可时填「人工分类」。

用法：
  python scripts/eval_gold.py review/03-分类金标准标注.csv

只输出报告，不修改数据库、不改分类。
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")
OUT_DIR = ROOT / "output"

YES = {"是", "y", "yes", "1", "对", "ok"}
NO = {"否", "n", "no", "0", "错"}


def norm(s: str) -> str:
    return (s or "").strip().lower()


def evaluate(rows: list[dict], fields: list[str]) -> tuple[list[dict], list[dict], str]:
    """返回 (已标条目, 不认可条目, 表格模式)。"""
    if "正确分类（请填）" in fields:
        answered = [r for r in rows if (r.get("正确分类（请填）") or "").strip()]
        for r in answered:
            r["_agree"] = norm(r["正确分类（请填）"]) == norm(r.get("当前分类") or "")
            r["_human"] = (r.get("正确分类（请填）") or "").strip()
        mode = "按正确分类逐字比较"
    else:
        answered = [r for r in rows if norm(r.get("是否认可") or "") in YES | NO]
        for r in answered:
            r["_agree"] = norm(r.get("是否认可") or "") in YES
            r["_human"] = (r.get("人工分类") or "").strip()
        mode = "按是否认可判断"
    return answered, [r for r in answered if not r["_agree"]], mode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", help="已填写的标注表路径")
    args = ap.parse_args()
    path = Path(args.csv)
    if not path.is_absolute():
        path = ROOT / path
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)

    answered, wrong, mode = evaluate(rows, fields)
    if not answered:
        print("标注表还没有填写，无法计算准确率。")
        return 1

    total = len(rows)
    agree = len(answered) - len(wrong)
    acc = agree / len(answered)
    by_bucket: dict[str, list[dict]] = defaultdict(list)
    for r in answered:
        by_bucket[r.get("当前分类") or "未归类"].append(r)

    lines = [
        "# 分类金标准验收结果",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 标注表：{path.name}",
        f"- 判定方式：{mode}",
        f"- 抽样 {total} 条，已标 {len(answered)} 条，认可 {agree} 条",
        f"- **客观准确率：{acc:.1%}**",
        "",
        "## 分类别准确率",
        "",
        "| 当前分类 | 已标 | 认可 | 准确率 |",
        "|---|---:|---:|---:|",
    ]
    for k, group in sorted(by_bucket.items(), key=lambda kv: -len(kv[1])):
        a = sum(1 for r in group if r["_agree"])
        lines.append(f"| {k} | {len(group)} | {a} | {a / len(group):.1%} |")

    lines += ["", "## 不认可明细", ""]
    if not wrong:
        lines.append("（无）")
    for r in wrong:
        lines += [
            f"- {r.get('标题', '')[:70]}",
            f"  - uid：`{r.get('uid', '')}`　原分类：{r.get('当前分类', '')}　"
            f"人工分类：{r['_human'] or '（未填）'}　备注：{r.get('备注') or '（无）'}",
        ]

    out = OUT_DIR / f"gold-eval-{datetime.now():%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已标 {len(answered)}/{total}，认可 {agree}，客观准确率 {acc:.1%}")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
