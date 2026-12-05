#!/usr/bin/env python
"""分类抽检：从已分类条目里分层抽样，人工核对领域归属。

为什么要单独一个工具
------------------
`build_kb.py` 报的 84% 是「机器判出了几个领域」的覆盖率，
不是「判对了多少」的准确率。两个数完全不是一回事：
判出领域的条目可以把领域全判错，覆盖率仍是 100%。

这个脚本只做一件事：按文件夹条数等比例抽 N 条，打印「标题 / 判给哪个夹 / 命中词」，
供人逐条打对错。命中词决定它为什么被分到这里，没有命中词却进了夹，
基本就是靠标题里的弱信号蒙的，这类要重点盯。

用法
----
  python scripts/audit_sample.py            # 默认抽 50 条
  python scripts/audit_sample.py -n 30       # 抽 30 条
  python scripts/audit_sample.py --seed 7    # 换一组样本
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")

import build_kb as kb  # noqa: E402
from plan_structure import DOMAIN_KEYS, classify  # noqa: E402


def quota(sizes: dict[str, int], total: int, n: int) -> dict[str, int]:
    """按条数比例分配名额，至少 1 条，避免小夹完全不被抽到。"""
    out = {}
    for name, size in sizes.items():
        out[name] = max(1, round(n * size / total))
    # 配额和超出时，从最大的夹里扣，保证总数准确
    while sum(out.values()) > n:
        biggest = max(out, key=lambda k: out[k])
        if out[biggest] <= 1:
            break
        out[biggest] -= 1
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", type=int, default=50, help="抽样条数")
    parser.add_argument("--seed", type=int, default=20261203, help="随机种子，换一组样本")
    args = parser.parse_args()

    rows = kb.load_rows()
    content = kb.load_content()
    for row in rows:
        kb.clean_row(row)
        row["_cls"] = classify(row)

    folders, _, _ = kb.plan(rows, content)
    rng = random.Random(args.seed)

    sizes = {f.name: f.count for f in folders}
    total = sum(sizes.values())
    quota_map = quota(sizes, total, args.n)

    print("=" * 78)
    print(f"分类抽检　{args.n} 条　seed={args.seed}")
    print("=" * 78)
    print(f"{'文件夹':<22}{'总数':>6}{'抽':>4}")
    for name, size in sizes.items():
        print(f"{name:<22}{size:>6}{quota_map.get(name, 0):>4}")
    print()

    for folder in folders:
        # entries 里每项是 (row, extra, rendered)，这里只要 row
        pool = [row for row, _extra in folder.entries]
        picked = rng.sample(pool, min(quota_map.get(folder.name, 0), len(pool)))
        if not picked:
            continue
        print(f"\n{'─' * 78}\n【{folder.name}】抽 {len(picked)} 条")
        for i, row in enumerate(picked, 1):
            cls = row["_cls"]
            domain = cls["domains"][0] if cls["domains"] else ""
            hits = [w for w in DOMAIN_KEYS.get(domain, ()) if w in (row["title"] or "")] or []
            hit_text = "、".join(hits[:4]) if hits else "（标题无命中词，靠标签/描述）"
            print(f"\n{i:02d}. {row['title'].strip()[:58]}")
            print(f"    判给：{folder.name}　判定领域：{kb.DOMAIN_CN.get(domain, domain)}")
            print(f"    命中：{hit_text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
