#!/usr/bin/env python
"""对现有 suspect 跑确定性来源校验（只读，不改状态、不碰云端）。

借鉴 corroborate 的思路：数（含年份）、引文跨度、英文专名这三类信号可以
近乎零误报地机械判定，先用它们把「有机械缺口」和「无机械缺口」分开；人工仍然
是唯一执行者。中文专名（如凯乐石）不在能力范围，会在报告里明确标注。

用法：
    python scripts/grounding_check.py --limit 20 --verbose
    python scripts/grounding_check.py            # 全量 803 条
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.grounding import check_grounding  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
UPLOAD_STATE = ROOT / "config" / "state" / "review_upload_state.json"
OUT_DIR = ROOT / "output"


def kind_of(reason: str) -> str:
    """按疑点原文粗分类型，只用于交叉统计，不影响判定。"""
    r = reason or ""
    if "数字漂移" in r:
        return "数字漂移"
    if "连说" in r or "重复" in r:
        return "重复句"
    if any(k in r for k in ("工具名", "平台名", "名称", "品牌", "GitHub", "Gitabee")):
        return "专名错误"
    if any(k in r for k in ("编造", "无依据", "原文没有", "原文未", "原文不", "幻觉")):
        return "编造/无依据"
    if any(k in r for k in ("结论", "步骤", "不符", "不准确", "过度解读")):
        return "结论/步骤"
    return "其他"


def load_uploaded_uids() -> set[str]:
    try:
        return set(json.loads(UPLOAD_STATE.read_text(encoding="utf-8")).get("uids") or [])
    except (OSError, json.JSONDecodeError):
        return set()


def load_suspects(limit: int = 0, uploaded_only: bool = False) -> list[dict]:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """select i.uid, i.title, i.source_url,
                      s.summary, s.faith_status, s.faith_note,
                      t.halluc_status, t.halluc_note, t.text, t.polished
               from items i
               left join summaries s on s.uid = i.uid and s.status = 'ok'
               left join transcripts t on t.uid = i.uid and t.status = 'ok'
               where s.faith_status = 'suspect' or t.halluc_status = 'suspect'
               order by i.uid"""
        ).fetchall()
    finally:
        conn.close()

    out: list[dict] = []
    for row in rows:
        reasons: list[str] = []
        if row["faith_status"] == "suspect":
            reasons.append((row["faith_note"] or "摘要忠实度抽检不合格").strip())
        if row["halluc_status"] == "suspect":
            note = (row["halluc_note"] or "").strip()
            try:
                parsed = json.loads(note)
                flags = parsed.get("flags") or []
                reasons.append("；".join(str(f)[:120] for f in flags[:4]) if flags
                               else "转录疑似幻觉/数字漂移")
            except (json.JSONDecodeError, TypeError):
                reasons.append(note[:200] or "转录疑似幻觉/数字漂移")
        reason = " | ".join(reasons)[:2000]
        # 摘要实际以纠错后正文 + 标题为原料，与 summarize_batch 的 prompt 保持一致：
        # 标题里的 Oculus / GK102 / 76中 是合法证据，不能算模型脑补。
        source = (row["polished"] or "").strip() or (row["text"] or "")
        title = (row["title"] or "")[:120]
        evidence = f"{title}\n{source}"
        out.append({
            "uid": row["uid"],
            "title": title,
            "reason": reason,
            "kind": kind_of(reason),
            "source": evidence,
            "summary": (row["summary"] or "").strip(),
            "url": row["source_url"] or "",
        })
    if uploaded_only:
        uploaded = load_uploaded_uids()
        out = [r for r in out if r["uid"] in uploaded]
    if limit:
        out = out[:limit]
    return out


def evaluate(rows: list[dict]) -> list[dict]:
    results = []
    for row in rows:
        if not row["summary"] or not row["source"]:
            verdict, failures, checked = "unclear", ["缺摘要或缺原文"], {}
        else:
            report = check_grounding(row["summary"], row["source"])
            verdict = "pass" if report.ok else "fail"
            failures, checked = report.failures, report.checked
        results.append({
            **{k: v for k, v in row.items() if k not in ("source", "summary")},
            "verdict": verdict,
            "failures": failures,
            "checked": checked,
        })
    return results


def write_md(results: list[dict], path: Path) -> None:
    verdicts = Counter(r["verdict"] for r in results)
    kinds = Counter(r["kind"] for r in results)
    cross: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        cross[r["kind"]][r["verdict"]] += 1

    lines = [
        "# suspect 条目确定性来源校验报告",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。只读校验，未修改数据库、云端决定或任何终态。",
        "> 检查项：摘要中的数字/年份、引号内跨度、英文专名是否能在原文（优先纠错后正文）找到。",
        "> 边界：中文专名与因果关系机械判不了，「无机械缺口」只表示没有可机械检出的硬伤。",
        "",
        "## 总览",
        "",
        f"- 共 **{len(results)}** 条："
        f"有机械缺口 **{verdicts['fail']}** ／ 无机械缺口 **{verdicts['pass']}** ／ 信息不足 **{verdicts['unclear']}**",
        "",
        "## 按疑点类型交叉",
        "",
        "| 类型 | 总数 | 有机械缺口 | 无机械缺口 | 信息不足 |",
        "|---|---:|---:|---:|---:|",
    ]
    for kind, total in kinds.most_common():
        c = cross[kind]
        lines.append(f"| {kind} | {total} | {c['fail']} | {c['pass']} | {c['unclear']} |")

    for verdict, title in (("fail", "有机械缺口（应保留人工复核）"),
                           ("pass", "无机械缺口（可优先抽查通过）"),
                           ("unclear", "信息不足（需人工看）")):
        lines += ["", f"## {title}", ""]
        shown = [r for r in results if r["verdict"] == verdict][:20]
        if not shown:
            lines.append("（无）")
        for r in shown:
            lines.append(f"- `{r['uid']}` {r['title']}")
            lines.append(f"  - 原疑点（{r['kind']}）：{r['reason'][:160]}")
            if r["failures"]:
                lines.append("  - 机械判定：" + "；".join(r["failures"][:4]))
        if sum(1 for r in results if r["verdict"] == verdict) > 20:
            lines.append(f"- …其余见 JSON 结果文件")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（调试用）")
    ap.add_argument("--uploaded-only", action="store_true", help="只校验已上报云端的 803 条")
    ap.add_argument("--verbose", action="store_true", help="逐条打印判定")
    args = ap.parse_args()

    rows = load_suspects(args.limit, args.uploaded_only)
    results = evaluate(rows)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    md_path = OUT_DIR / f"grounding-check-{stamp}.md"
    json_path = OUT_DIR / f"grounding-check-{stamp}.json"
    write_md(results, md_path)
    json_path.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    counts = Counter(r["verdict"] for r in results)
    print(f"校验 {len(results)} 条："
          f"有机械缺口 {counts['fail']} ／ 无机械缺口 {counts['pass']} ／ 信息不足 {counts['unclear']}")
    if args.verbose:
        for r in results:
            print(f"  [{r['verdict']}] {r['uid']} {r['title'][:36]}"
                  + (f"  {r['failures'][:2]}" if r["failures"] else ""))
    print(f"报告：{md_path}")
    print(f"明细：{json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
