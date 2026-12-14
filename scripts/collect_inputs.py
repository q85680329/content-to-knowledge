# -*- coding: utf-8 -*-
"""一键收网：扫描本地仓库的全部输入源，生成清单并交给 ingest_sources 入库。

设计原则（R196）：
- 只读扫描：绝不移动、重命名或删除任何文件（F:\\本地仓库 是个人目录）。
- 默认 dry-run：先预览发现到的来源与条数，--apply 才真正入库。
- 幂等：重复扫描同一导出目录安全，已入库条目由 ingest_sources 的 uid 去重跳过。
- 只写两个东西：清单 JSON（config/state/collect-manifest-latest.json）+ 调用 ingest_sources。

发现的输入源（目录名固定约定，见 docs/multi-source-ingest.md）：
- 任意层级含 data.json 的目录      -> kind=wechat_fav（Moect 微信收藏导出）
- 00-输入/Obsidian收件箱/*.md      -> kind=obsidian
- 00-输入/报表                     -> kind=report
- 00-输入/图片                     -> kind=image
- 00-输入/WPS文档                  -> kind=wps
- 00-输入/网页链接/*.txt           -> kind=web（每行一个 URL，# 开头为注释）
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
REPORT_EXTS = {".xlsx", ".xls", ".csv"}
WPS_DIR_EXTS = {
    ".doc", ".docx", ".dot", ".wps", ".wpt", ".xls", ".xlsx", ".xlt", ".et", ".ett",
    ".ppt", ".pptx", ".pps", ".pot", ".dps", ".dpt", ".pdf", ".ofd", ".csv", ".tsv",
    ".txt", ".md",
}
INPUT_DIR_NAMES = {
    "obsidian": "Obsidian收件箱",
    "report": "报表",
    "image": "图片",
    "wps": "WPS文档",
}


def _find_moect_exports(repo_root: Path) -> list[Path]:
    """找含 data.json 的导出目录（仓库根一层 + 00-输入/微信收藏导出 下）。"""
    found: dict[str, Path] = {}
    candidates: list[Path] = []
    scan_roots = [repo_root, repo_root / "00-输入" / "微信收藏导出"]
    for base in scan_roots:
        if not base.is_dir():
            continue
        # 当前目录本身或其直接子目录里有 data.json 都算导出目录
        candidates.append(base)
        candidates.extend(p for p in base.iterdir() if p.is_dir())
    for d in candidates:
        if (d / "data.json").is_file():
            found[str(d.resolve())] = d
    return sorted(found.values(), key=lambda p: p.name)


def _has_relevant_file(d: Path, exts: set[str]) -> bool:
    return any(p.suffix.lower() in exts for p in d.rglob("*") if p.is_file())


def _find_web_links(repo_root: Path) -> list[dict]:
    """00-输入/网页链接/*.txt：每行一个 URL，展开成 web 条目。

    适配 wechat-favlink-exporter 等工具导出的纯链接清单：把 .txt 丢进目录
    即可在下次收网时逐条抓正文入库（正文补抓由 ingest_sources 自动完成）。
    """
    d = repo_root / "00-输入" / "网页链接"
    entries: list[dict] = []
    if not d.is_dir():
        return entries
    for f in sorted(d.glob("*.txt")):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            print(f"[跳过链接清单] {f.name}：{exc}")
            continue
        for line in lines:
            url = line.strip()
            if not url or url.startswith("#"):
                continue
            if not url.lower().startswith(("http://", "https://")):
                continue
            entries.append({"kind": "web", "target": url})
    return entries


def discover_inputs(repo_root: Path) -> list[dict]:
    """返回 ingest_sources 清单条目；空目录自动跳过。"""
    entries: list[dict] = []

    for d in _find_moect_exports(repo_root):
        entries.append({"kind": "wechat_fav", "target": str(d)})

    if not repo_root.is_dir():
        return entries

    for kind, dirname in INPUT_DIR_NAMES.items():
        d = repo_root / "00-输入" / dirname
        if not d.is_dir():
            continue
        if kind == "obsidian":
            if any(p.is_file() and p.suffix == ".md" for p in d.rglob("*.md")):
                entries.append({"kind": "obsidian", "target": str(d)})
        elif kind == "report":
            if _has_relevant_file(d, REPORT_EXTS):
                entries.append({"kind": "report", "target": str(d)})
        elif kind == "image":
            if _has_relevant_file(d, IMAGE_EXTS):
                entries.append({"kind": "image", "target": str(d)})
        elif kind == "wps":
            if _has_relevant_file(d, WPS_DIR_EXTS):
                entries.append({"kind": "wps", "target": str(d)})

    entries.extend(_find_web_links(repo_root))
    return entries


def main() -> int:
    ap = argparse.ArgumentParser(description="一键收网：扫描输入源并入库（默认 dry-run）")
    ap.add_argument("--repo-root", default=r"F:\本地仓库", help="本地仓库根目录")
    ap.add_argument("--db", default=str(ROOT / "config" / "state" / "catalog.sqlite3"))
    ap.add_argument("--note-dir", default=str(ROOT / "generic-kb"))
    ap.add_argument("--apply", action="store_true", help="真正入库（默认只 dry-run 预览）")
    ap.add_argument("--no-enrich", action="store_true", help="跳过公众号正文自动补抓")
    args = ap.parse_args()

    repo = Path(args.repo_root)
    if not repo.is_dir():
        print(f"[停止] 仓库根目录不存在：{repo}")
        return 2

    entries = discover_inputs(repo)
    if not entries:
        print(f"[完成] 未发现任何新输入源（{repo}）")
        return 0

    print(f"发现 {len(entries)} 个输入源：")
    for e in entries:
        print(f"  [{e['kind']:>10}] {e['target']}")

    manifest_path = ROOT / "config" / "state" / "collect-manifest-latest.json"
    manifest_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"清单已写：{manifest_path}")

    mode = "正式入库" if args.apply else "dry-run 预览"
    print(f"--- 调用 ingest_sources（{mode}）---")
    cmd = [sys.executable, str(ROOT / "scripts" / "ingest_sources.py"),
           str(manifest_path), "--db", args.db, "--note-dir", args.note_dir]
    if not args.apply:
        cmd.append("--dry-run")
    if args.no_enrich:
        cmd.append("--no-enrich")
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
