#!/usr/bin/env python
"""读取人工标注的 CSV，计算分类客观准确率（只读）。

支持三种表：
1. **盲标表（2026-12-11 起，推荐）**：填「正确分类（请填）」，表里没有
   「当前分类」列。评测时用生产同款参数现码重算每条的卷名，与人工答案比对。
   这样比的是"分类器 vs 人工真相"，而不是"分类器 vs 过期 bucket 快照"。
2. 老表 `review/03-分类金标准标注.csv`：填「正确分类（请填）」，
   与表内「当前分类」列逐字比较（口径=历史 bucket，仅作历史回溯）。
3. 「是否认可」(是/否) + 「人工分类」格式。

用法：
  python scripts/eval_gold.py output/gold-sample-80-20261211.csv

只输出报告，不修改数据库、不改分类。
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # 直接运行时保证 scripts./core. 可导入
sys.stdout.reconfigure(encoding="utf-8")
OUT_DIR = ROOT / "output"
DB = ROOT / "config" / "state" / "catalog.sqlite3"

YES = {"是", "y", "yes", "1", "对", "ok"}
NO = {"否", "n", "no", "0", "错"}


def norm(s: str) -> str:
    return (s or "").strip().lower()


def recompute_machine_volumes(uids: list[str]) -> dict[str, str]:
    """现码重算每条的归卷名（生产同款参数）。

    口径单源：build_kb 的 _read_desc/_extract_tags/model_tags + plan_structure 的
    classify_item_with_fallback/DOMAIN_GROUP。任一口径变化，这里的比对会跟着变，
    不会出现"评测用旧口径、生产用新口径"的分叉。
    """
    from scripts.build_kb import _extract_tags, _read_desc, model_tags
    from scripts.plan_structure import DOMAIN_GROUP, classify_item_with_fallback

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    ph = ",".join("?" * len(uids))
    rows = {r["uid"]: dict(r) for r in con.execute(
        f"select uid, native_id, title, media_kind, note_path, ocr_text from items "
        f"where uid in ({ph})", uids)}
    # R37：extra_tags 必须取 summaries.tags（生产 build_kb.load_content 同款口径），
    # 不能传空串。否则「靠摘要模型标签兜底」的条目会假判不出——85/86 行比对
    # 时会把生产已正确归卷的条目误报成分类器错误。
    # 与 load_content 一致：只认 status=ok 且转录 ok 且正文非空的摘要。
    summaries = {r["uid"]: dict(r) for r in con.execute(
        "select s.uid, s.tags, s.status, t.status as t_status, t.chars, t.text "
        "from summaries s join transcripts t on t.uid = s.uid "
        f"where s.uid in ({ph})", uids)}
    con.close()
    out: dict[str, str] = {}
    for uid in uids:
        r = rows.get(uid) or {}
        title = (r.get("title") or "").strip()
        note = Path(r["note_path"]) if r.get("note_path") else None
        desc = _read_desc(note) if note else ""
        tags = _extract_tags(title, desc or title)
        s = summaries.get(uid) or {}
        tag_src = (s.get("tags") or "") if (
            s.get("status") == "ok" and s.get("t_status") == "ok"
            and (s.get("chars") or 0) > 0 and (s.get("text") or "").strip()
        ) else ""
        extra = model_tags(tag_src, r.get("media_kind") or "")
        cls = classify_item_with_fallback(
            title, desc=desc or title, tags=tags, extra_tags=extra,
            media_kind=r.get("media_kind") or "", uid=uid)
        domains = cls.get("domains") or []
        out[uid] = DOMAIN_GROUP.get(domains[0], "") if domains else ""
    return out


def evaluate(rows: list[dict], fields: list[str]) -> tuple[list[dict], list[dict], str]:
    """返回 (已标条目, 不认可条目, 表格模式)。"""
    if "正确分类（请填）" in fields:
        answered = [r for r in rows if (r.get("正确分类（请填）") or "").strip()]
        if "当前分类" in fields:
            for r in answered:
                r["_agree"] = norm(r["正确分类（请填）"]) == norm(r.get("当前分类") or "")
                r["_machine"] = r.get("当前分类") or ""
            mode = "按正确分类逐字比较（历史表：机器分类=bucket 快照）"
        else:
            # 盲标：现码重算卷名作为比对基准
            machine = recompute_machine_volumes([r["uid"] for r in answered])
            for r in answered:
                r["_machine"] = machine.get(r["uid"], "")
                r["_agree"] = norm(r["正确分类（请填）"]) == norm(r["_machine"])
            mode = "盲标：人工分类 vs 现码卷名（生产同款参数重算）"
        for r in answered:
            r["_human"] = (r.get("正确分类（请填）") or "").strip()
    else:
        answered = [r for r in rows if norm(r.get("是否认可") or "") in YES | NO]
        for r in answered:
            r["_agree"] = norm(r.get("是否认可") or "") in YES
            r["_human"] = (r.get("人工分类") or "").strip()
            r["_machine"] = r.get("当前分类") or ""
        mode = "按是否认可判断"
    return answered, [r for r in answered if not r["_agree"]], mode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", help="已填写的标注表路径")
    args = ap.parse_args()
    path = Path(args.csv)
    if not path.is_absolute():
        path = ROOT / path
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)

    answered, wrong, mode = evaluate(rows, fields)
    if not answered:
        print("标注表还没有填写，无法计算准确率。")
        return 1

    total = len(rows)
    agree = len(answered) - len(wrong)
    acc = agree / len(answered)
    by_bucket: dict[str, list[dict]] = defaultdict(list)
    for r in answered:
        by_bucket[r["_machine"] or "未归类"].append(r)

    lines = [
        "# 分类金标准验收结果",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 标注表：{path.name}",
        f"- 判定方式：{mode}",
        f"- 抽样 {total} 条，已标 {len(answered)} 条，认可 {agree} 条",
        f"- **客观准确率：{acc:.1%}**",
        "",
        "## 分类别准确率（按现码卷名分组）",
        "",
        "| 现码卷名 | 已标 | 认可 | 准确率 |",
        "|---|---:|---:|---:|",
    ]
    for k, group in sorted(by_bucket.items(), key=lambda kv: -len(kv[1])):
        a = sum(1 for r in group if r["_agree"])
        lines.append(f"| {k} | {len(group)} | {a} | {a / len(group):.1%} |")

    lines += ["", "## 不认可明细", ""]
    if not wrong:
        lines.append("（无）")
    for r in wrong:
        lines += [
            f"- {r.get('标题', '')[:70]}",
            f"  - uid：`{r.get('uid', '')}`　现码卷名：{r['_machine'] or '（未判出）'}　"
            f"人工分类：{r['_human'] or '（未填）'}　备注：{r.get('备注') or '（无）'}",
        ]

    out = OUT_DIR / f"gold-eval-{datetime.now():%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已标 {len(answered)}/{total}，认可 {agree}，客观准确率 {acc:.1%}")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
