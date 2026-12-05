#!/usr/bin/env python
"""生成"带正文样本卷"，用于在 ima 里验证检索与问答效果。

和 export_ima.py 的区别：那份只放目录（标题+作者+标签+链接），
这份把转录全文和智能总结一起写进去，用来回答"视频里到底讲了什么"。

输出文件名固定为 10-抖音-正文样本.md，不带条数或日期，
因为 ima 的更新只能靠同名 REPLACE 覆盖，名字一变就变成新文件。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "ima-export" / "10-抖音-正文样本.md"


def human_duration(seconds: float) -> str:
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} 秒"
    return f"{seconds // 60} 分 {seconds % 60} 秒"


def load_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        select i.uid, i.native_id, i.title, i.author, i.bucket, i.source_url,
               t.text, t.chars, t.duration, t.status as t_status,
               s.summary, s.points, s.value, s.tags, s.tools, s.status as s_status
        from transcripts t
        join items i on i.uid = t.uid
        left join summaries s on s.uid = t.uid and s.status = 'ok'
        where t.status = 'ok' and t.chars > 0
        order by (s.summary is not null) desc, i.bucket, t.chars desc
        """
    ).fetchall()
    return [dict(row) for row in rows]


def render_card(index: int, row: dict) -> list[str]:
    lines = [f"### {index:04d}｜{row['title']}", ""]
    meta = [f"作者：{row['author'] or '未知'}", f"分类：{row['bucket'] or '未分类'}"]
    if row.get("duration"):
        meta.append(f"时长：{human_duration(row['duration'])}")
    meta.append(f"转录：{row['chars']} 字")
    lines.append("- " + "　｜　".join(meta))
    if row.get("source_url"):
        lines.append(f"- 原链接：{row['source_url']}")

    if row.get("summary"):
        lines.append("")
        lines.append(f"**讲了什么**：{row['summary']}")
        points = [p for p in (row.get("points") or "").split("|") if p.strip()]
        if points:
            lines.append("")
            lines.append("**要点**：")
            for point in points:
                lines.append(f"- {point}")
        if row.get("value"):
            lines.append("")
            lines.append(f"**适合谁**：{row['value']}")
        if row.get("tools"):
            import json

            try:
                tools = json.loads(row["tools"])
            except (json.JSONDecodeError, TypeError):
                tools = []
            if tools:
                rendered = "、".join(
                    f"{t.get('name')}（{t.get('use')}）" if t.get("use") else str(t.get("name"))
                    for t in tools
                    if isinstance(t, dict)
                )
                if rendered:
                    lines.append(f"**提到的工具**：{rendered}")
        tags = [t for t in (row.get("tags") or "").split("|") if t.strip()]
        if tags:
            lines.append(f"**标签**：{'、'.join(tags)}")

    lines.append("")
    lines.append("**口播原文**：")
    lines.append("")
    lines.append(row["text"].strip())
    lines.append("")
    return lines


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = load_rows(conn)
    conn.close()

    if not rows:
        raise SystemExit("没有可用的转录，先跑 transcribe_batch.py")

    summarized = [r for r in rows if r.get("summary")]
    transcript_only = [r for r in rows if not r.get("summary")]
    total_chars = sum(r["chars"] for r in rows)

    lines = [
        "# 抖音收藏｜正文样本",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}　条数：{len(rows)}",
        f"> 其中 {len(summarized)} 条带智能总结，其余 {len(transcript_only)} 条只有口播原文。",
        f"> 全部内容来自本地 faster-whisper 转录（small 模型）+ 本地 qwen3.5:9b 总结，零成本。",
        "",
        "## 这份文件是什么",
        "",
        "前面上传的 01–06 卷只有标题、作者、标签和链接，能回答「我收藏了什么」，",
        "但回答不了「视频里讲了什么」。这份文件把口播原文写了进去，",
        "用来验证 ima 的知识问答能不能落到具体内容上。",
        "",
        "转录来自语音识别，可能没有标点、有同音错字，语义可用但不适合直接当文稿。",
        "",
        "## 目录",
        "",
    ]

    for index, row in enumerate(rows, 1):
        mark = "〔已总结〕" if row.get("summary") else ""
        lines.append(f"{index:04d}. {row['title'][:60]} {mark}")

    lines += ["", "---", "", f"## 一、带智能总结（{len(summarized)} 条）", ""]
    for index, row in enumerate(summarized, 1):
        lines += render_card(index, row)

    lines += ["---", "", f"## 二、仅有口播原文（{len(transcript_only)} 条）", ""]
    for index, row in enumerate(transcript_only, len(summarized) + 1):
        lines += render_card(index, row)

    payload = "\n".join(lines).rstrip() + "\n"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    # 必须用字节写入并保持 LF：Windows 文本模式会把 \n 换成 \r\n，
    # 导致文件实际字节数与 create_media 报的 file_size 不一致，COS 直接 403。
    OUT.write_bytes(payload.encode("utf-8"))

    print(f"已写入 {OUT}")
    print(f"条数 {len(rows)}（总结 {len(summarized)} / 仅转录 {len(transcript_only)}）")
    print(f"字数 {total_chars}，文件 {len(payload.encode('utf-8'))} 字节")
    return 0


if __name__ == "__main__":
    sys.exit(main())
