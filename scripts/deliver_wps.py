#!/usr/bin/env python
"""WPS 笔记投递：复用 sync_to_ima 的上传/查重/记账，只把台账指到 ima-export/wps/。

与抖音卷完全隔离：同一知识库、独立文件夹、独立 .ima-state.json。
用法与 sync_to_ima.py 一致：
  python scripts/deliver_wps.py deliver --dry-run
  python scripts/deliver_wps.py deliver --folder 8x-WPS云盘 --limit 20
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sync_to_ima  # noqa: E402

# 把三个路径常量重定向到 WPS 专属目录
sync_to_ima.EXPORT_DIR = ROOT / "ima-export" / "wps"
sync_to_ima.STATE = sync_to_ima.EXPORT_DIR / ".ima-state.json"
sync_to_ima.MANIFEST = sync_to_ima.EXPORT_DIR / "manifest.json"

if __name__ == "__main__":
    raise SystemExit(sync_to_ima.main())
