#!/usr/bin/env python
"""Export douyin favorites into ima-uploadable markdown volumes.

Reads scripts/rows.json (produced by analyze_douyin.py) and emits chunked
markdown documents under ima-export/. Each volume is self-describing so that
ima can index it without external context.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROWS = ROOT / "scripts" / "rows.json"
KB_DIR = ROOT / "douyin-kb"
OUT_DIR = ROOT / "ima-export"

MAX_ENTRIES = 900
MAX_BYTES = 180_000

# Small buckets are merged so that ima keeps a handful of meaningful documents
# instead of dozens of near-empty ones.
GROUPS: list[tuple[str, list[str]]] = [
    ("AI与编程", ["AI与编程"]),
    ("音乐与乐器", ["音乐乐器"]),
    ("穿搭与数码", ["穿搭时尚", "数码硬件"]),
    ("设计与剪辑", ["设计与演示", "剪辑与拍摄", "知识与效率", "商业变现"]),
    ("生活与出行", ["家居好物", "旅行户外", "美食探店", "汽车用车", "健身健康"]),
    ("未归类", ["未归类"]),
]


def load_rows() -> list[dict]:
    with ROWS.open(encoding="utf-8") as fh:
        return json.load(fh)


def observed_map() -> dict[str, str]:
    """aweme_id -> observed_at, read cheaply from note frontmatter."""
    seen: dict[str, str] = {}
    pattern = re.compile(r"aweme_id:\s*\"([^\"]+)\".*?observed_at:\s*\"([^\"]+)\"", re.S)
    for path in KB_DIR.glob("*.md"):
        try:
            head = path.read_text(encoding="utf-8")[:600]
        except OSError:
            continue
        match = pattern.search(head)
        if match:
            seen[match.group(1)] = match.group(2)
    return seen


def aweme_id(row: dict) -> str:
    return Path(row["file"]).stem.replace("collection-", "")


def parse_tags(raw) -> list[str]:
    """rows.json stores tags either as JSON or as a Python list repr."""
    if isinstance(raw, (list, tuple)):
        return [str(t) for t in raw]
    if not raw:
        return []
    for loader in (json.loads, ast.literal_eval):
        try:
            value = loader(raw)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(value, (list, tuple)):
            return [str(t) for t in value]
    return []


def entry_block(index: int, row: dict) -> str:
    title = (row.get("title") or "").strip() or "(无标题)"
    desc = (row.get("desc") or "").strip()
    tag_list = parse_tags(row.get("tags"))
    if desc == title:
        desc = ""
    lines = [f"### {index:04d}｜{title}", f"- 作者：{row.get('author') or '未知'}｜分类：{row.get('bucket') or '未归类'}"]
    if tag_list:
        lines.append("- 标签：" + "、".join(str(t) for t in tag_list[:8]))
    if desc:
        lines.append("- 描述：" + desc.replace("\n", " ").strip())
    lines.append(f"- 原链接：https://www.douyin.com/video/{aweme_id(row)}")
    return "\n".join(lines)


def volume_header(name: str, part: int, total_parts: int, rows: list[dict], category_note: str) -> str:
    tag_counter: Counter[str] = Counter()
    author_counter: Counter[str] = Counter()
    for row in rows:
        author_counter[row.get("author") or "未知"] += 1
        for tag in parse_tags(row.get("tags")):
            tag_counter[tag] += 1
    top_tags = "、".join(tag for tag, _ in tag_counter.most_common(12)) or "（无标签）"
    top_authors = "、".join(f"{a}({c})" for a, c in author_counter.most_common(6))
    heading = name if total_parts == 1 else f"{name}（第 {part}/{total_parts} 卷）"
    return "\n".join(
        [
            f"# 抖音收藏知识库｜{heading}",
            "",
            f"> 来源：抖音收藏夹自动同步　分类：{category_note}　本卷条目：{len(rows)}",
            f"> 高频标签：{top_tags}",
            f"> 主要作者：{top_authors}",
            "",
            "本卷为收藏条目的结构化清单，包含标题、作者、分类、标签、描述与原视频链接。",
            "每条均来自用户本人抖音收藏夹，用于本地知识沉淀与检索。",
            "",
            "---",
            "",
        ]
    )


def chunk(rows: list[dict]) -> list[list[dict]]:
    chunks: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for row in rows:
        block = entry_block(len(current) + 1, row)
        length = len(block.encode("utf-8")) + 2
        if current and (len(current) >= MAX_ENTRIES or size + length > MAX_BYTES):
            chunks.append(current)
            current, size = [], 0
        current.append(row)
        size += length
    if current:
        chunks.append(current)
    return chunks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(OUT_DIR))
    args = parser.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = load_rows()
    by_bucket: dict[str, list[dict]] = {}
    for row in rows:
        by_bucket.setdefault(row.get("bucket") or "未归类", []).append(row)

    written: list[dict] = []
    for seq, (name, buckets) in enumerate(GROUPS, start=1):
        group_rows = [row for bucket in buckets for row in by_bucket.get(bucket, [])]
        if not group_rows:
            continue
        parts = chunk(group_rows)
        for part_index, part_rows in enumerate(parts, start=1):
            note = "、".join(buckets)
            body = [volume_header(name, part_index, len(parts), part_rows, note)]
            body.append("\n\n".join(entry_block(i, row) for i, row in enumerate(part_rows, start=1)))
            body.append("")
            text = "\n".join(body)
            filename = f"{seq:02d}-{name}" + (f"-{part_index}" if len(parts) > 1 else "") + ".md"
            path = out_dir / filename
            # Write bytes directly: text mode on Windows would turn \n into \r\n
            # and break the Content-Length the presigned upload URL was signed for.
            path.write_bytes(text.encode("utf-8"))
            written.append(
                {
                    "file": filename,
                    "entries": len(part_rows),
                    "bytes": len(text.encode("utf-8")),
                    "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                }
            )

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_rows": len(rows),
        "volumes": written,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"volumes": len(written), "entries": sum(v["entries"] for v in written), "detail": written}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
