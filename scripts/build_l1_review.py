#!/usr/bin/env python
"""L1 主题综述：把一个分类下的全部 L0 卡片聚合成一篇可读综述。

L0（单条卡片）回答"这条讲了什么"；L1 回答"这个主题下我收藏的整体讲了什么、
哪些工具被反复验证、值得往哪深入"。这是 step4 三层总结的第二层。

刻意保持的约束：
- 只聚合已有 L0 的内容，不用标题硬凑（94% 标题复述的教训）
- 工具榜程序化统计，不让模型数数（LLM 数不准）
- 单次模型调用只做"合并措辞"，不做事实判断

用法：
  python scripts/build_l1_review.py --bucket AI与编程 --dry-run   # 只看原料统计
  python scripts/build_l1_review.py --bucket AI与编程             # 生成综述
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"
OLLAMA = "http://127.0.0.1:11434"

# 单次聚合的字符上限。与 call_ollama 的 num_ctx=49152 严格对应：
# 中文 1.333 字/token（实测）→ 49152 token ≈ 65500 字，
# 减去 prompt 与 2000 token 输出余量后取 46000 字（保守）。
# 实测最大分类「AI与编程」45970 字，正卡在这个量级。
SINGLE_PASS_MAX_CHARS = 46000

PROMPT = """下面是同一主题下 {n} 条视频的一句话概括，按原顺序排列。

主题：{bucket}

请只依据这些概括输出一篇主题综述的正文（markdown，不要代码块、不要解释你做了什么）：

## 这个主题收藏了什么
两三句话概括整体内容构成，点名反复出现的具体方向。

## 精华要点
按"别人少说、这里反复被验证"的标准挑 8-12 条最有信息量的点，每条一行 `- ` 开头。

## 反复出现的工具与资源
只列概括里真实出现过的名字，一行一个，后面用半句话说明用途。没有就不写这一节。

## 建议深入的方向
2-3 条，说明为什么值得深入（依据是概括里反复出现但都没有展开讲的东西）。

各条概括：
{lines}"""


def call_ollama(prompt: str, timeout: int = 300) -> str:
    body = json.dumps(
        {
            "model": "qwen3.5:9b",
            "prompt": prompt,
            "stream": False,
            "think": False,
            # num_ctx 49152（48K）：
            # 单次路径上限 48000 字 ≈ 36000 token（中文 1.333 字/token 实测），
            # 原 32768 装不下——实测最大分类「AI与编程」45970 字 ≈ 34486 token，
            # 正好卡在边缘被静默截断，综述会漏内容却不报错。
            # qwen3.5 是混合注意力架构（32 层仅 8 层全注意力），
            # KV 成本 32 KB/token → 48K 窗口约 1.5 GB，12GB 卡上可接受。
            "options": {"temperature": 0.3, "num_predict": 2000, "num_ctx": 49152},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{OLLAMA}/api/generate", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (json.loads(resp.read()).get("response") or "").strip()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise SystemExit(f"Ollama 返回 {exc.code}：{detail}") from exc


def load_rows(conn: sqlite3.Connection, bucket: str) -> list[dict]:
    rows = conn.execute(
        """
        select s.summary, s.points, s.tools, s.tags, i.title
        from summaries s join items i on i.uid = s.uid
        where s.status = 'ok' and i.bucket = ?
        order by i.bucket
        """,
        (bucket,),
    ).fetchall()
    return [dict(r) for r in rows]


def tool_table(rows: list[dict]) -> list[tuple[str, int, str]]:
    """程序化统计工具榜：名字 → (提及条数, 最常见用途)。"""
    counter: Counter[str] = Counter()
    uses: dict[str, Counter] = {}
    for row in rows:
        try:
            tools = json.loads(row["tools"]) if row["tools"] else []
        except ValueError:
            continue
        seen_in_row: set[str] = set()
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = str(tool.get("name") or "").strip()
            if not name or name.lower() in seen_in_row:
                continue
            seen_in_row.add(name.lower())
            counter[name] += 1
            use = str(tool.get("use") or "").strip()
            if use:
                uses.setdefault(name.lower(), Counter())[use] += 1
    out = []
    for name, count in counter.most_common(15):
        top_use = uses.get(name.lower(), Counter()).most_common(1)
        out.append((name, count, top_use[0][0] if top_use else ""))
    return out


PARTIAL_PROMPT = """下面是主题「{bucket}」全部收藏的第 {chunk_no}/{chunk_total} 段概括（共 {n} 条）。

请只依据这些概括输出一段中间笔记（markdown，不要代码块、不要解释你做了什么），包含：

## 本段讲了什么
两三句话概括这一段的内容构成。

## 有信息量的要点
每条一行 `- ` 开头，挑本段里最有信息量的点（可多列，宁多勿漏）。

## 本段出现的工具与资源
只列概括里真实出现过的名字，一行一个 `名字：用途`。

