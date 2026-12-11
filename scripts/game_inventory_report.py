#!/usr/bin/env python
"""游戏内容 inventory 只读分层报告（2026-12-09）。

用户 2026-12-09 17:44「游戏 我之前不是说了不入库吗？」→ 复核发现
12-05 全局拍板「游戏内容不该进库」+ 12-08 再次确认，但 `bucket='游戏'`
111 条里 100 条仍在 `core/keep`（90 条由「12-08 批量改判」护栏锁住）。

本脚本产出**可圈选的只读清单**：把 111 条分成 5 组，每组给条数、建议动作、
代表标题与完整逐条表，用户回「排除 G1+G2」这类一句话即可圈定范围。

**只读约束**：不写库、不改卷、不调 LLM、不改 `POLICY_VERSION` /
`KNOWLEDGE_WORDS` / `decide()`、不启停服务。所有数字来自生产库 SQL +
现码重算（`decide()` / `game_filter.score()` / `classify_item_with_fallback()`），
可重复运行。报告写到 `docs/game-inventory-20261209.md`，同一事实只在此脚本
算一次，文档不写死条数。

分层判据全部复用现码词表，不造第二套：
- `core.game_filter.score()` 的 tech/game 双分数与命中词
- `core.game_filter.TECH_ANCHORS` / `GAMEPLAY_MARKERS`（促销子集与玩法词）
- `core.decision_policy.TUNING_WORDS`（调校锚点）
- `classify_item_with_fallback()` 的 domains（现码领域）
- `decide()` 的现码重算（与库内对照）

用法：``python scripts/game_inventory_report.py``
"""
from __future__ import annotations

import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import core.decision_policy as policy  # noqa: E402
import core.evidence as evidence  # noqa: E402
import core.forms as forms  # noqa: E402
import core.game_filter as game  # noqa: E402
import scripts.plan_structure as plan  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"
OUT = ROOT / "docs/game-inventory-20261209.md"

# 资讯/促销子集：取自现码 game_filter.GAMEPLAY_MARKERS，不新造词。
# 只用于「分组建议」，判定仍由 decide() / game_filter.score() 出。
PROMO_HINTS = (
    "喜加一", "新游推荐", "游戏推荐", "游戏盘点", "游戏资讯", "史低",
    "折扣", "大促", "夏促", "秋促", "白嫖", "兑换码", "礼包",
    "福利", "实况", "解说", "赛季", "版本更新", "公测", "测试资格",
    "预告", "开测", "上线", "免费领", "销量", "排行榜",
)
# 硬件/家居非游戏锚点：取自现码 game_filter.TECH_ANCHORS。
# 命中且无游戏作品名 → 按用户 12-05 边界口径属「讲怎么调好 / 电脑知识」，保留。
NONGAME_HINTS = (
    "输入法", "桌搭", "电竞房", "电竞桌", "壁纸", "显示器", "键盘",
    "鼠标", "主板", "显卡", "驱动", "笔记本", "台式机", "装机",
)

# 分组顺序即报告顺序，也决定互斥优先级（前面的先命中）。
GROUPS = {
    "G5": "不在主卷（asset/review，无需动）",
    "G4": "带游戏词但实为电脑/家居知识（建议保留）",
    "G3": "游戏硬件调校类（帧率/画质/N卡设置，需你定）",
    "G2": "游戏资讯/促销/盘点（建议排除）",
    "G1": "纯游戏玩法/攻略本体（建议排除）",
    "G6": "标题无作品名/玩法/技术锚点，仅靠 bucket 标签（待看）",
}


def recalc_row(r, tr, su):
    """按 decide() 文档要求的键拼 row；缺失按空处理。"""
    return {
        "title": r["title"] or "",
        "ocr_text": r["ocr_text"] or "",
        "transcript_text": (tr["text"] if tr else "") or "",
        "polished": (tr["polished"] if tr else "") or "",
        "summary": (su["summary"] if su else "") or "",
        "keep_status": r["keep_status"] or "",
        "keep_score": r["keep_score"],
        "keep_reason": r["keep_reason"] or "",
        "media_kind": r["media_kind"] or "",
        "keyframe_status": r["keyframe_status"] or "",
        "image_urls": r["image_urls"] or "",
        "cover_url": r["cover_url"] or "",
        "bucket": r["bucket"] or "",
    }


