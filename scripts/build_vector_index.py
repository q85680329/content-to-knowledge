#!/usr/bin/env python
"""向量索引构建：把有正文的条目向量化存入独立 SQLite，供去重与语义检索用。

设计决定
--------
- **独立库文件** config/state/vector_index.sqlite3：索引是派生数据（主库数据
  变了重建即可），不碰主库 schema，也不和守护的写锁竞争。
- 文本优先用纠错版（polished），没有才用原始转录——检索和去重都该对干净文本。
- 增量：已入库的 uid 跳过；--refresh 全量重建。
- 只索引「进卷」且幻觉检测非 suspect 的条目——与 build_kb
  隔离卷口径一致。whisper 幻觉句（如"请不吝点赞订阅…"）会在几十条纯音乐
  视频里重复出现，进索引会同时污染语义检索和去重报告（实测 33 条组）。

用法（Q45 2026-12-05：已去掉 numpy 依赖，默认 python 即可跑）：
  .venv/Scripts/python.exe scripts/build_vector_index.py [--limit 20] [--refresh]
"""
from __future__ import annotations

import argparse
import sqlite3
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.embeddings import DIM, MODEL, check_model, embed_texts  # noqa: E402
from core import store  # noqa: E402  进卷口径唯一来源（A17）

MAIN_DB = ROOT / "config" / "state" / "catalog.sqlite3"
VEC_DB = ROOT / "config" / "state" / "vector_index.sqlite3"

SCHEMA = """
create table if not exists vector_index (
    uid text primary key,
    native_id text not null,
    dim integer not null,
    model text not null,
    vec blob not null,
    updated_at text not null
)
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="向量索引构建")
    parser.add_argument("--limit", type=int, default=0, help="本批最多索引多少条（0=全部）")
    parser.add_argument("--refresh", action="store_true", help="清空重建")
    args = parser.parse_args()

    check_model()
    vconn = sqlite3.connect(VEC_DB, timeout=30)
    vconn.execute(SCHEMA)
    if args.refresh:
        vconn.execute("delete from vector_index")
        vconn.commit()

    # 口径对齐清理：主库被判 suspect（幻觉/数字漂移）或已 drop（重复处置/
    # 价值过滤）的条目移出索引。每次构建先清一遍——守护后台改判后索引自动跟上。
    # 只清 suspect 不清 drop 是踩过的坑：drop 后条目仍在去重报告里阴魂不散。
    mconn = sqlite3.connect(MAIN_DB, timeout=30)
    mconn.row_factory = sqlite3.Row
    suspects = {r["uid"] for r in mconn.execute(
        "select t.uid from transcripts t join items i on i.uid = t.uid"
        " where t.halluc_status = 'suspect'"
        " or coalesce(i.keep_status, '') = 'drop'"
    )}
    gone = vconn.executemany(
        "delete from vector_index where uid = ?",
        [(u,) for u in suspects],
    ).rowcount
    if gone:
        vconn.commit()
        print(f"口径清理：移出 suspect 条目 {gone} 条")

    done = {r[0] for r in vconn.execute("select uid from vector_index")}

    rows = mconn.execute(
        f"""
        select t.uid, t.native_id,
               coalesce(nullif(t.polished, ''), t.text) as body
        from transcripts t join items i on i.uid = t.uid
        where t.status = 'ok' and t.chars > 0
          and {store.in_volume_where('i')}
          and coalesce(t.halluc_status, '') != 'suspect'
        order by t.uid
        """
    ).fetchall()
    mconn.close()

    todo = [r for r in rows if r["uid"] not in done]
    if args.limit:
        todo = todo[: args.limit]
    print(f"正文 {len(rows)} 条，已索引 {len(done)} 条，本次待索引 {len(todo)} 条")

    started = time.time()
    batch_n = 8  # 只控制落库节奏（每 8 条 commit 一次）；embedding 逐条发送（见 core/embeddings.py）
    ok = 0
    for start in range(0, len(todo), batch_n):
        chunk = todo[start:start + batch_n]
        texts = [(r["body"] or "").strip() for r in chunk]
        vecs = embed_texts(texts)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        vconn.executemany(
            "insert or replace into vector_index values (?,?,?,?,?,?)",
            [
                (r["uid"], r["native_id"], DIM, MODEL,
                 struct.pack(f"<{len(vec)}f", *vec), now)
                for r, vec in zip(chunk, vecs)
            ],
        )
        vconn.commit()
        ok += len(chunk)
        elapsed = time.time() - started
        print(f"  [{ok}/{len(todo)}] 累计 {elapsed:.0f}s（均 {elapsed / ok:.1f}s/条）",
              flush=True)

    total = vconn.execute("select count(*) from vector_index").fetchone()[0]
    vconn.close()
    print(f"\n完成：本次 +{ok}，索引总量 {total} 条")
    print("下一步：find_duplicates.py 查重复；semantic_search.py 语义检索")
    return 0


if __name__ == "__main__":
    sys.exit(main())
