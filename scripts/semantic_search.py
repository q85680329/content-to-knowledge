"""语义检索：自然语言查收藏库，按向量余弦返回最相关的条目。

这是「知识库复利」的查询入口：不用猜标题关键词，直接问"怎么给视频配音"
"剪映卡点怎么做"就能命中讲这件事的条目——哪怕标题里一个字都不沾。

**Q45（2026-12-05）**：改用 sqlite-vec 做检索，不再需要 numpy。
此前这个脚本 `import numpy` 在默认 python 3.13 下直接崩（numpy 只装在
anaconda 环境里）→ 「建索引」和「查索引」必须用不同 python，
守护子进程用默认 python 就调不起来。现在两边都能用默认 python。

用法：
  python scripts/semantic_search.py --query "怎么给视频配音"
  python scripts/semantic_search.py --query "显卡选购" --top 15
  python scripts/semantic_search.py --query "..." --no-vec   # 退回全量扫描
"""

from __future__ import annotations

import argparse
import sqlite3
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core import vec_store  # noqa: E402  Q45：sqlite-vec 检索
from core.embeddings import check_model, embed_texts  # noqa: E402

MAIN_DB = ROOT / "config" / "state" / "catalog.sqlite3"
VEC_DB = ROOT / "config" / "state" / "vector_index.sqlite3"


def _search_fallback(rows: list[sqlite3.Row], qvec: list[float],
                     top: int) -> list[tuple[str, float]]:
    """没装 sqlite-vec 时的兜底：纯 python 算余弦。

    不用 numpy（Q45 的目的就是去掉这个依赖）。几千条 × 1024 维的
    点积在纯 python 下约 0.2 秒，够用。
    """
    import math
    qn = math.sqrt(sum(x * x for x in qvec)) or 1.0
    qn = [x / qn for x in qvec]
    scored: list[tuple[str, float]] = []
    for r in rows:
        if len(r["vec"]) != len(qvec) * 4:
            continue
        vals = list(struct.unpack(f"<{len(r['vec']) // 4}f", r["vec"]))
        dot = sum(a * b for a, b in zip(vals, qn))
        norm = math.sqrt(sum(x * x for x in vals)) or 1.0
        scored.append((r["uid"], dot / norm))
    scored.sort(key=lambda x: -x[1])
    return scored[:top]


def search_rows(query: str, top: int = 20) -> list[dict]:
    """语义检索，返回带元信息的命中列表（Q77：给控制台搜索框用）。

    与命令行版共用同一套 sqlite-vec 检索（core/vec_store），不重复实现。
    每条返回：标题、作者、相似度、编号、原文预览、uid。
    """
    query = (query or "").strip()
    if not query:
        return []
    if not VEC_DB.exists():
        return []
    vconn = sqlite3.connect(VEC_DB, timeout=30)
    vconn.row_factory = sqlite3.Row
    try:
        qvec = embed_texts([query])[0]
        hits: list[tuple[str, float]] = []
        try:
            vconn.enable_load_extension(True)
            import sqlite_vec
            sqlite_vec.load(vconn)
            vconn.enable_load_extension(False)
            vec_store.ensure_vec_table(vconn)
            vec_store.sync_vec_table(vconn)
            hits = vec_store.search(vconn, qvec, top)
        except Exception:      # noqa: BLE001
            rows = vconn.execute(
                "select uid, native_id, vec, dim from vector_index").fetchall()
            hits = _search_fallback(rows, qvec, top)
    finally:
        vconn.close()
    if not hits:
        return []

    mconn = sqlite3.connect(MAIN_DB, timeout=30)
    mconn.row_factory = sqlite3.Row
    meta: dict[str, sqlite3.Row] = {}
    for r in mconn.execute(
        """
        select t.uid, i.title, coalesce(i.author,'') as author, i.seq,
               coalesce(nullif(t.polished,''), t.text) as body,
               i.keep_status, i.media_kind
        from transcripts t join items i on i.uid = t.uid
        """
    ):
        meta[r["uid"]] = r
    mconn.close()

    out: list[dict] = []
    for uid, sim in hits:
        m = meta.get(uid)
        if m is None:
            continue
        body = (m["body"] or "").replace("\n", " ")
        out.append({
            "uid": uid,
            "title": (m["title"] or "").strip()[:120],
            "author": (m["author"] or "")[:30],
            "seq": m["seq"],
            "score": round(sim, 4),
            "preview": body[:160],
            "keep_status": m["keep_status"] or "",
            "media_kind": m["media_kind"] or "",
        })
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="语义检索")
    parser.add_argument("--query", required=True, help="自然语言问题或关键词")
    parser.add_argument("--top", type=int, default=8)
    parser.add_argument("--no-vec", action="store_true",
                        help="不用 sqlite-vec，退回纯 python 全量扫描")
    args = parser.parse_args()

    check_model()
    query = args.query.strip()
    if not query:
        parser.error("query 不能为空")

    if not VEC_DB.exists():
        print(f"向量索引不存在：{VEC_DB}\n先跑 build_vector_index.py")
        return 1

    vconn = sqlite3.connect(VEC_DB, timeout=30)
    vconn.row_factory = sqlite3.Row
    total = vconn.execute("select count(*) from vector_index").fetchone()[0]
    if not total:
        vconn.close()
        print("索引为空，先跑 build_vector_index.py")
        return 1

    qvec = embed_texts([query])[0]

    hits: list[tuple[str, float]] = []
    if not args.no_vec:
        try:
            vconn.enable_load_extension(True)
            import sqlite_vec
            sqlite_vec.load(vconn)
            vconn.enable_load_extension(False)
            vec_store.ensure_vec_table(vconn)
            added = vec_store.sync_vec_table(vconn)
            if added:
                print(f"（已把 {added} 条新向量同步进 sqlite-vec 索引）")
            hits = vec_store.search(vconn, qvec, args.top)
            if not hits:
                print("sqlite-vec 检索无命中")
        except Exception as exc:      # noqa: BLE001
            import traceback
            print(f"sqlite-vec 检索不可用：{exc}")
            traceback.print_exc()
            print("退回全量扫描")
            hits = []
    if not hits:
        rows = vconn.execute(
            "select uid, native_id, vec, dim from vector_index").fetchall()
        hits = _search_fallback(rows, qvec, args.top)
    vconn.close()

    if not hits:
        print("没有命中。检查索引是否与查询模型一致。")
        return 1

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

    print(f"「{query}」Top {args.top}（索引 {total} 条）：\n")
    for rank, (uid, sim) in enumerate(hits, 1):
        m = meta.get(uid)
        title = m["title"] if m else "?"
        author = m["author"] if m else ""
        chars = m["chars"] if m else 0
        preview = (m["preview"] if m else "").replace("\n", " ")
        print(f"{rank}. [{sim:.4f}] {title.strip()[:52]}（{author}，{chars} 字）")
        print(f"   {preview}…")
        print(f"   {uid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
