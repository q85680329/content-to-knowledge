"""Q45（2026-12-05）：sqlite-vec 向量检索。

**为什么换**：此前 `semantic_search.py` 用 numpy 做全量余弦——
`import numpy` 在默认 python 3.13 下直接崩（numpy 只装在 anaconda 环境里），
所以「建索引」和「查索引」两个脚本**必须用不同 python**，这在自动化里
是硬伤（守护子进程用默认 python，查询就调不起来）。

sqlite-vec 把向量存成 `vec0` 虚拟表，检索用 `MATCH ... ORDER BY distance`，
**内部走 SIMD，不需要 numpy**。于是建库与查询都能用默认 python。

**不用 sqlite-vec 时的等价实现**：`vec_distance_cosine()` 就是
`1 - 余弦`，与原来 numpy 的 `归一化后点积` 完全等价。
"""

from __future__ import annotations

import sqlite3
import struct
from pathlib import Path
from typing import Any

# 与 build_vector_index.py 的 MODEL 保持一致
MODEL = "bge-m3"
DIM = 1024


def connect_vec_db(path: Path, *, load_extension: bool = True) -> sqlite3.Connection:
    """打开向量库并加载 sqlite-vec 扩展。"""
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    if load_extension:
        try:
            import sqlite_vec
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except Exception as exc:      # noqa: BLE001
            conn.close()
            raise RuntimeError(
                f"加载 sqlite-vec 失败：{exc}\n"
                f"  安装：python -m pip install sqlite-vec"
            ) from exc
    return conn


def pack_vec(vec: list[float]) -> bytes:
    """float 列表 → little-endian float32 bytes（不用 numpy）。"""
    return struct.pack(f"<{len(vec)}f", *vec)


def ensure_vec_table(conn: sqlite3.Connection) -> None:
    """确保 vec0 虚拟表存在，并把已有向量灌进去。

    向量来源是老的 `vector_index` 表（uid/native_id/dim/model/vec/updated_at），
    那是 build_vector_index.py 一直在写的地方——**不换写入端**，只加一层
    索引表。这样 sqlite-vec 装不上时还能退回老的全量扫描方式。
    """
    conn.execute(
        """
        create virtual table if not exists vec_items using vec0(
            uid text primary key,
            embedding float[1024] distance_metric=cosine
        )
        """
    )
    n = conn.execute("select count(*) from vec_items").fetchone()[0]
    if n:
        return
    rows = conn.execute(
        "select uid, dim, vec from vector_index where dim=?", (DIM,)
    ).fetchall()
    if not rows:
        return
    conn.executemany(
        "insert into vec_items (uid, embedding) values (?, ?)",
        [(r["uid"], r["vec"]) for r in rows if len(r["vec"]) == DIM * 4],
    )
    conn.commit()


def sync_vec_table(conn: sqlite3.Connection) -> int:
    """把 vector_index 里新增的向量同步进 vec_items。"""
    have = {r[0] for r in conn.execute("select uid from vec_items")}
    rows = conn.execute(
        "select uid, dim, vec from vector_index where dim=?", (DIM,)
    ).fetchall()
    new = [(r["uid"], r["vec"]) for r in rows
           if r["uid"] not in have and len(r["vec"]) == DIM * 4]
    if new:
        conn.executemany(
            "insert into vec_items (uid, embedding) values (?, ?)", new)
        conn.commit()
    return len(new)


def search(conn: sqlite3.Connection, qvec: list[float], top: int = 8,
           uid_filter: set[str] | None = None) -> list[tuple[str, float]]:
    """按余弦相似度检索。返回 [(uid, 相似度)]，按相似度倒序。

    `distance_metric=cosine` 下 vec_distance_cosine 返回的是
    `1 - 余弦`，所以相似度 = 1 - distance。

    sqlite-vec 的 `k = ?` 必须在 **LIMIT 之前**用字面量或绑定参数，
    但这个版本的扩展把 `k` 当作查询参数处理，实测 `k = ?` 会报
    "Incorrect number of bindings"——所以这里用 LIMIT 拿更多再自己截断。
    """
    blob = pack_vec(qvec)
    rows = conn.execute(
        "select v.uid as uid, v.distance as distance from vec_items v "
        "where v.embedding match ? order by v.distance limit ?",
        (blob, max(top * 4, top)),
    ).fetchall()
    out = [(r["uid"], 1.0 - float(r["distance"])) for r in rows]
    if uid_filter is not None:
        out = [x for x in out if x[0] in uid_filter]
    return out[:top]
