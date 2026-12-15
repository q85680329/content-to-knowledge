#!/usr/bin/env python
"""R214 内容级 lint：同概念跨条目矛盾/过时结论检测（LLM 批任务）。

Karpathy Lint 三件套之三（孤立笔记已由 scan_vault_issues R214 维度覆盖）。
数据源 = summaries.concepts 的结构化 def：同一概念在不同条目里的定义由
不同时间、不同视频产出，天然可能互相矛盾或过时（如「2024 年 X 是最佳
实践」 vs 「2026 年 X 已淘汰」）。概念归并复用 R211 的 aggregate_concepts
（别名表/大小写归并同口径）。

规模实测：1036 概念组中 86 组 ≥2 条（250 条 def），按组调用 LLM 86 次，
本地 Ollama 可行。借守护空档跑，不占实时摘要通道。

用法：
  python scripts/detect_concept_conflicts.py --dry-run   # 只列分组统计
  python scripts/detect_concept_conflicts.py             # 跑 LLM 出报告
  python scripts/detect_concept_conflicts.py --limit 5   # 调试前 5 组

输出：output/R214-概念矛盾检测-<日期>.md（一次性交付物，状态回写台账）
LLM 输出解析失败不静默跳过（R212 精神）——失败组进报告「未判定」节。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sqlite3

from build_obsidian import CONCEPT_ALIASES, concept_key  # noqa: E402
from summarize_batch import call_ollama, parse_json  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

SYSTEM = (
    "你是知识库质检员。给你同一个概念在不同笔记里的多条定义（来自不同时间、"
    "不同视频）。找出相互矛盾的定义（对同一事实说法冲突）与过时结论"
    "（带时间标记的旧结论已被新结论取代）。只报告确凿的问题，"
    "措辞差异、详略差异、角度不同不算矛盾。输出 JSON。"
)

PROMPT_TMPL = """概念「{term}」在 {n} 条笔记里的定义如下：

{defs}

请判断是否存在：
1. contradiction：定义之间事实冲突（同一问题给出互斥的答案）
2. outdated：带时间性的旧结论已被新结论取代（依据条目时间）

只报告确凿问题。输出 JSON：
{{"contradictions": [{{"uids": ["..."], "type": "contradiction 或 outdated", "reason": "一句话说明"}}], "clean": true/false}}
没有问题就输出 {{"contradictions": [], "clean": true}}"""


def group_hits(hits: list[dict]) -> dict[str, list[dict]]:
    """按概念归并(与 R211 同口径:别名表 + 大小写),保留 def/uid/时间关联。

    不用 aggregate_concepts——它的 entries 只存 {uid,no,domain,title},
    def 存进 a["defs"] 后与 uid 解耦,矛盾判定需要逐条 def→uid 映射。
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    display: dict[str, str] = {}
    for h in hits:
        raw = (h.get("term") or "").strip()
        if not raw or not h.get("def"):
            continue
        disp = CONCEPT_ALIASES.get(raw, raw)
        key = concept_key(disp)
        display.setdefault(key, disp)
        groups[key].append({**h, "term": disp})
    return groups, display


def load_hits(db: Path) -> list[dict]:
    """库内概念命中 → 带时间/标题的 def 命中清单。"""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select s.uid, s.concepts, i.title, i.first_seen from summaries s"
        " join items i on i.uid=s.uid"
        " where s.concepts is not null and s.concepts != ''"
        " and s.needs_rewrite=0").fetchall()
    conn.close()
    hits: list[dict] = []
    for r in rows:
        try:
            cs = json.loads(r["concepts"])
        except (TypeError, ValueError):
            continue
        if not isinstance(cs, list):
            continue
        for c in cs:
            if isinstance(c, dict) and c.get("term") and c.get("def"):
                hits.append({
                    "term": c["term"].strip(),
                    "def": str(c["def"]).strip(),
                    "uid": r["uid"],
                    "no": "", "domain": "",
                    "title": r["title"] or "",
                    "first_seen": r["first_seen"] or "",
                })
    return hits


def fmt_defs(entries: list[dict]) -> str:
    lines = []
    for e in entries:
        at = (e.get("first_seen") or "?")[:10]
        lines.append(f"- [{at}] ({e['uid']}) {e['title'][:30]}：{e['def']}")
    return "\n".join(lines)


def judge_group(host: str, model: str, term: str,
                entries: list[dict]) -> dict | None:
    """一组概念 def → LLM 判定结果。解析失败返回 None（不静默吞掉）。"""
    prompt = PROMPT_TMPL.format(
        term=term, n=len(entries), defs=fmt_defs(entries))
    raw = call_ollama(host, model, prompt, timeout=420,
                      num_predict=1200, task="r214-conflict")
    parsed = parse_json(raw)
    if not isinstance(parsed, dict):
        return None
    return parsed


