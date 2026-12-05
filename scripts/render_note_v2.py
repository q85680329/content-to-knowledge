#!/usr/bin/env python
"""原型：把数据库里已有的转录/摘要/概念/关键帧渲染成可读的笔记版式。

只读数据库，不写库、不改原始笔记。用于评估新版式效果：
    python scripts/render_note_v2.py --native-id 7688565941885553920 --out output/sample-note-v2.md

设计原则：
1. 结论先行（summary 放第一屏）
2. 问题当钩子（questions 是现成的，比结论更吸引人读下去）
3. 要点限量（12 条压到 6 条，剩下的靠全文）
4. 概念做成表（term / 一句人话）
5. 关键帧 OCR 当"画面索引"，让人知道视频里有什么
6. 口播全文折叠，不占首屏
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"

TAG_RE = re.compile(r"#\S+")
NOISE = ("版本过低，升级后可展示全部信息", "版本过低,升级后可展示全部信息")


def clean_title(raw: str) -> str:
    text = TAG_RE.sub("", raw or "")
    for n in NOISE:
        text = text.replace(n, "")
    text = re.sub(r"\s+", " ", text).strip(" ｜|·-")
    return text or "（无标题）"


def bold_lead(sentence: str) -> str:
    """把一句话里最像结论的前半段加粗，让要点可扫读。"""
    parts = re.split(r"[，：。；]", sentence, maxsplit=1)
    head = parts[0].strip()
    if not head or len(head) > 24:
        return sentence
    if len(parts) == 1:
        return f"**{head}**"
    return f"**{head}**，{parts[1].strip()}"


def split_pipe(value: str | None, limit: int) -> list[str]:
    if not value:
        return []
    items = [x.strip() for x in str(value).split("|") if x.strip()]
    return items[:limit]


def concept_rows(value: str | None, limit: int = 6) -> list[tuple[str, str]]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []
    rows: list[tuple[str, str]] = []
    for item in data[:limit]:
        if isinstance(item, dict):
            term = str(item.get("term") or "").strip()
            definition = str(item.get("def") or "").strip()
            if term:
                rows.append((term, definition))
    return rows


def fmt_duration(seconds: float | int | None) -> str:
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    minutes = total // 60
    return f"{minutes} 分钟" if minutes else f"{total} 秒"


def cover_rel(native_id: str) -> str | None:
    path = ROOT / "media" / "covers" / f"{native_id}.jpg"
    return f"../media/covers/{native_id}.jpg" if path.exists() else None


def render(native_id: str) -> str:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        select i.native_id, i.title, i.author, i.source_url, i.cover_url,
               i.ocr_text, i.bucket,
               t.text as transcript, t.chars, t.duration,
               s.summary, s.points, s.concepts, s.questions, s.value, s.tags
        from items i
        left join transcripts t on t.uid = i.uid and t.status = 'ok'
        left join summaries s on s.uid = i.uid and s.status = 'ok'
        where i.native_id = ?
        limit 1
        """,
        (native_id,),
    ).fetchone()
    conn.close()
    if row is None:
        raise SystemExit(f"未找到条目 {native_id}")

    title = clean_title(row["title"])
    summary = (row["summary"] or "").strip()
    points = split_pipe(row["points"], 6)
    questions = split_pipe(row["questions"], 3)
    concepts = concept_rows(row["concepts"])
    tags = split_pipe(row["tags"], 6)
    duration = fmt_duration(row["duration"])
    cover = cover_rel(native_id)

    out: list[str] = []
    out.append("---")
    out.append(f'native_id: "{native_id}"')
    out.append(f'title: "{title}"')
    out.append(f'author: "{row["author"] or ""}"')
    out.append(f'source_url: "{row["source_url"] or ""}"')
    out.append(f'transcript_chars: {row["chars"] or 0}')
    out.append("---")
    out.append("")
    out.append(f"# {title}")
    out.append("")

    if cover:
        out.append(f"![封面]({cover})")
        out.append("")

    if summary:
        out.append(f"> **一句话结论**：{summary}")
        out.append("")

    meta = [x for x in [duration, f"来源：{row['author'] or '未知'}", row["bucket"] or ""] if x]
    if meta:
        out.append(" · ".join(meta))
        out.append("")

    if questions:
        out.append("## 带着这三个问题看")
        out.append("")
        for q in questions:
            out.append(f"- [ ] {q}")
        out.append("")

    if points:
        out.append("## 六个要点")
        out.append("")
        for index, point in enumerate(points, 1):
            out.append(f"{index}. {bold_lead(point)}")
        out.append("")
        total_points = len([x for x in str(row["points"] or "").split("|") if x.strip()])
        if total_points > len(points):
            out.append(f"*（原文共 {total_points} 条要点，其余在下方口播里）*")
            out.append("")

    if concepts:
        out.append("## 概念速查")
        out.append("")
        out.append("| 术语 | 一句人话 |")
        out.append("|---|---|")
        for term, definition in concepts:
            out.append(f"| **{term}** | {definition.replace('|', '／')} |")
        out.append("")

    ocr = (row["ocr_text"] or "").strip()
    if ocr:
        out.append("## 视频里出现了什么")
        out.append("")
        for line in ocr.splitlines()[:8]:
            clean = line.strip()
            if clean:
                out.append(f"> {clean}")
        out.append("")

    if row["value"]:
        out.append("## 适合谁")
        out.append("")
        out.append(str(row["value"]).strip())
        out.append("")

    transcript = (row["transcript"] or "").strip()
    if transcript:
        out.append(f"<details><summary>口播原文（{len(transcript)} 字，点开）</summary>")
        out.append("")
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", transcript) if p.strip()]
        if len(paragraphs) == 1:
            # 没有自然分段的长文，按句号切，避免一大坨
            sentences = re.split(r"(?<=[。！？])", transcript)
            paragraphs, buf = [], ""
            for sentence in sentences:
                buf += sentence
                if len(buf) >= 220:
                    paragraphs.append(buf.strip())
                    buf = ""
            if buf.strip():
                paragraphs.append(buf.strip())
        out.extend(paragraphs)
        out.append("")
        out.append("</details>")
        out.append("")

    if tags:
        out.append("---")
        out.append("标签：" + "、".join(tags))
        out.append("")

    if row["source_url"]:
        out.append(f"[原视频]({row['source_url']})")
        out.append("")

    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--native-id", required=True)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    text = render(args.native_id)
    if args.out:
        path = Path(args.out)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"已写入 {path}（{len(text)} 字）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
