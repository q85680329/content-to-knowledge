#!/usr/bin/env python
"""K5：为核心收藏条目生成「深度卡片」（一句话观点 / 可操作步骤 / 适用边界）。

设计约束（R294）：
- **只读生产库**：不写 summaries/items，不改四态、不升 POLICY_VERSION。
  产物落 `config/state/depth_cards.json`（uid → 卡片），删文件重跑即回滚。
- **只取有有效口播的 core/keep**：排除非 ASR 跳过、suspect、无可核验正文。
- **数字防幻觉**：卡片里出现的阿拉伯数字必须能在口播原文或摘要里找到，
  否则整条丢弃（宁可少出，不编造参数）。
- 复用本地 qwen3.5:9b（think:false、keep_alive:0），默认 dry-run 只出统计；
  --apply 才原子写盘。

用法：
    python scripts/build_depth_cards.py --limit 30 --apply
    python scripts/build_depth_cards.py --limit 300 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.llm_json import parse_llm_json  # noqa: E402
from core.store import in_volume_where  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "config" / "state" / "depth_cards.json"
HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
MODEL = "qwen3.5:9b"

SYSTEM = (
    "你是知识库编辑。只依据用户给出的口播原文与摘要，输出严格 JSON，"
    "不要任何解释、不要 Markdown 围栏。字段："
    '{"view":"一句话观点（≤60字，必须原文有依据）",'
    '"steps":["可直接照做的操作步骤或速查参数，最多4条，每条≤50字"],'
    '"boundary":"适用边界、前提或反例（≤60字）"}。'
    "原文没有的信息一律留空字符串或空数组；不要臆测数字、型号、价格。"
)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def call_qwen(prompt: str, timeout: int = 120) -> str:
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "think": False,
        "keep_alive": 0,
        "options": {"temperature": 0.2, "num_predict": 600, "num_ctx": 8192},
    }
    req = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("message") or {}).get("content", "") or ""


def _clean_str(v, limit: int) -> str:
    s = str(v or "").strip()
    return s[:limit] if s else ""


def validate_card(card: dict, source: str) -> dict | None:
    """校验结构 + 数字防幻觉（数字必须出现在原文/摘要）。"""
    if not isinstance(card, dict):
        return None
    view = _clean_str(card.get("view"), 80)
    boundary = _clean_str(card.get("boundary"), 80)
    steps = card.get("steps")
    if not isinstance(steps, list):
        steps = []
    steps = [_clean_str(s, 60) for s in steps[:4] if _clean_str(s, 60)]
    if not (view or steps or boundary):
        return None
    src_nums = set(_NUM_RE.findall(source))
    for text in (view, boundary, *steps):
        if any(n not in src_nums for n in _NUM_RE.findall(text)):
            return None     # 出现原文未提及的数字 → 疑似编造，整条丢弃
    return {"view": view, "steps": steps, "boundary": boundary}


def select_rows(conn: sqlite3.Connection, limit: int) -> list[dict]:
    sql = (
        "select i.uid, i.title, i.seq, s.summary, s.points, t.text "
        "from items i "
        "join summaries s on s.uid = i.uid "
        "join transcripts t on t.uid = i.uid "
        f"where {in_volume_where('i')} "
        "  and i.decision_layer='core' and i.decision_status='keep' "
        "  and s.status='ok' and coalesce(s.needs_rewrite,0)=0 "
        "  and t.status='ok' and t.chars > 200 "
        "  and coalesce(t.halluc_status,'') in ('','clean') "
        "  and coalesce(t.halluc_note,'') not like '%跳过幻觉检测%' "
        "order by i.seq desc"
    )
    if limit > 0:
        sql += f" limit {int(limit)}"
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(sql)]


def build_prompt(row: dict) -> tuple[str, str]:
    text = (row.get("text") or "")[:2600]
    summary = (row.get("summary") or "")[:300]
    points = (row.get("points") or "")[:400].replace("|", "；")
    source = f"{text}\n{summary}\n{points}"
    prompt = (
        f"标题：{(row.get('title') or '')[:120]}\n"
        f"摘要：{summary}\n"
        f"要点：{points}\n"
        f"口播原文：\n{text}\n\n"
        "请输出 JSON：view / steps / boundary。"
    )
    return prompt, source


def main() -> int:
    global MODEL
    ap = argparse.ArgumentParser(description="K5 深度卡片生成（只读生产库）")
    ap.add_argument("--limit", type=int, default=30, help="最多处理条数（0=全量）")
    ap.add_argument("--apply", action="store_true", help="原子写 depth_cards.json")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--force", action="store_true", help="忽略已有卡片重跑")
    args = ap.parse_args()

    MODEL = args.model
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = select_rows(conn, args.limit)
    conn.close()

    existing: dict = {}
    if OUT.exists() and not args.force:
        try:
            existing = json.loads(OUT.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    todo = [r for r in rows if args.force or r["uid"] not in existing]
    print(f"候选 {len(rows)} 条，已有卡片 {len(existing)} 条，待生成 {len(todo)} 条")
    if not todo:
        return 0

    ok = invalid = err = 0
    started = time.time()
    for i, row in enumerate(todo, 1):
        prompt, source = build_prompt(row)
        try:
            raw = call_qwen(prompt)
            parsed = parse_llm_json(raw)
            card = validate_card(parsed, source)
        except Exception as exc:  # noqa: BLE001  单条失败不中断整批
            err += 1
            print(f"  [{i}/{len(todo)}] ERR {row['uid']}: {type(exc).__name__}")
            continue
        if card:
            existing[row["uid"]] = card
            ok += 1
        else:
            invalid += 1
        if i % 10 == 0 or i == len(todo):
            print(f"  [{i}/{len(todo)}] 通过 {ok} / 拒收 {invalid} / 异常 {err} "
                  f"｜{time.time() - started:.0f}s")

    if args.apply:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT.with_suffix(".json.tmp")
        payload = {"generated_at": datetime.now().isoformat(timespec="seconds"),
                   "model": MODEL, "cards": existing}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, OUT)
        print(f"已写入 {OUT}（{len(existing)} 条）")
    else:
        print("dry-run：未写盘。确认样例后加 --apply。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
