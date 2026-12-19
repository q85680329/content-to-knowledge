#!/usr/bin/env python
"""R210e(2026-12-15):全库剥离微信采集占位句。

R197b 只收口了 body_retry_queue 的 45 条 dead 占位,但微信类(wechatfav)
采集写入的占位句散落在全库 74 条——vault 主卷 53 + 弃权 16 + 待归类 9,
形态为 transcripts.text 尾部「> 未取得文章正文,已保留原链接。文章可能
需要在微信验证,或已被删除。」(实测 74/74 全在尾部,前半是真实正文,
剥离后中位 91 字;19 条剥后 <20 字成纯壳,text 置空让笔记不再渲染
quote 壳)。

--apply 前自动备份 DB。同步重算 transcripts.chars 与 items.transcript_len。
"""
from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"

sys.path.insert(0, str(ROOT))
from core import store  # noqa: E402  R266：needs_rewrite 打标记走单一真相源

# 尾部占位句:可带引用前缀「> 」,单行(实测 74/74 在尾部)
PH_RE = re.compile(r"\n*>{0,2}\s*未取得文章正文[^\n]*$")


def strip(text: str) -> str:
    return PH_RE.sub("", text).strip()


# R210e 二段:摘要层污染——摘要模型把占位句吸收进了 summary/points/
# questions(实测 10 处,全在 wechatfav)。points/questions 用 | 分隔,
# 删含占位词的段;summary 按句删,删后为空置空。全部 needs_rewrite=1
# 交守护重摘产出干净摘要。
SUM_POLLUTED = re.compile(r"未取得文章正文|需验证或删除|链接可能已删除")


def strip_summary_field(val: str, sep: str) -> str:
    if not val:
        return val
    parts = [p for p in val.split(sep)
             if not SUM_POLLUTED.search(p)]
    return sep.join(parts).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        bak = DB.with_name(f"catalog-pre-placeholder-{datetime.now():%Y%m%d-%H%M%S}.bak")
        shutil.copy2(DB, bak)
        print(f"已备份 {bak.name}")
        conn = sqlite3.connect(DB)
    else:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    rows = conn.execute(
        "select t.uid, t.text, t.chars, coalesce(t.polished,'')"
        " from transcripts t where t.text like '%未取得文章正文%'").fetchall()
    print(f"命中 {len(rows)} 条")
    changed = emptied = 0
    for uid, text, chars, polished in rows:
        new = strip(text)
        new_p = strip(polished) if polished else polished
        if new == text.strip() and new_p == (polished or "").strip():
            continue
        if len(new) < 20:
            new = ""            # 纯壳置空:笔记不再渲染 quote 壳
            emptied += 1
        changed += 1
        if args.apply:
            conn.execute(
                "update transcripts set text=?, polished=?, chars=? where uid=?",
                (new, new_p, len(new), uid))
            conn.execute(
                "update items set transcript_len=? where uid=?",
                (len(new), uid))
    if args.apply:
        conn.commit()
    conn.close()

    # ---- 二段:summaries 摘要层污染清理 ----
    if args.apply:
        sconn = sqlite3.connect(DB)
    else:
        sconn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    srows = sconn.execute(
        "select uid, coalesce(summary,''), coalesce(points,''),"
        " coalesce(questions,'') from summaries"
        " where summary like '%未取得文章正文%' or summary like '%需验证或删除%'"
        " or summary like '%链接可能已删除%'"
        " or points like '%未取得文章正文%' or points like '%需验证或删除%'"
        " or points like '%链接可能已删除%'"
        " or questions like '%未取得文章正文%' or questions like '%需验证或删除%'"
        " or questions like '%链接可能已删除%'").fetchall()
    s_changed = 0
    for uid, summary, points, questions in srows:
        new_sum = summary
        if summary and SUM_POLLUTED.search(summary):
            sents = [s for s in re.split(r"(?<=[。！？])", summary)
                     if not SUM_POLLUTED.search(s)]
            new_sum = "".join(sents).strip()
        new_pts = strip_summary_field(points, "|")
        new_qs = strip_summary_field(questions, "|")
        s_changed += 1
        print(f"  [摘要] {uid[:28]} 删段后 points={len(new_pts)}字"
              f" questions={len(new_qs)}字")
        if args.apply:
            sconn.execute(
                "update summaries set summary=?, points=?, questions=? "
                "where uid=?",
                (new_sum, new_pts, new_qs, uid))
            # R266：needs_rewrite 打标记走单一真相源（原先与正文更新挤在
            # 同一条 UPDATE 里，判据一改必漏改这里）。
            store.mark_needs_rewrite(sconn, uid)
    if args.apply:
        sconn.commit()
    sconn.close()
    tag = "已更新" if args.apply else "dry-run 将更新"
    print(f"文本层{tag} {changed} 条(纯壳置空 {emptied} 条)")
    print(f"摘要层{tag} {s_changed} 条(needs_rewrite=1 交守护重摘)")
    if not args.apply:
        print("确认后加 --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
