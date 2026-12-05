#!/usr/bin/env python
"""清除纠错正文里混入的「标签/参考资料」元信息。

背景
----
polish_transcript 的 prompt 里带一行 anchor（用户打的标签 + 一句说明），
用来告诉模型哪些专名该被纠正回来。但那行写得像正文开头，
模型就把它原样抄进了输出，还顺手扩写。

后果：全库 2187 条已纠错正文里，92 条混进了
    「这条视频的标签是：X、Y、Z。（这些正是原文里出现过的产品名或主题词，被 ASR 听成了别的样子）」
而原始转录里一条都没有——纯粹是 prompt 泄漏。

这会造成两类连带伤害：
  1. 标签里的数字混进正文数字集合，被误判成「纠错丢失数字」
  2. 摘要会把这句当正文内容总结，污染知识库

本脚本只做删除，不改写其它内容：
  · 删除「这条视频的标签是：…。（…）」整段
  · 删除泄漏的 prompt 说明句
  · 删除「【参考资料·不要输出】…」这类新格式残留

只改 transcripts.polished，不碰 items/summaries/keep_status。
默认 dry-run，--apply 才写库。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

# 「这条视频的标签是：X、Y、Z。」后面可能跟 prompt 泄漏的说明句
# 变体很多：标签后面可能没有句号（直接接正文）、可能带括号说明、
# 说明句可能单独成行。统一按「标签行 + 可选说明句」吃掉。
_TAG_BLOCK = re.compile(
    r"[ \t]*这条视频的标签是[：:][^\n。]{0,300}[。\n]?"
    r"(?:[ \t]*（这些正是原文里出现过的产品名或主题词，被 ASR 听成了别的样子[）)]?)?[ \t]*\n?"
)
# 「这条视频的标签是这些，大家带上……」——标签被模型接了正文，
# 这时只能吃掉「标签是」到第一个逗号/句号之前的那点内容。
_TAG_INLINE = re.compile(r"这条视频的标签是[^，。\n]{0,60}[，。]")
# prompt 里 anchor 的说明句（可能单独出现，可能没有括号）
_LEAK_SENTENCE = re.compile(
    r"[ \t]*[（(]?这些正是原文里出现过的产品名或主题词，被 ASR 听成了别的样子[）)]?[ \t]*\n?"
)
# 新格式 anchor 整行
_NEW_ANCHOR = re.compile(
    r"[ \t]*【参考资料·不要输出】[^\n]{0,400}\n"
    r"(?:[ \t]*（[^\n]{0,300}）[ \t]*\n?)?"
)


def clean(text: str) -> tuple[str, int]:
    """返回 (清理后文本, 删除的段数)。"""
    if not text:
        return text, 0
    out = text
    removed = 0
    for pattern in (_TAG_BLOCK, _NEW_ANCHOR, _LEAK_SENTENCE, _TAG_INLINE):
        out, n = pattern.subn("", out)
        removed += n
    # 清理后可能留下连续空行，压到最多两个
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip(), removed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="写回 transcripts.polished")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（调试）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            select t.uid, t.polished, i.title
            from transcripts t join items i on i.uid = t.uid
            where t.polish_status = 'ok' and coalesce(t.polished, '') != ''
            """
        ).fetchall()
        hits = []
        for row in rows:
            fixed, removed = clean(row["polished"] or "")
            if removed:
                hits.append({"uid": row["uid"], "title": (row["title"] or "")[:60],
                             "removed": removed, "fixed": fixed,
                             "before": row["polished"] or ""})
        if args.limit:
            hits = hits[: args.limit]
        print(f"检出污染 {len(hits)} 条（已纠错正文共 {len(rows)} 条）")
        for h in hits[:8]:
            print(f"  {h['uid'][-18:]} 删 {h['removed']} 段  {h['title'][:28]}")

        OUT_DIR.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        report = OUT_DIR / f"meta-contamination-clean-{stamp}.md"
        lines = [
            "# 正文元信息污染清理报告",
            "",
            f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。",
            f"> 纠错 prompt 里的标签锚定行被模型抄进正文，全库 {len(hits)} 条受影响。",
            "",
            "| UID | 标题 | 删除段数 |",
            "|---|---|---:|",
        ]
        for h in hits:
            title = h["title"].replace("|", "／")[:36]
            lines.append(f"| `{h['uid']}` | {title} | {h['removed']} |")
        report.write_text("\n".join(lines), encoding="utf-8")
        print(f"报告：{report}")

        if args.apply and hits:
            for h in hits:
                conn.execute("update transcripts set polished=? where uid=?",
                             (h["fixed"], h["uid"]))
            conn.commit()
            print(f"已清理 {len(hits)} 条 transcripts.polished")
        elif hits:
            print("[DRY-RUN] 未写库，加 --apply 生效")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
