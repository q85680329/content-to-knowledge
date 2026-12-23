#!/usr/bin/env python
"""K6：跨条目综合页（决策/对比/SOP），把分散笔记合成可直接用的成品页。

设计约束（R294）：
- 产物落 `10-知识库/00-导航/MOC/综合/<主题>.md`，type: synthesis，
  不碰生产库、不改四态、不改 POLICY_VERSION；删文件即回滚。
- 来源条目双链走 `core.vault_links.uid_to_no()` 实物索引，零悬空。
- 数字防幻觉：输出里出现的数字必须在来源材料中出现，否则整篇拒收。
- 默认 dry-run 只选条不调模型；--apply 才生成并写盘。

用法：
    python scripts/build_synthesis.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.llm_json import parse_llm_json  # noqa: E402
from core.store import in_volume_where  # noqa: E402
from core.vault_links import uid_to_no  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def vault_root() -> Path:
    """vault 根单一来源 = config.json -> inputs.vault（与 build_obsidian.resolve_vault 同口径）。

    R294 修复：曾误用 ROOT / "10-知识库" 写到项目根，导致综合页进不了 Obsidian。
    读不到配置时直接报错，不静默退回项目内目录。
    """
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env)
    cfg_path = ROOT / "config" / "config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"读不到 vault 配置 {cfg_path}：{exc}") from exc
    vault = (cfg.get("inputs") or {}).get("vault")
    if not vault:
        raise RuntimeError(f"{cfg_path} 里没有 inputs.vault —— vault 根目录无法确定")
    return Path(vault)


OUT_DIR = vault_root() / "10-知识库" / "00-导航" / "MOC" / "综合"
HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
MODEL = "qwen3.5:9b"

# (文件名, 标题, 匹配关键词, 最多取几条)
TOPICS = (
    ("AI做PPT路线对比", "AI 做 PPT 路线怎么选",
     ("PPT", "演示文稿", "幻灯片"), 12),
    ("AI编程工具对比", "AI 编程工具怎么选",
     ("Codex", "Claude Code", "Cursor", "Antigravity", "TRAE", "Vibe Coding"), 12),
    ("吉他乐理速查", "吉他与乐理速查",
     ("乐理", "和弦", "吉他", "扫弦"), 12),
    ("办公表格提效", "WPS / Excel 办公提效",
     ("WPS", "Excel", "表格", "报表", "台账"), 12),
)

SYSTEM = (
    "你是知识库编辑。只依据给出的多条收藏摘要与要点，输出严格 JSON，"
    "不要解释、不要 Markdown 围栏。字段："
    '{"conclusion":"一句话结论（≤80字）",'
    '"compare":[{"option":"方案名","fit":"适合什么","avoid":"不适合什么"}],'
    '"steps":["可照做的实操建议，最多4条，每条≤60字"]}。'
    "严禁编造原文没有的工具、数字或参数；没有把握的写「原文未提及」。"
)
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def call_qwen(prompt: str, timeout: int = 180) -> str:
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "think": False,
        "keep_alive": 0,
        "options": {"temperature": 0.2, "num_predict": 900, "num_ctx": 8192},
    }
    req = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("message") or {}).get("content", "") or ""


def pick_topic_rows(conn: sqlite3.Connection, kws: tuple[str, ...],
                    limit: int) -> list[dict]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid, i.title, i.seq, s.summary, s.points "
        "from items i join summaries s on s.uid = i.uid "
        f"where {in_volume_where('i')} "
        "  and i.decision_layer='core' and i.decision_status='keep' "
        "  and s.status='ok' and coalesce(s.needs_rewrite,0)=0 "
        "order by i.seq desc"
    ).fetchall()
    picked = []
    for r in rows:
        text = f"{r['title']} {r['summary']} {r['points']}"
        if any(k.lower() in text.lower() for k in kws):
            picked.append(dict(r))
            if len(picked) >= limit:
                break
    return picked


def validate(data: dict, source: str) -> dict | None:
    if not isinstance(data, dict):
        return None
    conclusion = str(data.get("conclusion") or "").strip()[:100]
    compare = data.get("compare")
    steps = data.get("steps")
    if not conclusion or not isinstance(compare, list) or not isinstance(steps, list):
        return None
    compare = [c for c in compare[:6]
               if isinstance(c, dict) and c.get("option")]
    steps = [str(s).strip()[:80] for s in steps[:4] if str(s or "").strip()]
    if not compare or not steps:
        return None
    src_nums = set(_NUM_RE.findall(source))
    all_text = conclusion + "".join(
        "".join(str(v) for v in c.values()) for c in compare) + "".join(steps)
    if any(n not in src_nums for n in _NUM_RE.findall(all_text)):
        return None
    return {"conclusion": conclusion, "compare": compare, "steps": steps}


def render(fname: str, title: str, rows: list[dict],
           alias_map: dict[str, str], data: dict) -> str:
    lines = [
        "---",
        f"title: {json.dumps(title + ' · 决策速查', ensure_ascii=False)}",
        "tags:",
        "  - MOC",
        "  - 综合",
        "type: synthesis",
        f"sources: {len(rows)}",
        "---",
        "",
        f"# {title} · 决策速查",
        "",
        f"> 由 {len(rows)} 条收藏笔记综合生成（模型归纳，来源见末尾，有出入以口播原文为准）。"
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "## 一句话结论",
        "",
        data["conclusion"],
        "",
        "## 路线对比",
        "",
        "| 方案 | 适合什么 | 不适合什么 |",
        "|---|---|---|",
    ]
    for c in data["compare"]:
        esc = lambda s: str(s or "—").replace("|", "｜").replace("\n", " ")
        lines.append(f"| {esc(c.get('option'))} | {esc(c.get('fit'))} | {esc(c.get('avoid'))} |")
    lines += ["", "## 实操建议", ""]
    lines += [f"- {s}" for s in data["steps"]]
    lines += ["", "## 来源条目（可回溯）", ""]
    for r in rows:
        no = alias_map.get(r["uid"])
        label = (r["title"] or "")[:46]
        lines.append(f"- [[{no}|{label}]]" if no else f"- {label}")
    lines += ["", "回到 [[首页]] · [[概念索引]] · [[工具对比矩阵]]", ""]
    return "\n".join(lines)


def main() -> int:
    global MODEL
    ap = argparse.ArgumentParser(description="K6 跨条目综合页（只读生产库）")
    ap.add_argument("--apply", action="store_true", help="调模型并写盘")
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args()

    MODEL = args.model
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    alias_map = uid_to_no()
    jobs = [(f, t, pick_topic_rows(conn, kws, n)) for f, t, kws, n in TOPICS]
    conn.close()
    for f, t, rows in jobs:
        print(f"{f}: 命中 {len(rows)} 条来源")
    if not args.apply:
        print("dry-run：未调模型、未写盘。加 --apply 生成综合页。")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ok = 0
    for fname, title, rows in jobs:
        if len(rows) < 3:
            print(f"  [skip] {fname} 来源不足 3 条")
            continue
        material = "\n".join(
            f"[{i}] {r['title'][:80]}｜{r['summary'][:180]}｜{r['points'][:200]}"
            for i, r in enumerate(rows, 1))
        prompt = f"主题：{title}\n\n来源材料：\n{material}\n\n请输出 JSON。"
        try:
            parsed = parse_llm_json(call_qwen(prompt))
            data = validate(parsed, material)
        except Exception as exc:  # noqa: BLE001
            print(f"  [ERR] {fname}: {type(exc).__name__}: {exc}")
            continue
        if not data:
            print(f"  [reject] {fname} 校验未通过（含未证数字或结构不全）")
            continue
        path = OUT_DIR / f"{fname}.md"
        path.write_text(render(fname, title, rows, alias_map, data), encoding="utf-8")
        ok += 1
        print(f"  ✓ {path.name}")
    print(f"生成综合页 {ok}/{len(jobs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