def _self_retracted(res: dict, c: dict) -> bool:
    """自我推翻检测：模型在 reason 里自己下了「不构成矛盾」结论却仍列入。

    实测 qwen3.5 出现两次（三音/五音、City Pop），reason 含推翻措辞或
    整组 clean=true 但仍报条目 → 降级弱信号，不与确凿问题混排。
    """
    reason = str(c.get("reason") or "")
    marks = ("不构成确凿", "无实质冲突", "无确凿事实冲突", "不存在事实冲突",
             "clean: true", "并不互斥")
    return bool(res.get("clean")) or any(m in reason for m in marks)


def render_report(results: list[dict], failed: list[str],
                  n_groups: int, n_defs: int) -> Path:
    today = date.today().isoformat()
    solid, weak = [], []
    for r in results:
        for c in r["result"].get("contradictions") or []:
            (weak if _self_retracted(r["result"], c) else solid).append((r, c))
    lines = [
        f"# R214 概念矛盾检测报告（{today}）", "",
        f"- 扫描范围：{n_groups} 个多来源概念组（共 {n_defs} 条定义）",
        f"- 确凿问题 {len(solid)} 处｜弱信号 {len(weak)} 处（模型自我推翻，"
        f"人工复核可忽略）｜未判定 {len(failed)} 组",
        "", "## 确凿问题", "",
    ]
    n_issue = 0
    for r, c in solid:
        n_issue += 1
        uids = "、".join(c.get("uids") or [])
        lines += [f"### {n_issue}. {r['term']}（{c.get('type', '?')}）",
                  "", f"- 涉及条目：{uids}", f"- 问题：{c.get('reason', '')}", ""]
    if not n_issue:
        lines += ["（无确凿矛盾）", ""]
    if weak:
        lines += ["## 弱信号（模型自我推翻，通常可忽略）", ""]
        for r, c in weak:
            lines += [f"- {r['term']}：{c.get('reason', '')[:120]}…"]
        lines += [""]
    if failed:
        lines += ["## 未判定（LLM 输出解析失败，可重跑）", ""]
        lines += [f"- {x}" for x in failed] + [""]
    lines += ["---", "",
              "处置建议：矛盾条目人工核对原文后修 def 或加核对提示；"
              "过时结论在旧条目 frontmatter 加 status 标记。"
              "本报告为一次性交付物，状态变化回写台账 §十七 R214。"]
    out = OUT_DIR / f"R214-概念矛盾检测-{today}.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--model", default="qwen3.5:9b")
    ap.add_argument("--limit", type=int, default=0,
                    help="只跑前 N 组（调试），0=全部")
    ap.add_argument("--dry-run", action="store_true",
                    help="只列分组统计，不调 LLM")
    args = ap.parse_args()

    hits = load_hits(Path(args.db))
    groups, display = group_hits(hits)
    groups = {k: v for k, v in groups.items() if len(v) >= 2}
    total_defs = sum(len(v) for v in groups.values())
    print(f"概念命中 {len(hits)} 条 → 归并 {len(display)} 组，"
          f"可对比（≥2 条）{len(groups)} 组 / {total_defs} 条 def")
    if args.dry_run:
        for k, v in sorted(groups.items(), key=lambda x: -len(x[1])):
            print(f"  {len(v):3d} 条  {v[0]['term']}")
        print("[dry-run] 未调 LLM")
        return 0

    items = sorted(groups.items(), key=lambda x: -len(x[1]))
    if args.limit:
        items = items[:args.limit]
    results: list[dict] = []
    failed: list[str] = []
    for i, (key, entries) in enumerate(items, 1):
        term = entries[0]["term"]
        res = judge_group(args.host, args.model, term, entries)
        if res is None:
            failed.append(f"{term}（{len(entries)} 条）")
            print(f"  [{i}/{len(items)}] {term} → 解析失败", flush=True)
            continue
        results.append({"term": term, "result": res})
        n = len(res.get("contradictions") or [])
        print(f"  [{i}/{len(items)}] {term} → "
              f"{'发现 ' + str(n) + ' 处' if n else '干净'}", flush=True)

    out = render_report(results, failed, len(items), total_defs)
    # LLM 判定结果缓存:报告可复现,重渲染不必重跑模型
    cache = OUT_DIR / "R214-judge-results.json"
    cache.write_text(json.dumps(
        {"generated_at": date.today().isoformat(), "results": results,
         "failed": failed, "n_groups": len(items), "n_defs": total_defs},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"判定缓存：{cache.name}")
    print(f"\n报告已写：{out}")
    print(f"未判定 {len(failed)} 组")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
