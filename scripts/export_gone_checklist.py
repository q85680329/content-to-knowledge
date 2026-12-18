#!/usr/bin/env python
"""导出「离库存档」核对清单（只读，不改库）。

背景：gone_at 的语义是「同步时判断已不在收藏里」，不是「链接 404」。
实测 249 条全部在同一秒批量打标、md 实物 249/249 仍存在、恢复函数
unmark_gone 零调用点——疑似一次性编目重建误伤。此脚本把 249 条按卷
导出成可点链接清单，供人工对着抖音收藏列表核实。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config/state/catalog.sqlite3"
OUT = ROOT / "output" / f"失效收藏核对清单-{datetime.now():%Y-%m-%d}.md"


def main() -> None:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, title, source_url, note_path, gone_at from items"
        " where gone_at is not null and gone_at != '' order by note_path, title"
    ).fetchall()
    conn.close()

    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        folder = Path(r["note_path"]).parent.name if r["note_path"] else "(无路径)"
        groups[folder].append(r)

    lines = [
        "# 离库存档核对清单（原「失效收藏」）",
        "",
        f"> 生成时间：{datetime.now():%Y-%m-%d %H:%M}　|　共 **{len(rows)}** 条（只读导出，库未改动）",
        "> **已处置（2026-12-16）**：用户已拍板批量恢复，249 条 gone_at 已清空、按四态归卷；"
        "卷名「失效收藏」已作废，改为「离库存档」（非链接失效）。本清单仅作历史核对留档，不再代表当前状态。",
        "",
        "## 口径说明（先读）",
        "",
        "- 本项目「失效」= **同步时判断它已不在你的收藏列表里**，不是链接打不开。链接能打开完全正常，两者不矛盾。",
        "- 源码明确不用 404 探测（抖音详情接口被账号级风控封了），实际打标走的是 catalog rebuild 的「扫目录时 md 不在」判据。",
        f"- 这 {len(rows)} 条全部在同一秒批量打标、md 实物全部仍存在、恢复函数零调用点——疑似一次性编目重建误伤，但当时目录实况无日志，无法 100% 证实。",
        "- 真正的 authority 是你抖音账号的收藏列表：下面链接能打开只证明视频还在，不能证明它仍在收藏里。",
        "",
        "## 核对方法",
        "",
        "拿手机打开抖音 → 收藏列表 → 按标题逐条对照。若大部分仍在收藏，即确认误标，再决定是否批量清 `gone_at` 让它们回主卷（批量写库不可逆，需你明确确认）。",
        "",
    ]
    for folder in sorted(groups):
        items = groups[folder]
        lines += [f"## {folder}（{len(items)} 条）", "",
                  "| # | 标题 | 链接 |", "|---|---|---|"]
        for i, r in enumerate(items, 1):
            title = (r["title"] or "").replace("|", "｜").replace("\n", " ")[:60]
            url = r["source_url"] or ""
            lines.append(f"| {i} | {title} | [打开]({url}) |")
        lines.append("")

    lines += [
        "## 未闭环问题",
        "",
        f"- {len(rows)} 条失效标记的真实性待人工核对（本清单就是核对材料）",
        "- `unmark_gone` 零调用点：一旦误标无法自动恢复，需补「重新收藏→自动恢复」链路",
        "- ✅ 卷名「失效收藏」已作废 → 「离库存档」，提示文案已改为「非链接失效」口径",
        "",
        "## 下一轮计划",
        "",
        "1. 你对照收藏列表核实 → 反馈「大部分还在」或「确实取消了」",
        "2. 若确认误标 → 备份库 → 批量清 gone_at → 重建 vault → selfcheck 验证",
        "3. 补 unmark_gone 调用点 + 卷名说明，防止再发生",
    ]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"导出 {len(rows)} 条 → {OUT.relative_to(ROOT)}（{len(groups)} 个卷）")


if __name__ == "__main__":
    main()
