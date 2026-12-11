#!/usr/bin/env python
"""排查「应排除却仍在库」的游戏条目（真漏网），并列出边界擦边项。

分两张表：
1. **漏网表**：game 分 > tech 分 且 tech 分极低（≤2，说明内容主体不是技术）
   —— 这些条目按规则本该排除，却仍在库，必须查清为什么漏掉。
2. **边界表**：tech 分和 game 分都够高（两边都站得住）—— 需要人工拍板。

ima 没有删除接口，投进去就是永久的，所以这两张表都要人工过一遍。
本脚本只读，不改库。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.game_filter import matched_works, score  # noqa: E402
from core.textutil import extract_tags  # noqa: E402
from core import store  # noqa: E402  进卷口径唯一来源（A17）

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "docs" / "game-boundary-review.md"

# 明确的电子游戏强语境词（不含「3a/玩家/主机/福利」这类会误伤非游戏内容的泛词）
STRONG_CTX = (
    "游戏", "steam", "手游", "端游", "电竞", "fps", "攻略", "实况", "试玩",
    "通关", "上分", "开黑", "xgp", "epic", "ps5", "xbox", "单机游戏",
    "游戏实况", "游戏攻略", "游戏教学", "游戏推荐", "游戏资讯",
)

# 高特异玩法词：只有游戏攻略才会出现，非游戏内容几乎不出现。
# 漏网表只认这批词——用宽泛语境词（攻略/玩法/福利）会误召回 50+ 条
# 旅游攻略、护肤攻略、吉他教程，文档就废了。
HOT_GAMEPLAY = (
    "抽卡", "卡池", "羁绊", "心法", "武学", "奇术", "铭牌", "通行证", "战令",
    "开荒", "配枪", "枪配", "刷枪", "微调", "霰弹枪", "突击步枪", "冲锋枪",
    "狙击枪", "弹匣", "压枪", "无后座力", "灵敏度", "落地成盒",
    "阵型", "战术板", "守门", "点球", "任意球", "角球", "国家队", "经理模式",
    "外援", "射手", "前锋", "后卫", "进球",
    "喜加一", "白嫖", "兑换码", "兑换口令", "游戏选项", "游戏设置",
)


def ctx_words(title: str, body: str) -> list[str]:
    blob = (title + " " + (body or "")[:600]).lower()
    return [w for w in STRONG_CTX if w in blob]


def main() -> int:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.seq, i.title, t.text as body, s.summary "
        "from items i "
        "left join transcripts t on t.uid = i.uid "
        "left join summaries s on s.uid = i.uid "
        "where " + store.in_volume_where('i')
    ).fetchall()
    conn.close()

    leaks, edges = [], []
    for r in rows:
        title = r["title"] or ""
        tags = extract_tags(title)
        body = r["body"] or ""
        s = score(title, tags, body)
        works = matched_works(title) or matched_works(" ".join(tags))
        ctx = ctx_words(title, body)
        if not ctx and not works:
            continue
        row = {
            "seq": r["seq"], "title": title,
            "summary": (r["summary"] or "")[:180],
            "works": works, "ctx": ctx[:5],
            "hot": [w for w in HOT_GAMEPLAY if w in (title + " " + body)],
            "tech": s["tech"], "game": s["game"],
            "tech_hits": s["tech_hits"][:6],
            "game_hits": s["game_hits"][:6],
        }
        # 漏网：命中高特异玩法词 ≥2 且技术锚点几乎为零 → 内容主体是游戏
        if len(row["hot"]) >= 2 and s["tech"] <= 2:
            leaks.append(row)
        # 边界：两边都有分量 → 需要人工拍板
        elif s["tech"] >= 4 and s["game"] >= 2:
            edges.append(row)

    lines = [
        "# 游戏内容排查 · 人工确认清单",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "## 一、漏网表（按规则本该排除，却仍在库）",
        "",
        f"**{len(leaks)} 条**。判定条件：命中 ≥2 个高特异玩法词"
        "（抽卡/阵容/配枪/阵型/喜加一…，非游戏内容几乎不出现），"
        "且技术锚点几乎为零（≤2 分）——内容主体是游戏本身。",
        "",
        "> ⚠️ **下面这些是已知误报，不用管**：",
        "> - 命中「国家队/前锋/射手/进球/阵型」的 → 真实**足球**内容，"
        "属「体育与竞技」分类，不在电子游戏范畴。",
        "> - 命中「抽卡/卡池/白嫖」的 → AI 工具文案里的比喻用词。",
        "> - 命中「微调」的 → AI 的 fine-tuning（微调大模型），是真技术术语。",
        "",
        "| 编号 | 标题 | 命中作品名 | 高特异玩法词 | 分数 tech/game |",
        "|---|---|---|---|---|",
    ]
    for h in leaks:
        t = h["title"].replace("|", "｜")[:56]
        lines.append(
            f"| {h['seq']} | {t} | {'、'.join(h['works']) or '—'} | "
            f"{'、'.join(h['hot'][:6])} | {h['tech']} / {h['game']} |"
        )

    lines += [
        "",
        "## 二、边界表（两边都站得住，需要你拍板）",
        "",
        f"**{len(edges)} 条**。这些内容主体是硬件/驱动/画质调优（技术分 ≥ 4），"
        "但标题或正文带游戏作品名/语境词。",
        "",
        "**我的判定：全部保留。** 理由分三类——",
        "",
        "| 类型 | 条目 | 为什么该留 |",
        "|---|---|---|",
        "| 画面/画质原理 | 163、2627、2259 | 讲的是材质纹理/各向异性过滤/色彩增强"
        "与显存、显示器的关系，是图形学知识，与玩哪个游戏无关 |",
        "| 显卡/系统调优 | 1708、2435、2520、2594、2670、2791、2886 | "
        "讲的是 N 卡控制面板、DLSS、HDR 校准、驱动版本——跨游戏通用 |",
        "| 硬件本体 | 78、2236、2620 | 鼠标测试、声卡调试、桌搭美化 |",
        "| 桌搭/系统 | 159、2526 | 桌搭展示、Windows 优化工具 |",
        "",
        "> ⚠️ 一条补充：这里的边界口径是——**讲「怎么玩这个游戏」排除，"
        "讲「用显卡/系统怎么把这个游戏调好」保留**。",
        "> 你点名要排除的 FC24「基础设置教程」属前者（游戏内分辨率/按键/画质选项怎么配），"
        "已排除；本表属后者。",
        "",
        "**如果你认为其中某条该排除**，告诉我编号，我用 "
        "`apply_game_filter.py --apply` 统一处理。",
        "",
        "| 编号 | 标题 | 命中作品名 | 技术锚点 | 分数 tech/game | 我的判定 |",
        "|---|---|---|---|---|---|",
    ]
    for h in edges:
        t = h["title"].replace("|", "｜")[:50]
        lines.append(
            f"| {h['seq']} | {t} | {'、'.join(h['works']) or '—'} | "
            f"{'、'.join(h['tech_hits']) or '—'} | {h['tech']} / {h['game']} | 保留 |"
        )

    lines += ["", "## 三、逐条摘要（漏网表）", ""]
    for h in leaks:
        lines += [
            f"### {h['seq']}｜{h['title'][:70]}",
            "",
            f"- 作品名：{'、'.join(h['works']) or '—'}　"
            f"语境词：{'、'.join(h['ctx']) or '—'}",
            f"- 分数：tech={h['tech']} / game={h['game']}　"
            f"技术锚点：{'、'.join(h['tech_hits']) or '—'}　"
            f"游戏词：{'、'.join(h['game_hits']) or '—'}",
            f"- 摘要：{h['summary'] or '（无）'}",
            "",
        ]

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"漏网 {len(leaks)} 条 / 边界 {len(edges)} 条 → {OUT}\n")
    print("=== 漏网表 ===")
    for h in leaks:
        print(f"  {h['seq']}  tech={h['tech']} game={h['game']}  "
              f"{'、'.join(h['works']) or '-'}  {h['title'][:52]}")
    print("\n=== 边界表 ===")
    for h in edges:
        print(f"  {h['seq']}  tech={h['tech']} game={h['game']}  "
              f"{'、'.join(h['works']) or '-'}  {h['title'][:52]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
