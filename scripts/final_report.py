#!/usr/bin/env python
"""流水线最终报告：成功/失败清单 + 日志索引。

由 pipeline_supervisor.py 在待办清零（或重试波次用尽）时调用，也可手动运行：
    python scripts/final_report.py

输出：output/加工完成报告-YYYYMMDD-HHMM.md
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"
LOGS = ROOT / "logs"

REPORT_LOGS = [
    "logs/daemon.log",
    "logs/supervisor.log",
    "logs/child-transcribe_batch.log",
    "logs/child-polish_transcript.log",
    "logs/child-summarize_batch.log",
    "logs/child-download_albums.log",
    "logs/child-build_kb.log",
]


def main() -> int:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    now = datetime.now()

    # ---- 汇总数字 ----
    total_items = conn.execute("select count(*) from items").fetchone()[0]
    # 只认「有正文」：chars 是时长换算出来的，不代表真有字。2026-12-05 发现
    # 40 条 chars>0 但 text 为空串（items 判 empty、transcripts 却写了 ok），
    # 用 chars>0 统计会把它们算成转录成功，字数也跟着虚增。
    tr_ok = conn.execute(
        "select count(*) from transcripts where status='ok' and chars>0 "
        "and trim(coalesce(text,''))!=''").fetchone()[0]
    tr_ok_chars = conn.execute(
        "select coalesce(sum(chars),0) from transcripts where status='ok' "
        "and trim(coalesce(text,''))!=''").fetchone()[0]
    # 无口播却写了一条 ok 空行的（两份状态打架），单列，不混进成功数。
    tr_hollow = conn.execute(
        "select count(*) from transcripts where status='ok' and chars>0 "
        "and trim(coalesce(text,''))=''").fetchone()[0]
    tr_empty = conn.execute(
        "select count(*) from transcripts where status='empty'").fetchone()[0]
    tr_skip = conn.execute(
        "select count(*) from transcripts where status='skipped_no_video'").fetchone()[0]
    tr_failed = conn.execute(
        "select count(*) from transcripts where status='failed'").fetchone()[0]
    # 「失败」必须再拆一刀：大部分 failed 转录属于已被价值过滤的终态条目
    # （items.transcript_status='filtered'），它们永远不会再重试。
    # 只报一个 417 会让读者以为还有 417 条要处理，与看护的 has_work() 口径
    # 也对不上（那里排除了 failed）。这里给出可重试/终态两个数。
    tr_failed_active = conn.execute(
        "select count(*) from transcripts t join items i on i.uid = t.uid "
        "where t.status='failed' and coalesce(i.transcript_status,'') "
        "not in ('filtered','ok','empty','skipped_no_video')").fetchone()[0]
    tr_failed_terminal = tr_failed - tr_failed_active
    pending_tr = conn.execute(
        "select count(*) from items where transcript_status='not_requested'").fetchone()[0]
    filtered_tr = conn.execute(
        "select count(*) from items where transcript_status='filtered'").fetchone()[0]
    # 纠错的三个数必须只在「有正文」的条目里统计，否则与上面的 tr_ok 对不上：
    # 早期对 empty / skipped_no_video 也跑过纠错，留下 3 条带 rejected 标记的
    # 无正文条目，混进来会让 2057+1+344 比 2407 多出 5，读者无法核对。
    # 2026-12-05 再收紧：正文为空串的也不计（那 40 条 empty 条目被写了 ok 空行）。
    polish_ok = conn.execute(
        "select count(*) from transcripts where status='ok' and polish_status='ok' "
        "and trim(coalesce(text,''))!=''"
    ).fetchone()[0]
    polish_failed = conn.execute(
        "select count(*) from transcripts where status='ok' and polish_status='failed' "
        "and trim(coalesce(text,''))!=''"
    ).fetchone()[0]
    polish_rej = conn.execute(
        "select count(*) from transcripts where status='ok' and polish_status='rejected' "
        "and trim(coalesce(text,''))!=''"
    ).fetchone()[0]
    # 被复核退回原文、但因条目已判不收录而不会再跑的，单列，避免看起来像漏做。
    polish_skipped = conn.execute(
        "select count(*) from transcripts t join items i on i.uid=t.uid "
        "where t.status='ok' and t.polish_status not in ('ok','failed','rejected') "
        "and coalesce(i.keep_status,'')='drop'").fetchone()[0]
    sum_ok = conn.execute(
        "select count(*) from summaries s join transcripts t on t.uid=s.uid "
        "where s.status='ok' and t.status='ok' and coalesce(t.chars,0)>0 "
        "and trim(coalesce(t.text,''))!=''").fetchone()[0]
    # 无口播条目也生成了摘要的（只能靠标题猜内容），单列，不混进成功数。
    sum_title_only = conn.execute(
        "select count(*) from summaries s join transcripts t on t.uid=s.uid "
        "where s.status='ok' and (t.status!='ok' or coalesce(t.chars,0)=0 "
        "or trim(coalesce(t.text,''))='')").fetchone()[0]
    sum_failed = conn.execute(
        "select count(*) from summaries where status='failed'").fetchone()[0]
    img_failed = conn.execute(
        "select count(*) from items where media_kind='image' "
        "and image_ocr_status='failed'").fetchone()[0]
    img_done = conn.execute(
        "select count(*) from items where image_ocr_status='done'").fetchone()[0]
    try:
        dead = conn.execute("select count(*) from deadletter").fetchone()[0]
    except sqlite3.OperationalError:
        dead = 0

    lines: list[str] = []
    lines.append(f"# 加工完成报告（生成于 {now:%Y-%m-%d %H:%M}）\n")
    lines.append("## 总览\n")
    lines.append(f"- 收藏总条数：**{total_items}**")
    lines.append(f"- 转录成功（有正文）：**{tr_ok}** 条，共 {tr_ok_chars} 字")
    if tr_hollow:
        lines.append(f"- ⚠ 标称成功但正文为空：{tr_hollow} 条"
                     f"（无口播条目被写成 ok 空行，需纠偏）")
    lines.append(f"- 无语音（纯音乐/无口播）：{tr_empty} 条")
    lines.append(f"- 图文无视频跳过：{tr_skip} 条")
    lines.append(f"- 转录失败：**{tr_failed}** 条"
                 f"（其中可重试 **{tr_failed_active}** 条，"
                 f"其余 {tr_failed_terminal} 条属已过滤终态、不再重试）")
    lines.append(f"- 仍未转录：{pending_tr} 条")
    lines.append(f"- 纠错：成功 {polish_ok} / 失败 {polish_failed} / 拒改 {polish_rej}（拒改=保留原文）")
    if polish_skipped:
        lines.append(f"- 未纠错：{polish_skipped} 条（旧稿复核判脏后退回原文，"
                     f"但条目已判不收录，按设计不再重跑）")
    lines.append(f"- 摘要：成功 {sum_ok} / 失败 {sum_failed}")
    if sum_title_only:
        lines.append(f"- ⚠ 其中 {sum_title_only} 条摘要无正文可依（仅凭标题生成，"
                     f"不进主卷）")
    lines.append(f"- 图集OCR：完成 {img_done} / 失败 {img_failed}")
    lines.append(f"- 死信队列：{dead} 条")
    ok_all = (tr_failed == 0 and pending_tr == 0 and img_failed == 0
              and sum_failed == 0 and polish_failed == 0 and dead == 0)
    lines.append(f"\n**结论：{'✅ 全部成功，零失败' if ok_all else '⚠ 存在失败条目，见下'}**\n")

    # ---- 失败明细 ----
    # 只列「还能重试」的那几条。filtered 终态条目的 error 字段是当时的现场文本
    # （写着「可重试」），直接罗列会与汇总行「可重试 N 条」自相矛盾，也误导人
    # 去重跑一批注定被过滤的条目。口径以 items.transcript_status 为准。
    if tr_failed:
        lines.append("## 转录失败清单\n")
        rows = conn.execute(
            "select i.title, t.error from transcripts t join items i on i.uid=t.uid "
            "where t.status='failed' and coalesce(i.transcript_status,'') "
            "not in ('filtered','ok','empty','skipped_no_video') "
            "order by t.uid").fetchall()
        if rows:
            lines.append("| # | 标题 | 错误 |")
            lines.append("|---|---|---|")
            for n, r in enumerate(rows, 1):
                title = (r["title"] or "")[:36].replace("|", "／").replace("\n", " ")
                err = (r["error"] or "").replace("|", "／").replace("\n", " ")[:80]
                lines.append(f"| {n} | {title} | {err} |")
            lines.append("\n> 以上条目的视频文件保留在缓存目录，重跑即可，无需重新下载。\n")
        if tr_failed_terminal:
            lines.append(
                f"> 另有 **{tr_failed_terminal}** 条失败属已过滤终态"
                f"（`items.transcript_status='filtered'`）。它们当时报的也是取地址失败，"
                f"但条目随后被价值过滤判为不收录，**不再重试**，故不逐条列出。\n")

    if sum_failed:
        lines.append("## 摘要失败清单\n")
        lines.append("| # | 标题 | 错误 |")
        lines.append("|---|---|---|")
        rows = conn.execute(
            "select i.title, s.error from summaries s join items i on i.uid=s.uid "
            "where s.status='failed'").fetchall()
        for n, r in enumerate(rows, 1):
            title = (r["title"] or "")[:36].replace("|", "／").replace("\n", " ")
            err = (r["error"] or "").replace("|", "／").replace("\n", " ")[:80]
            lines.append(f"| {n} | {title} | {err} |")
        lines.append("")

    if polish_failed:
        lines.append(f"## 纠错失败：{polish_failed} 条\n")
        rows = conn.execute(
            "select i.title, t.polish_note from transcripts t join items i on i.uid=t.uid "
            "where t.polish_status='failed'").fetchall()
        for n, r in enumerate(rows, 1):
            title = (r["title"] or "")[:40]
            lines.append(f"{n}. {title}（不影响交付：纠错失败自动保留原始转录）")
        lines.append("")

    if img_failed:
        lines.append(f"## 图集OCR失败：{img_failed} 条\n")
        rows = conn.execute(
            "select title from items where media_kind='image' and image_ocr_status='failed'").fetchall()
        for n, r in enumerate(rows, 1):
            lines.append(f"{n}. {(r['title'] or '')[:40]}")
        lines.append("")

    if pending_tr:
        lines.append(f"## 未转录（{pending_tr} 条）：见 items.transcript_status='not_requested'\n")
    if filtered_tr:
        lines.append(f"## 价值过滤剔除（{filtered_tr} 条，终态不转录）：见 items.transcript_status='filtered'"
                     "（复活方式：keep_status 改回 keep，下次审查自动重置）\n")

    # ---- 未闭环问题（用户常设要求：每份报告必带）----
    review_n = conn.execute(
        "select count(*) from items where keep_status='review'").fetchone()[0]
    lines.append("## 未闭环问题\n")
    unclosed = [
        (tr_failed, "转录失败待重试"),
        (sum_failed, "摘要失败待重试"),
        (polish_failed, "纠错失败待重试"),
        (img_failed, "图集 OCR 失败"),
        (pending_tr, "未转录（not_requested）"),
        (review_n, "审查队列待处置（review 层）"),
        (dead, "dead 占位待兜底"),
    ]
    shown = [f"- {label}：**{n}** 条" for n, label in unclosed if n]
    if shown:
        lines += shown
    else:
        lines.append("- 无——全部队列清零")
    lines.append("- 完整未闭环台账：`output/项目问题汇总与路线图.md` 主表（⏸/🔄 行）\n")

    # ---- 下一轮计划（用户常设要求：每份报告必带）----
    lines.append("## 下一轮计划\n")
    plans: list[str] = []
    if tr_failed or sum_failed or polish_failed:
        plans.append("守护自动重试失败队列（转录/摘要/纠错），成功后自动消失")
    if pending_tr:
        plans.append("批处理 pending 未转录条目（优先 keep 层）")
    if review_n:
        plans.append("控制台「待归类看板」批量处置 review 条目")
    plans += [
        "报表桶 catalog 入库：等 R204c 去重报告拍板 → --apply → 正式入库",
        "R214 六处概念矛盾人工核对修 def（output/R214-概念矛盾检测-2026-12-15.md）",
    ]
    lines += [f"{i}. {p}" for i, p in enumerate(plans, 1)]
    lines.append("")

    # ---- 日志索引 ----
    lines.append("## 日志索引\n")
    for rel in REPORT_LOGS:
        p = ROOT / rel
        if p.exists():
            size_kb = p.stat().st_size / 1024
            lines.append(f"- `{rel}`（{size_kb:.0f} KB，最后写入 "
                         f"{datetime.fromtimestamp(p.stat().st_mtime):%H:%M}）")
    conn.close()

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"加工完成报告-{now:%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写入 {out}")
    print("\n".join(lines[:22]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
