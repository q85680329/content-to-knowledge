#!/usr/bin/env python
"""把某个分类下的 L0 单条摘要，合成一份 L1 主题综述。

为什么需要这一层：3,335 条里 84% 的作者只出现一次，按作者建索引没有意义。
但当同一个结论被十个不同作者重复时，那就是真知识。L1 做的就是找这种交叉验证。

分两段推理，避免长分类撑爆上下文：
  条目 ≤ 80  → 一次合成
  条目 > 80  → 先按批提取要点，再合并成综述

输出 ima-export/07-综述-<分类>.md，文件名固定，便于 ima 端 REPLACE 覆盖。

用法
----
  python scripts/build_review.py --stats
  python scripts/build_review.py --bucket AI与编程
  python scripts/build_review.py --all
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.llm_json import parse_llm_json  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"

SYSTEM = "你是知识库编辑。你只依据给定的摘要做归纳，不补充外部信息，不编造。只输出 JSON。"

DETAIL = """下面是用户收藏的 {count} 条视频摘要，都属于「{bucket}」领域。

{blocks}

请归纳后输出 JSON：
{{"overview":"这个领域用户到底在关注什么，3到5句话，要具体不要空话","themes":[{{"name":"主题名","count":涉及条数,"insight":"这个主题下的核心共识，一到两句"}}],"consensus":["被多条内容反复印证的核心结论，最多5条"],"conflicts":["不同作者说法不一致的地方，没有就给空数组"],"path":["如果要系统学这个领域，按顺序该看什么，最多5步"],"top":[{{"title":"最值得看的条目标题（必须是上面出现过的）","why":"一句话理由"}}]}}

要求：
- 全文用第二人称「你」直接对收藏者说话，禁止出现「用户」「该领域用户」「作者认为」这类第三人称
- overview 必须指出具体方向，不要写「内容丰富多样」这类废话
- consensus 只写确实被多条重复的观点，一条只出现一次的不算共识
- top 给 5 到 8 条，标题必须原样引用
- conflicts 如果确实没有分歧，给空数组，不要硬编"""

MERGE = """下面是「{bucket}」领域，分 {parts} 批归纳出的阶段结论。

{blocks}