各条概括：
{lines}"""

MERGE_PROMPT = """下面是主题「{bucket}」分 {parts} 段聚合出的中间笔记。请把它们合并成一篇连贯的最终综述正文（markdown，不要代码块、不要解释你做了什么）：

## 这个主题收藏了什么
两三句话概括整体内容构成，点名反复出现的具体方向。

## 精华要点
把各段笔记的要点去重合并，挑 8-12 条最有信息量的，每条一行 `- ` 开头。

## 反复出现的工具与资源
只列中间笔记里真实出现过的名字，一行一个，后面用半句话说明用途。

## 建议深入的方向
2-3 条，说明为什么值得深入。

各段中间笔记：
{bodies}"""


def _split_chunks(items: list[str], budget: int = 15000) -> list[str]:
    """按行边界切段，每段控制在 budget 字以内（留足 prompt+输出余量）。"""
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for i, summary in enumerate(items, 1):
        line = f"{i}. {summary}"
        if cur and cur_len + len(line) > budget:
            chunks.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(line)
        cur_len += len(line)
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _aggregate(bucket: str, items: list[str], total_len: int) -> str:
    # 单次路径的字符上限必须与 call_ollama 里的 num_ctx 对齐，不能各写一个魔法数。
    # num_ctx=49152，中文 1.333 字/token → 约 36000 token ≈ 48000 字；
    # 减去 prompt 与 2000 token 输出余量，安全上限取 46000 字。
    # （实测最大分类「AI与编程」45970 字，正卡在这个量级——阈值必须跟着
    #   num_ctx 走，否则综述被静默截断却看不出异常。）
    if total_len <= SINGLE_PASS_MAX_CHARS:
        prompt = PROMPT.format(n=len(items), bucket=bucket,
                               lines="\n".join(f"{i + 1}. {s}" for i, s in enumerate(items)))
        return call_ollama(prompt)

    # 分段聚合（map-reduce）：先各段出中间笔记，再合并成最终综述
    chunks = _split_chunks(items)
    print(f"概括超单次安全区，分 {len(chunks)} 段聚合……", flush=True)
    partials = []
    for no, chunk in enumerate(chunks, 1):
        began = time.time()
        partial = call_ollama(
            PARTIAL_PROMPT.format(bucket=bucket, chunk_no=no,
                                  chunk_total=len(chunks), n=len(items), lines=chunk)
        )
        print(f"  段 {no}/{len(chunks)}：返回 {len(partial)} 字，{time.time() - began:.0f}s",
              flush=True)
        partials.append(partial)
    merged_prompt = MERGE_PROMPT.format(
        bucket=bucket, parts=len(chunks),
        bodies="\n\n---\n\n".join(f"### 段 {i + 1}\n\n{p}" for i, p in enumerate(partials)),
    )
    began = time.time()
    final = call_ollama(merged_prompt)
    print(f"合并返回 {len(final)} 字，用时 {time.time() - began:.0f}s", flush=True)
    return final


def build(bucket: str, rows: list[dict], dry_run: bool) -> Path | None:
    items = [r["summary"] for r in rows if r["summary"]]
    total_len = sum(len(s) for s in items)
    print(f"原料：{len(rows)} 条 L0 卡片，{total_len} 字概括")

    tools = tool_table(rows)
    print("工具榜前 10：", [f"{n}×{c}" for n, c, _ in tools[:10]])

    if dry_run:
        return None

    print("调用模型合并综述……", flush=True)
    began = time.time()
    body = _aggregate(bucket, items, total_len)
    print(f"模型返回 {len(body)} 字，总用时 {time.time() - began:.0f}s")

    tool_lines = "\n".join(
        f"- **{name}**（{count} 条视频提到）{_use}" for name, count, _use in tools[:10]
    )
    header = (
        f"# 主题综述 · {bucket}\n\n"
        f"> 自动生成于 {time.strftime('%Y-%m-%d')}，基于 {len(rows)} 条已总结的收藏。\n"
        f"> 统计口径：工具榜按「被多少条视频提到」排序，同名不同写法未归并。\n\n"
    )
    tool_section = f"\n\n## 工具榜（程序化统计，与正文互为核对）\n\n{tool_lines}\n" if tools else ""
    footer = (
        "\n\n---\n\n*本综述由本地模型合并各条单卡而来，未引入收藏之外的信息；"
        "工具榜为程序化统计，可交叉验证正文的工具节。*\n"
    )
    path = OUT_DIR / f"L1-主题综述-{bucket}.md"
    path.write_text(header + body + tool_section + footer, encoding="utf-8")
    print(f"已写入 {path}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="L1 主题综述生成")
    parser.add_argument("--bucket", required=True, help="分类名，如 AI与编程")
    parser.add_argument("--dry-run", action="store_true", help="只看原料统计，不调模型")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = load_rows(conn, args.bucket)
    conn.close()
    if not rows:
        print(f"分类「{args.bucket}」还没有任何 L0 总结，先跑 summarize_batch.py")
        return 1
    build(args.bucket, rows, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
