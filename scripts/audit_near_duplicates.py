#!/usr/bin/env python
"""近重复候选审计（只读）：用 bge-m3 向量找「内容高度相似」的进卷条目对。

对标 2026-12-10 开源对标报告 P2：同类项目用 MinHash-LSH 自动标候选对，
本项目此前只靠 bge 分类 + 人工裁定，没有去重候选机制。本脚本补上这一环，
但严格只读——不改库、不写缓存、不动判定口径，只出候选清单报告。

口径：
- 只采样进卷条目（store.in_volume_where，已排除 gone_at/asset 默认口径）；
- 文本 = 标题 + ok 摘要首段（摘要是现码产物，不引入新判断）；
- 向量 = ollama bge-m3 /api/embed（与 classify_bge 同模型，不装新依赖）；
- 候选 = 余弦相似度 >= 阈值（默认 0.88）的条目对，按相似度降序；
- 用 numpy 分块矩阵乘（2937 条 × 1024 维 ≈ 3M 浮点，秒级）。

用法：
  python scripts/audit_near_duplicates.py                  # 打印 Top 候选
  python scripts/audit_near_duplicates.py --threshold 0.90 --top 60
  python scripts/audit_near_duplicates.py --report output/near-dup-20261210.md
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

import numpy as np  # noqa: E402
from core import store  # noqa: E402

HOST = "http://127.0.0.1:11434"
MODEL = "bge-m3"
DB = ROOT / "config/state/catalog.sqlite3"


def embed(texts: list[str], batch: int = 64) -> np.ndarray:
    vecs = []
    for i in range(0, len(texts), batch):
        payload = json.dumps({"model": MODEL, "input": texts[i:i + batch]}).encode("utf-8")
        req = urllib.request.Request(
            f"{HOST}/api/embed", data=payload,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for v in data["embeddings"]:
            a = np.asarray(v, dtype=np.float32)
            vecs.append(a / (np.linalg.norm(a) + 1e-9))
    return np.stack(vecs)


def load_rows() -> list[dict]:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid, i.native_id, i.title, i.decision_layer, i.decision_status,"
        " (select s.summary from summaries s where s.uid=i.uid and s.status='ok') as summary"
        " from items i where " + store.in_volume_where("i", include_asset=True)
        + " order by i.uid"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--threshold", type=float, default=0.88)
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--report", default="")
    args = ap.parse_args()

    rows = load_rows()
    texts = []
    for r in rows:
        title = (r["title"] or "").strip()
        summary = (r["summary"] or "").strip().split("\n")[0][:200]
        texts.append((title + " " + summary).strip() or title or r["native_id"])
    print(f"进卷条目 {len(rows)} 条，生成 bge-m3 向量…", flush=True)
    mat = embed(texts, args.batch)
    print("向量完成，计算余弦相似度…", flush=True)

    pairs = []
    # 分块避免一次性 N×N 内存峰值
    CH = 256
    for start in range(0, len(rows), CH):
        block = mat[start:start + CH] @ mat.T
        for a in range(block.shape[0]):
            i = start + a
            hits = np.where(block[a] >= args.threshold)[0]
            for j in hits:
                if j <= i:
                    continue
                pairs.append((float(block[a, j]), int(i), int(j)))
    pairs.sort(reverse=True)
    print(f"相似度 >= {args.threshold} 的候选对 {len(pairs)} 组，展示 Top {args.top}：\n")
    lines = [
        f"# 近重复候选审计（{datetime.now():%Y-%m-%d %H:%M}）",
        "",
        f"- 只读审计：零写库、零改判定口径、零改层态。",
        f"- 进卷条目 {len(rows)} 条（含 asset，已排除 gone_at）；bge-m3 向量余弦。",
        f"- 阈值 {args.threshold}；候选对 {len(pairs)} 组，列 Top {args.top}。",
        "- **候选 ≠ 结论**：高相似可能是同主题不同内容（系列教程/同一热点），需人工看全文再定；本脚本不下任何删除/合并结论。",
        "",
    ]
    for rank, (sim, i, j) in enumerate(pairs[:args.top], 1):
        a, b = rows[i], rows[j]
        block = (
            f"{rank}. **{sim:.3f}**  \n"
            f"   - `{a['native_id']}` [{a['decision_layer']}/{a['decision_status']}] {a['title'][:80]}\n"
            f"   - `{b['native_id']}` [{b['decision_layer']}/{b['decision_status']}] {b['title'][:80]}")
        print(block)
        lines.append(block)
    report = Path(args.report) if args.report else None
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n报告已写入 {report}")


if __name__ == "__main__":
    main()