请合并成一份完整综述，输出 JSON：
{{"overview":"这个领域用户到底在关注什么，3到5句话","themes":[{{"name":"主题名","count":涉及条数,"insight":"核心共识"}}],"consensus":["被多批反复印证的核心结论，最多6条"],"conflicts":["分歧点，没有就空数组"],"path":["学习顺序，最多5步"],"top":[{{"title":"最值得看的条目","why":"理由"}}]}}"""


def log(msg: str) -> None:
    print(msg, flush=True)


def call_ollama(host: str, model: str, prompt: str, timeout: int = 600) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "options": {"temperature": 0.3, "num_predict": 2000, "num_ctx": 16384},
    }
    request = urllib.request.Request(
        f"{host}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    return (data.get("message") or {}).get("content", "") or ""


def parse_json(raw: str) -> dict | None:
    try:
        result = parse_llm_json(raw)
    except Exception:  # noqa: BLE001
        return None
    return result if isinstance(result, dict) else None


def load_rows(conn: sqlite3.Connection, bucket: str) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            """
            select s.summary, s.points, s.value, s.tags, i.title, i.author, i.source_url
            from summaries s join items i on i.uid = s.uid
            where s.status = 'ok' and i.bucket = ?
            order by i.title
            """,
            (bucket,),
        ).fetchall()
    ]


def render_block(rows: list[dict]) -> str:
    lines = []
    for index, row in enumerate(rows, 1):
        points = row["points"].replace("|", "；") if row["points"] else ""
        tags = row["tags"].replace("|", "、") if row["tags"] else ""
        line = f"{index}. 《{row['title'][:60]}》 作者：{row['author']}\n   概括：{row['summary']}"
        if points:
            line += f"\n   要点：{points[:260]}"
        if tags:
            line += f"\n   标签：{tags}"
        lines.append(line)
    return "\n".join(lines)


def sample_rows(rows: list[dict], limit: int) -> list[dict]:
    """超长分类按标签热度分层抽样，尽量保留覆盖面。"""
    if len(rows) <= limit:
        return rows
    weight = Counter()
    for row in rows:
        for tag in (row["tags"] or "").split("|"):
            if tag:
                weight[tag] += 1

    def score(row: dict) -> float:
        tags = [t for t in (row["tags"] or "").split("|") if t]
        return sum(weight[t] for t in tags) / max(len(tags), 1)

    ranked = sorted(rows, key=score)
    step = len(ranked) / limit
    return [ranked[int(i * step)] for i in range(limit)]


def build_review(rows: list[dict], bucket: str, host: str, model: str, batch: int) -> dict | None:
    if len(rows) <= batch:
        prompt = DETAIL.format(count=len(rows), bucket=bucket, blocks=render_block(rows))
        return parse_json(call_ollama(host, model, prompt))

    partials: list[dict] = []
    for start in range(0, len(rows), batch):
        chunk = rows[start : start + batch]
        log(f"    批次 {start // batch + 1}/{(len(rows) + batch - 1) // batch}（{len(chunk)} 条）")
        prompt = DETAIL.format(count=len(chunk), bucket=bucket, blocks=render_block(chunk))
        parsed = parse_json(call_ollama(host, model, prompt))
        if parsed:
            partials.append(parsed)
    if not partials:
        return None

    blocks = "\n\n".join(
        f"【第 {i} 批】\n概览：{p.get('overview', '')}\n"
        + "共识：" + "；".join(str(x) for x in (p.get("consensus") or []))
        + "\n主题：" + "；".join(
            f"{t.get('name', '')}（{t.get('insight', '')}）"
            for t in (p.get("themes") or []) if isinstance(t, dict)
        )
        for i, p in enumerate(partials, 1)
    )
    return parse_json(call_ollama(host, model, MERGE.format(bucket=bucket, parts=len(partials), blocks=blocks)))


def render_markdown(data: dict, bucket: str, total: int, used: int) -> str:
    lines = [f"# {bucket}｜主题综述", ""]
    lines.append(f"> 依据 {used} 条已转录并生成摘要的收藏归纳" + (f"（该分类共 {total} 条）" if used < total else "") + "。")
    lines.append("> 内容全部来自视频口播转录，不含外部补充。")
    lines.append("")

    lines.append("## 这个领域我在关注什么")
    lines.append("")
    lines.append(str(data.get("overview") or "").strip())
    lines.append("")

    themes = [t for t in (data.get("themes") or []) if isinstance(t, dict)]
    if themes:
        lines.append("## 主题分布")
        lines.append("")
        lines.append("| 主题 | 条数 | 核心共识 |")
        lines.append("|---|---|---|")
        for theme in themes:
            lines.append(
                f"| {theme.get('name', '')} | {theme.get('count', '')} | {str(theme.get('insight', '')).replace('|', '／')} |"
            )
        lines.append("")

    consensus = data.get("consensus") or []
    if consensus:
        lines.append("## 被反复印证的结论")
        lines.append("")
        for item in consensus:
            lines.append(f"- {item}")
        lines.append("")

    conflicts = data.get("conflicts") or []
    if conflicts:
        lines.append("## 分歧点")
        lines.append("")
        for item in conflicts:
            lines.append(f"- {item}")
        lines.append("")

    path = data.get("path") or []
    if path:
        lines.append("## 建议的学习顺序")
        lines.append("")
        for index, step in enumerate(path, 1):
            lines.append(f"{index}. {step}")
        lines.append("")

    top = [t for t in (data.get("top") or []) if isinstance(t, dict)]
    if top:
        lines.append("## 最值得先看")
        lines.append("")
        for item in top:
            lines.append(f"- **{item.get('title', '')}** — {item.get('why', '')}")
        lines.append("")

    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    counts = {
        row["bucket"]: row["c"]
        for row in conn.execute(
            """
            select i.bucket, count(*) as c
            from summaries s join items i on i.uid = s.uid
            where s.status = 'ok' group by i.bucket order by c desc
            """
        ).fetchall()
    }
    if args.stats or not (args.bucket or args.all):
        if not counts:
            log("还没有任何摘要，先跑 summarize_batch.py")
        for bucket, count in counts.items():
            log(f"  {bucket}: {count} 条摘要")
        conn.close()
        return 0 if counts else 1

    targets = list(counts) if args.all else [args.bucket]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for bucket in targets:
        rows = load_rows(conn, bucket)
        if not rows:
            log(f"{bucket}: 没有可用摘要，跳过")
            continue
        total = conn.execute(
            "select count(*) from items where bucket = ?", (bucket,)
        ).fetchone()[0]
        working = sample_rows(rows, args.max_items)
        log(f"{bucket}: 摘要 {len(rows)} 条，投入归纳 {len(working)} 条（分类共 {total} 条）")

        started = time.time()
        data = build_review(working, bucket, args.host, args.model, args.batch)
        if not data:
            log(f"{bucket}: 归纳失败，模型输出无法解析")
            continue

        markdown = render_markdown(data, bucket, total, len(working))
        path = OUT_DIR / f"07-综述-{bucket}.md"
        path.write_text(markdown, encoding="utf-8")
        log(f"{bucket}: 已写出 {path.name}（{len(markdown)} 字，{time.time() - started:.0f}s）")

    conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成 L1 主题综述")
    parser.add_argument("--bucket", default="")
    parser.add_argument("--all", action="store_true", help="为所有有摘要的分类各生成一份")
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--host", default="http://localhost:11434")
    parser.add_argument("--batch", type=int, default=40, help="分批归纳时每批条数")
    parser.add_argument("--max-items", type=int, default=80, help="单次投入归纳的最大条数")
    parser.add_argument("--stats", action="store_true")
    return parser


if __name__ == "__main__":
    raise SystemExit(run(build_parser().parse_args()))
