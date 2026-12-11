#!/usr/bin/env python
"""生成分类金标准标注表（只读）。

用途：从已摘要、未丢弃的条目里分层抽样 80 条，生成 CSV 供人工标注。
标注完成后用 scripts/eval_gold.py 计算客观准确率，替代"覆盖率 92%"这种
容易被误读成准确率的指标。

口径（2026-12-11 修正）：
  * 旧版用 items.bucket（采集期快照，35 种历史值）当「当前分类」+ 候选，
    但项目铁律是归卷看 classify_item() 的 domains[0]→DOMAIN_GROUP（10 卷）。
    两套值域对不上，标出来的准确率是"分类器 vs 过期快照"，不是 vs 人工真相。
  * 现码分类只存在 build_kb 构建时内存，未落库；标注工具只读库无法复现
    生产同款分类（依赖 desc/tags/media_kind/native_id 多字段）。
  * 因此改为**盲标**：表里不显示「当前分类」，标注者只看标题+摘要填
    「正确分类」；评测时用生产同款参数现码重算比对（见 eval_gold.py）。
    候选分类取 DOMAIN_GROUP 值域单源，不再硬编码历史 bucket 列表。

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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # 直接 python scripts/xxx.py 时保证 core/ 可导入
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402  进卷口径唯一来源（A17）
from scripts.plan_structure import DOMAIN_GROUP  # noqa: E402  现码卷名单源

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

# 候选项 = 现码归卷值域（10 卷），不再用历史 bucket 值（35 种，含已废弃名）
CATEGORIES = sorted(set(DOMAIN_GROUP.values()))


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
        # 盲标：不显示「当前分类」（历史 bucket 是过期快照，会带偏标注）。
        # 只给标题+摘要，让标注者独立判断这条该进哪个卷。
        w.writerow(["序号", "uid", "标题", "摘要（前200字）",
                    "正确分类（请填）", "备注"])
        for i, r in enumerate(picked, 1):
            w.writerow([i, r["uid"], (r["title"] or "")[:120],
                        (r["summary"] or "")[:200].replace("\n", " "), "", ""])

    lines = [
        "# 分类金标准标注说明",
        "",
        f"- 抽样：{len(picked)} 条，seed={args.seed}，按当前 bucket 分层（**分层仅为覆盖度，不作标注依据**）",
        f"- 标注表：`{csv_path.name}`（Excel 可直接打开）",
        "- **盲标**：表里刻意不显示机器当前分类（历史 bucket 是采集期快照，会带偏判断）。",
        "  你只看标题+摘要，独立判断这条内容该进哪个卷。",
        "- 填法：**正确分类（请填）** 填下面候选之一；拿不准就填最接近的，备注可写理由。",
        "- 候选分类（= 现码 10 卷，DOMAIN_GROUP 值域单源）：" + "、".join(CATEGORIES),
        "- 验收：填完运行评测脚本，用生产同款参数现码重算 10 卷，与你的答案比对：",
        "",
        "```bash",
        f"python scripts/eval_gold.py {csv_path.name}",
        "```",
        "",
        "- 只改 CSV，不要改数据库。评测脚本只读、不改分类。",
        "",
        "## 抽样分布（仅说明覆盖面，非标注依据）",
        "",
        "| 分层 bucket | 总体 | 抽样 |",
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
