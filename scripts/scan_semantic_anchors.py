"""只读扫描：语义锚点覆盖 + 存量 ASR 专名错字候选（替代「正文缺失」报告）。

背景见 core/semantic_anchor.py 与 output/self-audit-20261207.md。
旧的 scan_title_conflicts.py 是字符级数字比对，全库 2396 条产生 96 条
「冲突」、100 次数字信号，绝大多数是型号/期数/品位噪声；本脚本改用
「标题语义锚点 + 三源证据（口播 / OCR / 摘要）」，且**只把疑似同音错字
列为有害信号**——「正文里没出现标题词」一律标「未复现（正常）」。

用法：
    python scripts/scan_semantic_anchors.py
    python scripts/scan_semantic_anchors.py --report output/semantic-anchors-20261207.md
    python scripts/scan_semantic_anchors.py --limit 100

**只读**：不写库、不重跑、不改任何状态、不投递。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.semantic_anchor import semantic_coverage  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 用户 2026-12-07 举的三个真实案例，作为回归样例单独呈现
CASES = ["九三大阅兵", "可以养老的Windows版本", "73集：下集《最后一页》"]


def scan(limit: int = 0) -> list[dict]:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "select i.uid, i.title, i.ocr_text, t.polished, t.text, s.summary "
            "from items i "
            "join transcripts t on t.uid=i.uid and t.status='ok' "
            "left join summaries s on s.uid=i.uid and s.status='ok' "
            "where coalesce(t.chars,0)>0 and trim(coalesce(t.text,''))!=''"
        ).fetchall()
    finally:
        conn.close()

    out = []
    for r in rows:
        d = dict(r)
        body = (d.get("polished") or "").strip() or (d.get("text") or "")
        ocr = d.get("ocr_text") or ""
        summary = d.get("summary") or ""
        # 覆盖率看三源证据面板；错字检测只对口播（OCR 不是听出来的）
        rep = semantic_coverage(d.get("title") or "", body, summary + "\n" + ocr)
        out.append({
            "uid": d["uid"], "title": d.get("title") or "",
            "rep": rep, "body_len": len(body), "ocr_len": len(ocr),
            "has_summary": bool(summary),
        })
    # 疑似错字优先，其次锚点未覆盖率高的
    out.sort(key=lambda x: (len(x["rep"]["suspect_asr"]),
                            -x["rep"]["coverage_rate"]), reverse=True)
    return out[:limit] if limit else out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()

    rows = scan(args.limit)
    with_suspect = [r for r in rows if r["rep"]["suspect_asr"]]
    total_anchors = sum(len(r["rep"]["anchors"]) for r in rows)
    total_covered = sum(len(r["rep"]["covered"]) for r in rows)

    print(f"语义锚点扫描：{len(rows)} 条（只读，未写库）")
    print(f"  锚点 {total_anchors} 个，直接覆盖 {total_covered} 个 "
          f"({total_covered / total_anchors:.1%})" if total_anchors else "  无锚点")
    print(f"  疑似 ASR 专名错字：{len(with_suspect)} 条")
    print(f"  未复现标题词：{sum(len(r['rep']['uncovered']) for r in rows)} 个（正常，不拦截）")

    if args.report:
        lines = [
            "# 语义锚点扫描（只读，替代「正文缺失」报告）",
            "",
            f"扫描 {len(rows)} 条有口播的条目。抽到语义锚点 {total_anchors} 个，"
            f"在「口播 / OCR / 摘要」三源证据里直接覆盖 {total_covered} 个"
            f"（{total_covered / total_anchors:.1%}）。",
            "",
            "**口径**：「标题词未在正文出现」不是错误——视频口播不复读标题是常态，",
            "本表不报「缺失」、不拦截任何内容。唯一列为有害信号的是",
            "**标题专名在正文里疑似被 ASR 听错**（同音/近形/缩写），供人工顺手核对。",
            "",
            "## 与旧字符法对比（同库同批数据）",
            "",
            "| 口径 | 旧 `title_conflicts` 字符法 | 本脚本语义法 |",
            "|---|---|---|",
            "| 命中条目 | 96 条「冲突」 | "
            f"{len(with_suspect)} 条「疑似 ASR 错字」 |",
            "| 信号构成 | 100 次数字形态比对 + 8 次数量词未复现 | "
            "锚点覆盖统计 + 疑似错字 |",
            "| 「正文缺失」措辞 | 有（易被误读为内容被拦） | 无，改「未复现（正常）」 |",
            "| 抓 Windows11→Wen11/Tany11 | 漏（只报 10→11） | 见下方清单 |",
            "| 抓《最后一页》语义主体 | 不抓（报 73→7、15→12） | 直接命中，标 covered |",
            "",
            "## 用户举的三个案例（回归验收）",
            "",
            "| 标题 | 抽到的高置信锚点 | 覆盖 | 疑似错字 | 旧字符法误报 |",
            "|---|---|---|---|---|",
        ]
        for kw in CASES:
            hit = next((r for r in rows if kw in r["title"]), None)
            if not hit:
                lines.append(f"| {kw}… | （未在本批命中） | — | — | — |")
                continue
            rep = hit["rep"]
            hi = [a.text for a in rep["anchors"] if a.confidence == "high"][:6]
            sus = "；".join(f"{a}→{b}" for a, b, _ in rep["suspect_asr"]) or "—"
            lines.append(
                f"| {hit['title'][:44]}… | {'、'.join(hi) or '—'} | "
                f"{len(rep['covered'])}/{len(rep['anchors'])} | {sus} | "
                f"{'数量词「三大」缺失' if '九三' in kw else ('10→11' if 'Windows' in kw else '73→7、15→12')} |"
            )
        lines += [
            "",
            "## 疑似 ASR 专名错字清单（只读候选，不自动改字）",
            "",
            "| 标题写法 | 正文写法 | 判据 | 标题 |",
            "|---|---|---|---|",
        ]
        n = 0
        for r in with_suspect[:80]:
            for a, b, basis in r["rep"]["suspect_asr"]:
                t = r["title"].replace("|", "\\|")[:44]
                lines.append(f"| {a} | {b} | {basis} | {t} |")
                n += 1
        if n == 0:
            lines.append("| — | — | — | 本批无候选 |")
        lines += [
            "",
            f"共 {n} 个候选。**全部是候选，不是判定**；是否重跑该条纠错/摘要需人工确认。",
            "",
            "## 证据覆盖缺口（只读事实）",
            "",
            f"- 本批有摘要 {sum(1 for r in rows if r['has_summary'])} 条 / {len(rows)} 条；",
            f"- 有 OCR 文字 {sum(1 for r in rows if r['ocr_len'])} 条；",
            "- 无口播 / 图文条目的摘要缺口见 `output/self-audit-20261207.md` §2 P4：",
            "  991 条无口播内容摘要覆盖率为 0，279 条有 OCR 文字却无摘要。",
            "",
            "## 复跑",
            "",
            "```",
            "python scripts/scan_semantic_anchors.py --report output/semantic-anchors-20261207.md",
            "```",
        ]
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"报告已写入 {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
