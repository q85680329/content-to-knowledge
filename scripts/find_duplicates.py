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

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

MAIN_DB = ROOT / "config" / "state" / "catalog.sqlite3"
VEC_DB = ROOT / "config" / "state" / "vector_index.sqlite3"
OUT = ROOT / "ima-export" / "疑似重复清单.md"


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

    mat = np.stack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0  # 零向量（空文本占位）防除零
    mat = mat / norms
    sim = mat @ mat.T

    n = len(rows)
    pairs = []
    for i in range(n):
        for j in range(i + 1, n):
            if sim[i, j] >= args.threshold:
                pairs.append((float(sim[i, j]), i, j))
    pairs.sort(reverse=True)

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
