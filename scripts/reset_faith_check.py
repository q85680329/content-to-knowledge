#!/usr/bin/env python
"""重置忠实度检测状态，让修复后的口径重新判定存量数据。

背景（2026-12-04）
------------------
faithfulness_check.py 的校验口径原来有两个错：
1. 拿【原始 ASR】去校验【纠错后的摘要】——纠错改过的专名一律判成
   「原文没出现过」。实测 927 条 suspect 里 834 条属此类，纯误判。
2. 只取原文前 4000 字——摘要覆盖全文，校验只看前 4000 字，
   长文后半段必然「找不到依据」。

口径修好后，存量那批 suspect 需要重新判定，否则好内容一直被隔离在
待复核卷里，主卷白白少了近千条。

本脚本做的事：
1. 把所有 faith_status 置为 ''（待检），保留原 note 到 faith_note_history；
2. 由守护每轮全量重检（单轮上限 200，R322 起 `--rate 1`），逐步重新判定；
3. 提供 --reset-all 一次性全量重检（慢，但能立刻拿到准确结果）。

安全约束：
- 默认 dry-run；
- 写库前备份；
- 不删任何摘要内容，只重置质检状态。

用法：
  python scripts/reset_faith_check.py --dry-run      # 看影响面
  python scripts/reset_faith_check.py --apply        # 重置为待检
  python scripts/reset_faith_check.py --apply --reset-all  # 全量重检
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from core import store  # noqa: E402  进卷口径唯一来源（A17）

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
DB = ROOT / "config" / "state" / "catalog.sqlite3"
sys.stdout.reconfigure(encoding="utf-8")


def _backup_db(target: Path) -> None:
    """SQLite backup API 备份（Q81 WAL 安全：快照含 -wal 未合并数据）。"""
    src = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--reset-all", action="store_true",
                    help="重置后立即全量重检（每轮 200 条，耗时较长）")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    total = conn.execute(
        "select count(*) c from summaries where status='ok'"
    ).fetchone()["c"]
    by_status = {
        r["faith_status"] or "(空)": r["c"]
        for r in conn.execute(
            "select faith_status, count(*) c from summaries "
            "where status='ok' group by faith_status"
        )
    }
    # 修正后口径下的待检量
    pending_now = conn.execute(
        f"""
        select count(*) from summaries s
        join transcripts t on t.uid=s.uid and t.status='ok' and t.chars>0
        join items i on i.uid=s.uid
        where s.status='ok' and (s.faith_status='' or s.faith_status is null)
          and {store.in_volume_where('i')}
        """
    ).fetchone()[0]
    conn.close()

    print(f"摘要总数 {total} 条；当前 faith_status 分布：{by_status}")
    print(f"按修正后口径，真正待检 {pending_now} 条")
    print("将把全部 ok 摘要的 faith_status 置为待检（含把 suspect 放回队列），"
          "由守护每轮全量重检（单轮上限 200）重新判定。")

    if not args.apply:
        print("\nDRY-RUN（未写库）。加 --apply 执行。")
        return 0

    backup = DB.with_suffix(f".sqlite3.bak-faith-{datetime.now():%H%M%S}")
    _backup_db(backup)
    print(f"已备份数据库 → {backup.name}")

    conn = sqlite3.connect(DB, timeout=60)
    # 先把旧 note 存进历史字段（若没有该列则跳过）
    cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
    if "faith_note_history" not in cols:
        conn.execute("alter table summaries add column faith_note_history text not null default ''")
    conn.execute(
        "update summaries set faith_note_history = coalesce(nullif(faith_note,''), faith_note_history), "
        "faith_note='', faith_status='' where status='ok'"
    )
    conn.commit()
    conn.close()
    print("已重置全部 ok 摘要的 faith_status 为待检。")

    if args.reset_all:
        print("\n开始全量重检（每轮 200 条，请耐心等待）…")
        rounds = 0
        while True:
            proc = subprocess.run(
                [str(PY), str(ROOT / "scripts" / "faithfulness_check.py"),
                 "--rate", "1", "--limit", "200"],
                cwd=str(ROOT), capture_output=True, timeout=1800,
            )
            rounds += 1
            out = (proc.stdout or b"").decode("utf-8", errors="ignore")
            # 终止串必须与 faithfulness_check.py 实际输出一致（旧终止串已废弃）。
            tail = [ln for ln in out.splitlines() if "没有待检查的摘要" in ln or "完成：" in ln]
            print(f"  第 {rounds} 轮：{tail[-1] if tail else out.strip().splitlines()[-1:]}")
            if "没有待检查的摘要" in out:
                break
            if rounds > 40:
                print("达到轮次上限，剩余部分留给守护继续抽检。")
                break
        print(f"全量重检完成，共 {rounds} 轮。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
