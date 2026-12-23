#!/usr/bin/env python
"""R305 修订：99-附件 子目录中文化 + 全链路引用同步（幂等）。

映射（单一来源）：
  images     -> 图片存档
  wallpapers -> 手机壁纸
  avatars    -> 头像
  display    -> 展示图集

同步范围：
  1. 99-附件 下四个目录名
  2. 10-知识库 笔记正文 ![[images/...]] -> ![[图片存档/...]]
  3. 99-附件 资产卡 / 00-导航 Bases / 99-规则 文档里的 99-附件/<old>/ 与 inFolder
  4. 不动 image-manifest.json（其中无目录路径）、不动生产库

用法：
  python scripts/rename_attach_dirs_zh.py --dry-run
  python scripts/rename_attach_dirs_zh.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

VAULT = Path(r"F:/Obsidian仓库")
ATTACH = VAULT / "99-附件"
DIR_MAP = {
    "images": "图片存档",
    "wallpapers": "手机壁纸",
    "avatars": "头像",
    "display": "展示图集",
}
# 需要扫文本替换的目录（vault 内）
TEXT_ROOTS = (VAULT / "10-知识库", VAULT / "99-附件", VAULT / "01-随笔")
TEXT_EXTS = {".md", ".base"}


def planned_renames() -> list[tuple[Path, Path]]:
    return [(ATTACH / old, ATTACH / zh) for old, zh in DIR_MAP.items()]


def replace_text(text: str) -> str:
    # 1) 笔记插图短链 ![[images/xxx]]（Obsidian 按文件名解析，目录改名后须同步）
    text = text.replace("![[images/", "![[图片存档/")
    # 2) 全路径引用与 Bases inFolder
    for old, zh in DIR_MAP.items():
        text = text.replace(f"99-附件/{old}/", f"99-附件/{zh}/")
        text = text.replace(f'file.inFolder("99-附件/{old}")', f'file.inFolder("99-附件/{zh}")')
    return text


def scan() -> dict:
    renames = [(a, b) for a, b in planned_renames() if a.is_dir() and not b.exists()]
    done = [zh for _, zh in planned_renames() if (ATTACH / zh).is_dir()]
    files_changed = 0
    for root in TEXT_ROOTS:
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if p.suffix.lower() not in TEXT_EXTS or not p.is_file():
                continue
            t = p.read_text(encoding="utf-8", errors="replace")
            if replace_text(t) != t:
                files_changed += 1
    return {"renames": renames, "done": done, "files_changed": files_changed}


def apply() -> dict:
    info = scan()
    for a, b in info["renames"]:
        a.rename(b)
        print(f"目录：{a.name} -> {b.name}")
    changed = 0
    for root in TEXT_ROOTS:
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if p.suffix.lower() not in TEXT_EXTS or not p.is_file():
                continue
            t = p.read_text(encoding="utf-8", errors="replace")
            nt = replace_text(t)
            if nt != t:
                p.write_text(nt, encoding="utf-8")
                changed += 1
    info["files_changed"] = changed
    return info


def main() -> None:
    ap = argparse.ArgumentParser(description="99-附件 子目录中文化")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not (args.dry_run or args.apply):
        ap.error("请指定 --dry-run 或 --apply")

    info = apply() if args.apply else scan()
    print(f"待改目录：{len(info['renames'])} | 已中文目录：{info['done']} | 文本改动文件：{info['files_changed']}")
    for a, b in info["renames"]:
        print(f"  {a.name} -> {b.name}")


if __name__ == "__main__":
    main()
