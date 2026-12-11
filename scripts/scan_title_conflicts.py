"""只读扫描：标题锚点与正文/摘要冲突的条目（错误扩散候选清单）。

背景：纠错环节把标题里的「20 个工具」改成「2 个」，错误再扩散进摘要；
标题是用户自己写的、比 ASR 可靠，因此用标题当锚点反查正文。

用法：
    python scripts/scan_title_conflicts.py                 # 全库，输出到 stdout
    python scripts/scan_title_conflicts.py --report FILE  # 同时写 markdown 报告
    python scripts/scan_title_conflicts.py --limit 50     # 只看前 50 条

**只读**：不写库、不重跑、不改任何状态。
冲突 = 「标题词未在正文/摘要复现」的字面比对，**不是内容错误清单**。
视频口播不复读标题词是常态（「三大方法」会直接讲三个方法、
「九三大阅兵」会说「9 月 3 号阅兵」），所以「未复现」不等于「缺失」，
尤其「数量词未复现」只作参考，不构成任何拦截依据。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.title_anchor import title_conflicts  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def scan(limit: int = 0) -> list[dict]:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "select i.uid, i.title, t.polished, t.text, s.summary, t.halluc_status "
            "from items i "
            "join transcripts t on t.uid=i.uid and t.status='ok' "
            "left join summaries s on s.uid=i.uid and s.status='ok' "
            "where coalesce(t.chars,0)>0 and trim(coalesce(t.text,''))!=''"
        ).fetchall()
    finally:
        conn.close()

    out = []
    for r in rows:
        body = (r["polished"] or "").strip() or (r["text"] or "")
        miss_body = title_conflicts(r["title"] or "", body)
        miss_sum = title_conflicts(r["title"] or "", r["summary"] or "") if r["summary"] else []
        if not miss_body and not miss_sum:
            continue
        out.append({
            "uid": r["uid"], "title": r["title"] or "",
            "missing_body": miss_body, "missing_summary": miss_sum,
            "halluc": r["halluc_status"] or "",
        })
    out.sort(key=lambda x: (len(x["missing_body"]) + len(x["missing_summary"])), reverse=True)
    return out[:limit] if limit else out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()

    rows = scan(args.limit)
    print(f"标题锚点与正文/摘要冲突：{len(rows)} 条（只读，未写库）")
    for r in rows[:30]:
        print(f"  [{r['halluc'] or '-':8}] {r['title'][:52]}")
        print(f"      正文未复现: {r['missing_body']}  摘要未复现: {r['missing_summary']}")

    if args.report:
        lines = [
            "# 标题锚点冲突扫描（只读）",
            "",
            f"共 {len(rows)} 条。本表是「标题词是否在正文/摘要复现」的字面比对，**不是内容错误清单**。",
            "视频口播不复读标题词是常态（「三大方法」会直接讲三个方法、",
            "「九三大阅兵」会说「9 月 3 号阅兵」），「未复现」不等于「缺失」，也不等于内容被拦。",
            "",
            "信号分两类：",
            "- **A 数字被改写成另一值**（如 20→2）：可能是纠错扩散，值得核对；",
            "  但期数/型号/参数（342期、12400F、FIFA23）产生的改写绝大多数是噪声。",
            "- **B 标题数量词未在正文出现**（标「仅参考」）：视频语料上几乎不指向真错误，",
            "  仅供人工顺手看一眼，**不构成拦截依据**。",
            "",
            "| 标题 | 正文未复现（非错误） | 摘要未复现（非错误） | halluc |",
            "|---|---|---|---|",
        ]

        def fmt(hits: list[str]) -> str:
            if not hits:
                return "—"
            return "、".join(("仅参考｜" + h) if h.startswith("数量词") else h
                            for h in hits)

        for r in rows:
            t = r["title"].replace("|", "\\|")[:80]
            lines.append(f"| {t} | {fmt(r['missing_body'])} "
                         f"| {fmt(r['missing_summary'])} | {r['halluc'] or '—'} |")
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"报告已写入 {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
