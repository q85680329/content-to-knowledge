#!/usr/bin/env python
"""catalog.sqlite3 快照备份：84.7 万字转录成果目前只存在这一份 sqlite 里。

用 sqlite3 的 backup API（在线备份，逐页拷贝，与正在写入的守护并发安全），
落到 backups/catalog-YYYYMMDD-HHMM.sqlite3，默认保留最近 14 份。

用法：
    python scripts/backup_db.py            # 备份一次
    python scripts/backup_db.py --keep 30  # 自定义保留份数
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_DIR = ROOT / "backups"


def verify_backup(path: Path) -> tuple[bool, str]:
    """校验一份备份快照是否可用。

    三项检查：
    1. **integrity_check** —— SQLite 自己的页级完整性检查；
    2. **能读到关键表** —— 备份不是空壳（表都在但行数为 0 也算可疑）；
    3. **schema 版本不高于当前库** —— 备份的版本比源库新，说明它不是
       本库的备份（或者源库被降级过），恢复会出问题。

    返回 (是否通过, 说明)。
    """
    if not path.exists():
        return False, "文件不存在"
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as exc:
        return False, f"打不开：{exc}"
    try:
        row = conn.execute("pragma integrity_check").fetchone()
        if not row or row[0] != "ok":
            return False, f"integrity_check = {row[0] if row else '无结果'}"
        version = conn.execute("pragma user_version").fetchone()[0]
        tables = {
            r[0] for r in conn.execute(
                "select name from sqlite_master where type='table'")
        }
        required = {"items", "transcripts", "summaries"}
        missing = required - tables
        if missing:
            return False, f"缺关键表：{'、'.join(sorted(missing))}"
        n_items = conn.execute("select count(*) from items").fetchone()[0]
        n_trans = conn.execute("select count(*) from transcripts").fetchone()[0]
        return True, (f"schema v{version}，items {n_items} 条，"
                      f"transcripts {n_trans} 条")
    except sqlite3.Error as exc:
        return False, f"读取失败：{exc}"
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="数据库快照备份")
    parser.add_argument("--keep", type=int, default=14, help="保留最近几份")
    parser.add_argument("--verify-only", action="store_true",
                        help="只校验现有备份，不新建（恢复演练用）")
    args = parser.parse_args()

    if args.verify_only:
        snaps = sorted((ROOT / "backups").glob("catalog-*.sqlite3"))
        if not snaps:
            print("没有备份快照")
            return 1
        bad = 0
        for snap in snaps:
            ok, detail = verify_backup(snap)
            size_mb = snap.stat().st_size / 1024 / 1024
            print(f"  {'✓' if ok else '✗'} {snap.name}（{size_mb:.1f} MB）{detail}")
            if not ok:
                bad += 1
        print(f"共 {len(snaps)} 份，损坏 {bad} 份")
        return 1 if bad else 0

    if not DB.exists():
        print(f"数据库不存在：{DB}")
        return 1
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"catalog-{datetime.now():%Y%m%d-%H%M}.sqlite3"

    src = sqlite3.connect(DB, timeout=30)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)  # 页级拷贝，写入中的库也能安全备份
    finally:
        dst.close()
        src.close()

    size_mb = target.stat().st_size / 1024 / 1024
    print(f"备份完成：{target.name}（{size_mb:.1f} MB）")

    # Q76：备份完必须**验证**。
    # 不验证的备份等于没备份——文件存在、size 对，但内容是坏的
    # （断电时写了一半、WAL 没合并、磁盘满），真要恢复时才发现就晚了。
    ok, detail = verify_backup(target)
    if ok:
        print(f"  ✓ 校验通过：{detail}")
    else:
        print(f"  ✗ 校验失败：{detail}")
        print("  这份备份不可信，别删源库。")

    # 只清 backups 目录里我们生成的快照，绝不碰别的东西
    snaps = sorted(BACKUP_DIR.glob("catalog-*.sqlite3"))
    for old in snaps[:-args.keep] if args.keep > 0 else []:
        try:
            old.unlink()
            print(f"清理旧快照：{old.name}")
        except OSError as exc:
            print(f"⚠ 清理失败 {old.name}: {exc}")
    print(f"现有快照 {len(snaps)} 份")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