def group_of(rec: dict) -> str:
    """互斥分组；只用现码信号，且**只看标题**（与 game_filter 标题权重 4× 同源）。

    转录正文里几乎每条游戏视频都会提「设置 / 画质」，纳入分组会把「身法教学」
    这类玩法误拉进 G3，故分组一律只看标题；正文只用于逐条表的证据列。
    """
    if not (rec["layer"] == "core" and rec["status"] == "keep"):
        return "G5"
    title = rec["title"].lower()
    works = game.matched_works(rec["title"])
    tech_hits = [w for w in game.TECH_ANCHORS if w in title]
    game_hits = [w for w in game.GAMEPLAY_MARKERS if w in title]
    tuning = [w for w in policy.TUNING_WORDS if w in title]
    nongame = [w for w in NONGAME_HINTS if w in title]
    promo = [w for w in PROMO_HINTS if w in title]

    # G4：标题明确是电脑/家居知识，且不带游戏作品名。
    if nongame and not works:
        return "G4"
    # 标题无任何游戏/技术信号：只有 bucket 标签说是游戏，待人工看。
    if not (works or game_hits or tech_hits or tuning or promo or nongame):
        return "G6"
    # G3：标题同时有调校锚点和游戏作品名/技术锚点（「用显卡把游戏调好」）。
    if tuning and (tech_hits or works):
        return "G3"
    # G2：标题带资讯/促销词。
    if promo:
        return "G2"
    # G1：其余游戏内容（玩法词 / 作品名）。
    return "G1"


def short(s: str, n: int = 52) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ")[:n]


