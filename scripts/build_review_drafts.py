#!/usr/bin/env python
"""一次性生成三份"待你勾选"的草案文件，把用户的活从从零提供降到看一眼改几笔。

输出：
  review/01-敏感内容清单.md       - 按作者/主题分组，默认全部允许，划掉不许入库的
  review/02-幻觉复核清单.md       - 17 条 suspect 转录的证据
  review/03-分类金标准标注.csv    - 60 条分层抽样，留空列给用户填正确分类

用法：python scripts/build_review_drafts.py
"""
from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "review"
OUT.mkdir(exist_ok=True)
DB = ROOT / "config" / "state" / "catalog.sqlite3"

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row


def draft_sensitive() -> None:
    """敏感清单草案：列出高频作者 + 全部主题，用户标注禁入项。"""
    lines = [
        "# 敏感内容清单（上传 ima 前必答）",
        "",
        "> 规则：**默认全部允许**。在你不希望进 ima 的项前面打 `×` 或删除该行。",
        "> 上传脚本会读取本文件，被打标的作者/主题对应的条目会被排除。",
        "> 判断标准：公司机密、客户隐私、家人/个人信息、不宜公开的工作内容。",
        "",
        "## 一、按作者（收藏 ≥3 条，共 118 位）",
        "",
        "| 允许 | 作者 | 条数 | 主要分类 |",
        "|:---:|---|---:|---|",
    ]
    authors = conn.execute(
        "select author, count(*) c from items where author!='' group by 1 having c>=3 order by 2 desc"
    ).fetchall()
    for row in authors:
        bucket = conn.execute(
            "select bucket from items where author=? group by 1 order by count(*) desc limit 1",
            (row["author"],),
        ).fetchone()
        lines.append(f"| ✓ | {row['author'][:40]} | {row['c']} | {bucket[0] if bucket else ''} |")

    lines += ["", "## 二、按主题（全部 14 类）", "", "| 允许 | 主题 | 条数 |", "|:---:|---|---:|"]
    for row in conn.execute("select bucket, count(*) c from items group by 1 order by 2 desc"):
        lines.append(f"| ✓ | {row['bucket']} | {row['c']} |")

    lines += [
        "",
        "## 三、关键词黑名单（有就填，逗号分隔）",
        "",
        "标题或正文含以下词的条目一律排除：",
        "",
        "```",
        "（在此填写，例如：身份证, 手机号, XX客户名）",
        "```",
        "",
        "---",
        "",
        "改完把本文件发我，我会把规则写进上传脚本，**规则生效前不会上传任何内容**。",
    ]
    (OUT / "01-敏感内容清单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  敏感清单草案：{len(authors)} 位作者 + 14 主题")


def draft_hallucination() -> None:
    """幻觉复核：把 suspect 的转录连同触发原因导出。"""
    rows = conn.execute(
        "select t.uid, t.native_id, t.halluc_note, i.title, i.bucket, t.chars "
        "from transcripts t left join items i on i.uid=t.uid "
        "where t.halluc_status='suspect' order by t.uid"
    ).fetchall()
    lines = [
        "# 幻觉复核清单（17 条）",
        "",
        "> 这些是 Whisper 疑似「凭空编话」的转录（纯音乐/静音段常见）。",
        "> 你只需看每条的片段，判断是**视频本身**说的，还是**识别错误**。",
        "> 判断为识别错误的，在本文件里把该条改成 `删除`，我会清掉对应转录重跑。",
        "",
    ]
    for n, row in enumerate(rows, 1):
        note = (row["halluc_note"] or "").replace("\n", " ")[:200]
        lines += [
            f"## {n}. {row['title'] or row['native_id']}",
            "",
            f"- uid：`{row['uid']}` ｜ 分类：{row['bucket']} ｜ 转录字数：{row['chars']}",
            f"- 触发原因：{note}",
            "",
        ]
    lines += ["---", "", "全部看完后发我，或告诉我「全部保留/全部删除」。" ]
    (OUT / "02-幻觉复核清单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  幻觉复核清单：{len(rows)} 条")


def draft_golden() -> None:
    """金标准：按分类分层抽样 60 条，留空列给用户填。"""
    buckets = [r[0] for r in conn.execute(
        "select bucket, count(*) c from items where bucket!='未归类' and bucket!='' group by 1 order by 2 desc"
    )]
    total = 60
    labeled = conn.execute(
        "select count(*) from items where bucket!='未归类' and bucket!=''"
    ).fetchone()[0]
    rows = []
    # 只从已归类条目按分类比例抽样——抽未归类条目没有验收价值
    for b in buckets:
        n = conn.execute("select count(*) from items where bucket=?", (b,)).fetchone()[0]
        quota = max(1, round(n / labeled * total))
        picked = conn.execute(
            "select uid, title, author, bucket from items where bucket=? order by uid limit ?",
            (b, quota),
        ).fetchall()
        rows.extend(picked)
    rows = rows[:total]
    with (OUT / "03-分类金标准标注.csv").open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["uid", "标题", "作者", "当前分类", "正确分类（请填）", "备注"])
        for r in rows:
            w.writerow([r["uid"], r["title"][:80], r["author"][:30], r["bucket"], "", ""])
    print(f"  金标准标注表：{len(rows)} 条")


if __name__ == "__main__":
    draft_sensitive()
    draft_hallucination()
    draft_golden()
    print(f"草案已生成到 {OUT}")
