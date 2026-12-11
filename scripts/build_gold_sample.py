#!/usr/bin/env python
"""生成分类金标准标注表（只读）。

用途：从已摘要、未丢弃的条目里分层抽样 80 条，生成 CSV 供人工标注。
标注完成后用 scripts/eval_gold.py 计算客观准确率，替代"覆盖率 92%"这种
容易被误读成准确率的指标。

严格约束：只读数据库，不改分类、不写任何业务表。
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import sqlite3
import sys
from pathlib import Path
from core import store  # noqa: E402  进卷口径唯一来源（A17）

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

CATEGORIES = [
    "AI与编程", "音乐乐器", "穿搭时尚", "数码硬件", "设计与演示", "家居好物",
    "旅行户外", "美食探店", "汽车用车", "剪辑与拍摄", "健身健康", "知识与效率",
    "商业变现", "游戏", "体育竞技", "影视读书", "手工制作", "未归类",
]


def load_rows() -> list[dict]:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(f"""
        select i.uid, i.title, i.bucket, coalesce(s.summary, '') as summary
        from items i
        left join summaries s on s.uid = i.uid and s.status = 'ok'
        where {store.in_volume_where('i')}
          and coalesce(s.summary, '') != ''
        order by i.uid
    """)]
    conn.close()
    return rows


def quota(sizes: dict[str, int], n: int) -> dict[str, int]:
    """按类占比分配名额，大类用最大余数法，小类保底 1 条。"""
    total = sum(sizes.values())
    if total <= 0:
        return {}
    raw = {k: v * n / total for k, v in sizes.items()}
    out = {k: min(int(math.floor(v)), sizes[k]) for k, v in raw.items()}
    # 每个存在的类别至少 1 条，避免小类完全不被验收
    for k in sizes:
        out[k] = max(1, out[k])
    # 最大余数法补足到 n
    remain = n - sum(out.values())
    order = sorted(sizes, key=lambda k: (raw[k] - math.floor(raw[k]), sizes[k]), reverse=True)
    idx = 0
    while remain > 0 and order:
        k = order[idx % len(order)]
        if out[k] < sizes[k]:
            out[k] += 1
            remain -= 1
        idx += 1
        if idx > 10000:
            break
    # 超出时从超额最多的类里扣
    while sum(out.values()) > n:
        k = max(out, key=lambda x: out[x] - raw[x])
        if out[k] <= 1:
            out[k] = 0
        else:
            out[k] -= 1
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", "--sample", type=int, default=80, help="抽样条数，默认 80")
    ap.add_argument("--seed", type=int, default=20261204, help="随机种子")
    args = ap.parse_args()

    rows = load_rows()
    by_bucket: dict[str, list[dict]] = {}
    for r in rows:
        by_bucket.setdefault(r["bucket"] or "未归类", []).append(r)
    sizes = {k: len(v) for k, v in by_bucket.items()}
    qmap = quota(sizes, args.sample)
    rng = random.Random(args.seed)
    picked: list[dict] = []
    for bucket, pool in sorted(by_bucket.items()):
        got = rng.sample(pool, min(qmap.get(bucket, 0), len(pool)))
        for r in got:
            r = dict(r)
            r["sampled_bucket"] = bucket
            picked.append(r)
    rng.shuffle(picked)

    stamp = f"gold-sample-{args.sample}-{args.seed}"
    OUT_DIR.mkdir(exist_ok=True)
    csv_path = OUT_DIR / f"{stamp}.csv"
    md_path = OUT_DIR / f"{stamp}-说明.md"

    # utf-8-sig 让 Excel 直接打开不乱码
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "uid", "标题", "当前分类", "摘要（前200字）",
                    "是否认可", "人工分类", "备注"])
        for i, r in enumerate(picked, 1):
            w.writerow([i, r["uid"], (r["title"] or "")[:120], r["sampled_bucket"],
                        (r["summary"] or "")[:200].replace("\n", " "), "", "", ""])

    lines = [
        "# 分类金标准标注说明",
        "",
        f"- 抽样：{len(picked)} 条，seed={args.seed}，按当前分类分层",
        f"- 标注表：`{csv_path.name}`（Excel 可直接打开）",
        "- 填法：**是否认可** 填 `是` 或 `否`；若不认可，**人工分类** 填下面候选之一；备注可留空。",
        "- 候选分类：" + "、".join(CATEGORIES),
        "- 只改 CSV，不要改数据库。填完运行：",
        "",
        "```bash",
        f"python scripts/eval_gold.py {csv_path.name}",
        "```",
        "",
        "## 抽样分布",
        "",
        "| 当前分类 | 总体 | 抽样 |",
        "|---|---:|---:|",
    ]
    for k in sorted(sizes, key=lambda x: -sizes[x]):
        lines.append(f"| {k} | {sizes[k]} | {qmap.get(k, 0)} |")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"抽样 {len(picked)} 条（总池 {len(rows)}）")
    print(f"标注表：{csv_path}")
    print(f"说明：{md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