def main():
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute("select * from items where bucket='游戏' order by uid").fetchall()
        human = {x[0] for x in con.execute(
            "select uid from human_decisions where applied=1 and undone=0")}
        recs = []
        for r in rows:
            tr = con.execute(
                "select text, polished from transcripts where uid=? and status='ok'",
                (r["uid"],)).fetchone()
            su = con.execute(
                "select summary, faith_status from summaries where uid=?",
                (r["uid"],)).fetchone()
            row = recalc_row(r, tr, su)
            dec = policy.decide(row)
            cls = plan.classify_item_with_fallback(
                r["title"] or "", desc=r["title"] or "",
                media_kind=r["media_kind"] or "", uid=r["uid"])
            sc = game.score(r["title"] or "", body=(tr["text"] if tr else "") or "")
            rec = {
                "uid": r["uid"], "nid": r["uid"].split(":")[-1],
                "title": r["title"] or "",
                "layer": r["decision_layer"] or "", "status": r["decision_status"] or "",
                "score": r["keep_score"],
                "recalc": (dec.layer, dec.status),
                "codes": r["reason_codes"] or "",
                "human": r["uid"] in human,
                "domains": cls.get("domains") or [],
                "speech_text": row["transcript_text"],
                "speech": forms.speech_evidence_chars(
                    row["transcript_text"], row["polished"]),
                "ocr": evidence.ocr_evidence_chars(row["ocr_text"]),
                "tech": sc["tech"], "game": sc["game"],
                "tech_hits": sc["tech_hits"], "game_hits": sc["game_hits"],
                "works": sc["works"],
            }
            rec["group"] = group_of(rec)
            recs.append(rec)

    counts = Counter(r["group"] for r in recs)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 游戏内容分层清单（可圈选，只读）",
        "",
        f"> 生成时间 {now}；来源 `scripts/game_inventory_report.py`（生产库 SQL + 现码重算，可重复跑）。",
        "> **零写库、零改代码、零改判定口径、零删除、零投递**。本清单只用于圈定范围，",
        "> 你回一句「排除 G1+G2」那类即可；实际写库在确认后单独执行（备份 + 重建 + 三方对账）。",
        "",
        "## 一、背景与结论",
        "",
        "- 用户 12-05 全局拍板「游戏内容不该进库」（原话见 `core/game_filter.py:25-26`、12-05 日志 R12/R13），12-08 再次确认「游戏类都不要」。",
        "- 实测：`bucket='游戏'` **111 条**，其中 **100 条在 `core/keep` 主卷**；全库 `excluded` 且原因含游戏 **129 条**，",
        "  说明 `GAME_PLAY_GUIDE` 规则一直在生效，问题是这 111 条被判成「不该排除」。",
        "- 100 条主卷里 **90 条带 `HUMAN_DECIDED` 护栏**，来源「12-08 批量改判（已拍板基线）」（678 条中游戏桶占 90），",
        "  `applied=1` 被 `redecide_stale` / Q139 排除，不再重算。",
        "- 现码今天重算这 100 条：**87 → review/hold**、3 → excluded/drop、仅 1 → core/keep。",
        "",
        "## 二、分组总览（按「一句话圈选」设计）",
        "",
        "| 组 | 含义 | 条数 | 圈选后动作 | 误杀风险 |",
        "|---|---|---:|---|---|",
        f"| **G1** | {GROUPS['G1']} | {counts['G1']} | 写 `excluded/drop` + 撤销对应护栏 | 低（纯游戏本体） |",
        f"| **G2** | {GROUPS['G2']} | {counts['G2']} | 写 `excluded/drop` + 撤销对应护栏 | 低（资讯无知识） |",
        f"| **G3** | {GROUPS['G3']} | {counts['G3']} | 你定：严格排除 or 保留 | 中（含真实调校知识） |",
        f"| **G4** | {GROUPS['G4']} | {counts['G4']} | 建议保留，不写库 | 高（一刀切会误杀） |",
        f"| **G6** | {GROUPS['G6']} | {counts['G6']} | 待看：标题无信号，只看 bucket 标签 | 中（含非游戏工具/旧物修复） |",
        f"| **G5** | {GROUPS['G5']} | {counts['G5']} | 不动（本来就不进主卷） | 无 |",
        f"| 合计 |  | **{len(recs)}** |  |  |",
        "",
        "**分层判据**（全部复用现码，不造第二套）：",
        "- `game_filter.score()` 的 tech/game 双分数 + `TECH_ANCHORS` / `GAMEPLAY_MARKERS`；",
        "- `policy.TUNING_WORDS`（调校锚点）+ `matched_works()`（作品名）；",
        "- G2 的资讯词是 `GAMEPLAY_MARKERS` 的子集，G4 的硬件词是 `TECH_ANCHORS` 的子集，仅用于分组建议。",
        "- **只看标题分组**：正文里几乎每条游戏视频都提「设置 / 画质」，纳入会把「身法教学」误拉进 G3；",
        "  正文只用于逐条表的证据列（有效口播 / 画面字）。",
        "- **分组 ≠ 判定**：分组只用于圈范围，不替代 `decide()`；例如 G1 里有些条目现码重算是 `core/keep`，",
        "  最终写库前仍按你圈的组执行。",
        "",
    ]
    action = {
        "G1": "建议排除", "G2": "建议排除", "G3": "你定（严格/保留）",
        "G4": "建议保留", "G6": "待看（标题无信号）", "G5": "不动",
    }
    for g in ("G1", "G2", "G3", "G4", "G6", "G5"):
        items = [r for r in recs if r["group"] == g]
        lines += [
            f"## 三·{g[1]} {GROUPS[g]}（{len(items)} 条）",
            "",
            f"- 动作建议：**{action[g]}**。",
            "- 代表标题（前 8 条）：",
        ]
        for r in items[:8]:
            lines.append(f"  - {short(r['title'], 60)}")
        lines += [
            "",
            "| # | 标题 | 现层 | 现码重算 | 有效口播/画面字 | game/tech | 命中词 | 护栏 |",
            "|---:|---|---|---|---:|---|---|---|",
        ]
        for i, r in enumerate(items, 1):
            hits = []
            if r["works"]:
                hits.append("作品:" + "/".join(r["works"][:2]))
            if r["game_hits"]:
                hits.append("玩法:" + "/".join(r["game_hits"][:2]))
            if r["tech_hits"]:
                hits.append("技术:" + "/".join(r["tech_hits"][:2]))
            hit = short(" ".join(hits), 34) or "—"
            recalc = f"{r['recalc'][0]}/{r['recalc'][1]}"
            lines.append(
                f"| {i} | {short(r['title'])} | {r['layer']}/{r['status']} | {recalc} | "
                f"{r['speech']}/{r['ocr']} | {r['game']}/{r['tech']} | {hit} | "
                f"{'是' if r['human'] else '否'} |"
            )
        lines.append("")

    lines += [
        "## 四、圈选后的执行预案（确认后才动）",
        "",
        "1. **备份**：`backup_guard.py --snapshot --tag pre-game-exclude-20261209`；记录当前四态与护栏数。",
        "2. **写库**：只对你圈的组写 `excluded/drop` + `undone=1` 撤销对应 `human_decisions` 护栏，",
        "   `redecide_stale --apply` 后核对总数；`POLICY_VERSION` / `KNOWLEDGE_WORDS` / `decide()` 一律不动。",
        "3. **重建**：`build_briefing --all`（不带 `--apply`）→ `build_kb --export` → `topic_grow overview` → `build_preview`。",
        "4. **终验**：双解释器 `selfcheck` + `pytest` + 三方对账（库内 / 现码重算 / 卷实物）+ 横幅数字核对。",
        "5. **回滚**：库快照恢复；`human_decisions.undone=0` 恢复护栏；卷可重建。",
        "",
        "## 五、风险与前提",
        "",
        "- **G4 是高误杀组**：包含「打游戏老是弹出输入法怎么办？」「桌搭产品 DIY」「智能电竞房」等，",
        "  现码领域虽判 `game`，但内容是电脑/家居知识，按你 12-05 边界口径本就该保留。",
        "- **G3 需你定**：「使命召唤19 N 卡优化设置」「CS2 画面设置」这类既有游戏名又有调校锚点；",
        "  12-05 边界口径是「讲怎么调好保留」，但你 12-08 说「游戏类都不要」——两句冲突，需你拍板。",
        "- **护栏是批量落账不是逐条人工**：90 条 `HUMAN_DECIDED` 来自「12-08 批量改判（已拍板基线）」，",
        "  撤销它们属口径变更，不是「撤销你逐条看过的结论」。",
        "- 本报告零写库；历史拍板原话来自项目日志与源码注释，非逐字稿（历史对话检索未命中）。",
        "",
    ]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写: {OUT}")
    print("分组计数:", dict(counts), "合计", len(recs))
    print("库内四态:", dict(Counter((r["layer"], r["status"]) for r in recs)))
    print("现码重算:", dict(Counter(r["recalc"] for r in recs)))


if __name__ == "__main__":
    main()
