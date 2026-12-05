#!/usr/bin/env python
"""疑似重复检测：向量余弦找内容高度雷同的条目对，出报告供人工取舍。

为什么只报告不动数据
--------------------
收藏里「同一视频被反复搬运/同一主题讲 N 遍」很常见。重复条目灌进 ima
会让检索命中一堆雷同结果。但「重复」的取舍是人的决定——原版 vs 二剪、
系列课的第 2 讲 vs 第 3 讲都可能相似度很高，自动 drop 必误杀。
所以本脚本只出报告：相似度、标题、开头预览、UID 对，人工看完再定。

判定：归一化后 cos ≥ 阈值（默认 0.92，宁缺勿滥）。2 千条规模直接
矩阵乘法，秒级，不需要 faiss。

用法（必须用项目 venv）：
  .venv/Scripts/python.exe scripts/find_duplicates.py [--threshold 0.92]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

MAIN_DB = ROOT / "config" / "state" / "catalog.sqlite3"
VEC_DB = ROOT / "config" / "state" / "vector_index.sqlite3"
# 输出**不放** ima-export：那里只放要投递的卷，build_kb 的过期卷清理
# 会把不在 fresh 集合里的 .md 删掉（这份清单会被误删）。
OUT = ROOT / "docs" / "疑似重复清单.md"


def _similar_pairs(rows: list, threshold: float,
                   index_of: dict[str, int]) -> list[tuple[float, int, int]]:
    """找出余弦相似度 ≥ threshold 的条目对。

    优先用 sqlite-vec（快，SIMD）；没有 sqlite-vec 时退回纯 python
    （慢但能跑，几千条也就十几秒）。
    """
    n = len(rows)
    # sqlite-vec 路径
    try:
        import sqlite_vec
        from core import vec_store

        conn = vec_store.connect_vec_db(VEC_DB)
        vec_store.ensure_vec_table(conn)
        vec_store.sync_vec_table(conn)
        # 逐条查「与这条最像的 k 条」，再取每对的最大值——O(n·k) 而不是 O(n²)
        k = min(50, n)
        pairs: dict[tuple[int, int], float] = {}
        for i, r in enumerate(rows):
            blob = r["vec"]
            try:
                hits = conn.execute(
                    "select uid, distance from vec_items "
                    "where embedding match ? order by distance limit ?",
                    (blob, k),
                ).fetchall()
            except Exception:      # noqa: BLE001
                hits = []
            for h in hits:
                sim = 1.0 - float(h["distance"])
                if sim < threshold:
                    continue
                # 找到对方在 rows 里的下标
                j = index_of.get(h["uid"])
                if j is None or j <= i:
                    continue
                key = (i, j)
                if sim > pairs.get(key, 0.0):
                    pairs[key] = sim
        conn.close()
        out = [(v, i, j) for (i, j), v in pairs.items()]
        out.sort(reverse=True)
        return out
    except Exception as exc:      # noqa: BLE001
        print(f"sqlite-vec 不可用（{exc}），退回纯 python 计算")

    # 纯 python 兜底
    import math
    import struct

    vecs = []
    for r in rows:
        vals = list(struct.unpack(f"<{len(r['vec']) // 4}f", r["vec"]))
        norm = math.sqrt(sum(x * x for x in vals)) or 1.0
        vecs.append([x / norm for x in vals])

    pairs = []
    for i in range(n):
        vi = vecs[i]
        for j in range(i + 1, n):
            vj = vecs[j]
            # 余弦 = 点积（都已归一化）
            dot = 0.0
            for a, b in zip(vi, vj):
                dot += a * b
            if dot >= threshold:
                pairs.append((dot, i, j))
    pairs.sort(reverse=True)
    return pairs


def main() -> int:
    parser = argparse.ArgumentParser(description="疑似重复检测")
    parser.add_argument("--threshold", type=float, default=0.92)
    args = parser.parse_args()

    vconn = sqlite3.connect(VEC_DB, timeout=30)
    vconn.row_factory = sqlite3.Row
    rows = vconn.execute(
        "select uid, native_id, vec, model, dim from vector_index"
    ).fetchall()
    vconn.close()
    if len(rows) < 2:
        print("索引条目不足 2 条，先跑 build_vector_index.py")
        return 1

    dim = rows[0]["dim"]
    stale = [r for r in rows if r["dim"] != dim or len(r["vec"]) != dim * 4]
    if stale:
        print(f"⚠ {len(stale)} 条维度/字节数不一致（换了模型？），已跳过，建议 --refresh 重建")
    rows = [r for r in rows if r not in stale]

    titles: dict[str, tuple[str, str]] = {}
    mconn = sqlite3.connect(MAIN_DB, timeout=30)
    mconn.row_factory = sqlite3.Row
    for r in mconn.execute(
        "select t.uid, i.title, coalesce(i.author, '') as author from transcripts t"
        " join items i on i.uid = t.uid"
    ):
        titles[r["uid"]] = (r["title"] or "", r["author"])
    mconn.close()

    # 【Q45 2026-12-05】不用 numpy。
    #
    # 原来这里是 `mat @ mat.T`（n×n 全量矩阵，1852 条 = 340 万对），
    # numpy 一装就用矩阵乘；去掉 numpy 后纯 python 算 340 万次点积要几十秒。
    #
    # 现在用 sqlite-vec 算两两距离：它内部走 SIMD，且支持
    # `vec_each` + 距离函数，不用 numpy。
    n = len(rows)
    index_of = {r["uid"]: i for i, r in enumerate(rows)}
    pairs = _similar_pairs(rows, args.threshold, index_of)

    print(f"索引 {n} 条，阈值 {args.threshold}，疑似重复对 {len(pairs)} 个\n")
    lines = [
        "# 疑似重复清单",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。向量余弦 ≥ {args.threshold} 的条目对，"
        f"共 {len(pairs)} 对。**只是疑似**——系列课的不同讲、原版与二剪也会高相似，"
        "逐对过目后人工决定：重复的把不要的那条 keep_status 改 drop。",
        "",
    ]
    for score, i, j in pairs:
        a, b = rows[i], rows[j]
        ta, aa = titles.get(a["uid"], ("?", "?"))
        tb, ab = titles.get(b["uid"], ("?", "?"))
        print(f"{score:.4f}  {ta[:40]}  ↔  {tb[:40]}")
        lines += [
            f"## {score:.4f}",
            f"- **A**：{ta}（{aa}）　`{a['uid']}`",
            f"- **B**：{tb}（{ab}）　`{b['uid']}`",
            "",
        ]

    if pairs:
        OUT.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n清单已写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
