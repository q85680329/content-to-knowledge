#!/usr/bin/env python
"""导出人工复核清单（只读，零写库）。

三份清单：
  A. 进卷 faith suspect（默认进卷口径，不含 asset）
  B. 进卷 no_body 摘要（含 asset 口径，与 build_kb 一致）
  C. 近重复候选（读 output/near-dup-20261210.md，格式化成表）

证据字数一律走现码：core.forms.speech_evidence_chars + core.evidence.ocr_evidence_chars，
不用 transcripts.chars / length(ocr_text)（原始长度会假阳性）。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.evidence import ocr_evidence_chars  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402
from core.store import in_volume_where  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
DUP = ROOT / "output" / "near-dup-20261210.md"
OUT = ROOT / "output" / "review-lists-20261210.md"


def cell(s, limit=46):
    s = " ".join(str(s or "").split()).replace("|", "｜")
    return s[:limit] + ("…" if len(s) > limit else "")


def layer(r):
    return f"{r['decision_layer']}/{r['decision_status']}"


def fetch(conn, where, order="i.native_id desc"):
    sql = f"""
        select i.uid, i.native_id, i.title, i.author, i.decision_layer, i.decision_status,
               i.transcript_status, i.ocr_text, i.summary_hint,
               t.text, t.polished, t.duration, t.status as tstatus,
               s.summary, s.faith_status, s.faith_note, s.status as sstatus,
               s.needs_rewrite, s.rewrite_attempts
          from items i
          left join transcripts t using(uid)
          left join summaries s using(uid)
         where {where}
         order by {order}
    """
    # summary_hint 不存在则回退
    try:
        return [dict(zip([d[0] for d in cur.description], r)) for cur in [conn.execute(sql)] for r in cur]
    except sqlite3.OperationalError:
        sql = sql.replace("i.summary_hint,", "")
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur]


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i")
    iva = in_volume_where("i", include_asset=True)

    suspect = fetch(conn, f"{iv} and s.faith_status='suspect'")
    nobody = fetch(conn, f"{iva} and s.status='no_body'")

    lines = []
    lines.append("# 人工复核清单（2026-12-10 只读导出）\n")
    lines.append(f"- 数据源：`config/state/catalog.sqlite3` 生产库直查，零写库、零改层态。")
    lines.append(f"- 证据字数用现码：`forms.speech_evidence_chars()` + `evidence.ocr_evidence_chars()`。")
    lines.append(f"- 进卷口径：A 段 `in_volume_where('i')`（不含 asset）；B 段 `include_asset=True`（与 build_kb 卷面一致）。")
    lines.append(f"- 计数：A **{len(suspect)}** 条，B **{len(nobody)}** 条。\n")

    # A
    lines.append("## A. 进卷 faith suspect\n")
    lines.append("| # | 标题 | 作者 | 层级 | 口播字 | 画面字 | 摘要状态 | 可重写 | 复核要点 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for n, r in enumerate(suspect, 1):
        sp = speech_evidence_chars(r.get("polished"), r.get("text")) if r.get("text") else 0
        oc = ocr_evidence_chars(r.get("ocr_text") or "")
        rw = "是" if (r.get("needs_rewrite") or 0) else "否"
        lines.append(
            f"| {n} | {cell(r['title'])} | {cell(r['author'], 14)} | {layer(r)} | {sp} | {oc} | "
            f"{r.get('sstatus') or '-'} | {rw} | {cell(r.get('faith_note'), 90)} |"
        )
    lines.append("\n<details><summary>A 段完整标题与 uid</summary>\n")
    for n, r in enumerate(suspect, 1):
        lines.append(f"{n}. `{r['uid']}` — {r['title']}")
    lines.append("\n</details>\n")

    # B
    lines.append("## B. 进卷 no_body 摘要\n")
    lines.append("| # | 标题 | 作者 | 层级 | 口播字 | 画面字 | 摘要 | 复核要点 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for n, r in enumerate(nobody, 1):
        sp = speech_evidence_chars(r.get("polished"), r.get("text")) if r.get("text") else 0
        oc = ocr_evidence_chars(r.get("ocr_text") or "")
        lines.append(
            f"| {n} | {cell(r['title'])} | {cell(r['author'], 14)} | {layer(r)} | {sp} | {oc} | "
            f"{cell(r.get('summary'), 60)} | {cell(r.get('faith_note'), 60)} |"
        )
    lines.append("\n<details><summary>B 段完整标题与 uid</summary>\n")
    for n, r in enumerate(nobody, 1):
        lines.append(f"{n}. `{r['uid']}` — {r['title']}")
    lines.append("\n</details>\n")

    # C
    lines.append("## C. 近重复候选（阈值 0.9）\n")
    lines.append("> 候选 ≠ 结论。同主题不同内容（系列教程、同一热点）很常见，需人工看全文再定。\n")
    txt = DUP.read_text(encoding="utf-8")
    blocks = re.split(r"\n(?=\d+\. \*\*0\.)", txt)
    groups = [b for b in blocks if re.match(r"^\d+\. \*\*0\.", b.strip())]
    lines.append("| # | 相似度 | 条目 A | 条目 B |")
    lines.append("|---|---|---|---|")
    for b in groups:
        num = re.match(r"^(\d+)\.", b.strip()).group(1)
        sim = re.search(r"\*\*(0\.\d+)\*\*", b).group(1)
        rows = re.findall(r"- `(\d+)` \[([^\]]+)\] (.+)", b)
        if len(rows) == 2:
            a_id, a_l, a_t = rows[0]
            b_id, b_l, b_t = rows[1]
            lines.append(
                f"| {num} | {sim} | `{a_id}` {cell(a_t, 58)} ({cell(a_l, 11)}) | "
                f"`{b_id}` {cell(b_t, 58)} ({cell(b_l, 11)}) |"
            )
    lines.append(f"\n共 {len(groups)} 组。原始报告：`output/near-dup-20261210.md`。\n")

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written {OUT}")
    print(f"A={len(suspect)} B={len(nobody)} C={len(groups)}")


if __name__ == "__main__":
    main()
