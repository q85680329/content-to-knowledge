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


def main() -> int:
    parser = argparse.ArgumentParser(description="数据库快照备份")
    parser.add_argument("--keep", type=int, default=14, help="保留最近几份")
    args = parser.parse_args()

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
