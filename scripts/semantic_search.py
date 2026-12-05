#!/usr/bin/env python
"""语义检索：自然语言查收藏库，按向量余弦返回最相关的条目。

这是「知识库复利」的查询入口：不用猜标题关键词，直接问"怎么给视频配音"
"剪映卡点怎么做"就能命中讲这件事的条目——哪怕标题里一个字都不沾。

用法（必须用项目 venv）：
  .venv/Scripts/python.exe scripts/semantic_search.py --query "怎么给视频配音"
  .venv/Scripts/python.exe scripts/semantic_search.py --query "显卡选购" --top 15
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.embeddings import check_model, embed_texts  # noqa: E402

MAIN_DB = ROOT / "config" / "state" / "catalog.sqlite3"
VEC_DB = ROOT / "config" / "state" / "vector_index.sqlite3"


def main() -> int:
    parser = argparse.ArgumentParser(description="语义检索")
    parser.add_argument("--query", required=True, help="自然语言问题或关键词")
    parser.add_argument("--top", type=int, default=8)
    args = parser.parse_args()

    check_model()
    query = args.query.strip()
    if not query:
        parser.error("query 不能为空")

    vconn = sqlite3.connect(VEC_DB, timeout=30)
    vconn.row_factory = sqlite3.Row
    rows = vconn.execute(
        "select uid, native_id, vec, dim from vector_index"
    ).fetchall()
    vconn.close()
    if not rows:
        print("索引为空，先跑 build_vector_index.py")
        return 1

    dim = rows[0]["dim"]
    rows = [r for r in rows if r["dim"] == dim and len(r["vec"]) == dim * 4]
    qvec = np.asarray(embed_texts([query])[0], dtype=np.float32)
    qnorm = float(np.linalg.norm(qvec))
    if qnorm == 0:
        print("查询向量化失败（零向量）")
        return 1
    qvec = qvec / qnorm

    mat = np.stack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
    norms = np.linalg.norm(mat, axis=1)
    norms[norms == 0] = 1.0
    sims = (mat / norms[:, None]) @ qvec  # 归一化后点积 = 余弦（显式括号防误读）

    order = np.argsort(-sims)[: args.top]

    mconn = sqlite3.connect(MAIN_DB, timeout=30)
    mconn.row_factory = sqlite3.Row
    meta: dict[str, sqlite3.Row] = {}
    for r in mconn.execute(
        """
        select t.uid, i.title, coalesce(i.author, '') as author, t.chars,
               substr(coalesce(nullif(t.polished, ''), t.text), 1, 120) as preview
        from transcripts t join items i on i.uid = t.uid
        """
    ):
        meta[r["uid"]] = r
    mconn.close()

    print(f"「{query}」Top {args.top}（索引 {len(rows)} 条）：\n")
    for rank, idx in enumerate(order, 1):
        row = rows[int(idx)]
        m = meta.get(row["uid"])
        title = m["title"] if m else "?"
        author = m["author"] if m else ""
        chars = m["chars"] if m else 0
        preview = (m["preview"] if m else "").replace("\n", " ")
        print(f"{rank}. [{sims[idx]:.4f}] {title.strip()[:52]}（{author}，{chars} 字）")
        print(f"   {preview}…")
        print(f"   {row['uid']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
