"""从知识库 Markdown 重建统一编目。

这里刻意做成「可全量重建」：编目删了不丢数据，因为 .md 才是真相源。
这样多平台接入时不必维护第二份账本，也不会出现两份记录互相矛盾。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterator

from . import gone, store

PLATFORM_BY_SOURCE = {
    "collection": "douyin",
    "like": "douyin",
    "import": "generic",
}

FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return str(json.loads(value))
        except ValueError:
            return value[1:-1]
    return value


def parse_frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER.match(text)
    if not match:
        return {}
    result: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        result[key.strip()] = _unquote(value)
    return result


def _tags_of(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(tag) for tag in parsed] if isinstance(parsed, list) else []


def transcript_length(text: str) -> int:
    """统计「### 转录」小节的正文字数；没有该小节就是 0。"""
    marker = "### 转录"
    start = text.find(marker)
    if start < 0:
        return 0
    body = text[start + len(marker):]
    for stop in ("\n### ", "\n## "):
        index = body.find(stop)
        if index >= 0:
            body = body[:index]
    return len(body.strip())


def load_buckets(rows_path: Path) -> dict[str, str]:
    if not rows_path.exists():
        return {}
    try:
        rows = json.loads(rows_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mapping: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        name = Path(str(row.get("file") or "")).name
        if name:
            mapping[name] = str(row.get("bucket") or "")
    return mapping


def iter_notes(knowledge_dir: Path) -> Iterator[dict[str, Any]]:
    buckets = load_buckets(knowledge_dir.parent / "scripts" / "rows.json")
    for path in sorted(knowledge_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta = parse_frontmatter(text)
        native_id = meta.get("aweme_id", "")
        if not native_id:
            continue
        source = meta.get("source", "collection")
        platform = PLATFORM_BY_SOURCE.get(source, "generic")
        yield {
            "uid": f"{platform}:{native_id}",
            "platform": platform,
            "native_id": native_id,
            "title": meta.get("title", ""),
            "author": meta.get("author", ""),
            "observed_at": meta.get("observed_at", ""),
            "source_url": meta.get("source_url", ""),
            "bucket": buckets.get(path.name, ""),
            "transcript_status": meta.get("transcript_status", "not_requested"),
            "transcript_len": transcript_length(text),
            "note_path": str(path),
            "source": source,
            "tags": _tags_of(meta.get("tags", "")),
            "media_kind": meta.get("media_kind", ""),
            "image_urls": meta.get("image_urls", ""),
            "ocr_text": meta.get("ocr_text", ""),
        }


def rebuild(db_path: Path, knowledge_dir: Path) -> dict[str, Any]:
    """全量重建编目。幂等：重复执行结果一致。"""
    seen: set[str] = set()
    count = 0
    with store.connect(db_path) as conn:
        for item in iter_notes(knowledge_dir):
            seen.add(item["uid"])
            store.upsert_item(conn, item)
            count += 1
        # 【Q68 2026-12-05】已从知识库消失的条目（作者删帖或人工清理）：
        # 原来**直接 delete** —— 连同摘要、转录、主题归属全部消失，不可恢复。
        # 但这个项目的前提是「收藏是资产」：用户取消收藏 ≠ 想要内容被销毁。
        # 改成打 gone_at 标记（保留记录），建卷时排除；用户加回收藏会自动恢复。
        stale = [
            row["uid"]
            for row in conn.execute("select uid from items")
            if row["uid"] not in seen
        ]
        if stale:
            for uid in stale:            # 逐条打标记（mark_gone 内部会 commit）
                gone.mark_gone(conn, uid)
    return {"indexed": count, "removed": len(stale)}
