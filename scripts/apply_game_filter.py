#!/usr/bin/env python
"""游戏内容排除：存量回填工具。

背景：知识库 `game` 领域混进了大量游戏实况/攻略/枪械配置（燕云十六声、
FC24 教程、万象棋阵容、使命召唤微调……）。这些对「数码与工具」是噪声，
用户在 2026-12-05 明确要求排除。

口径见 `core/game_filter.py`：
  - 命中技术锚点（显卡/驱动/鼠标/键盘/显示器/内存/DLSS/N卡…）→ 保留
  - 命中玩法词（微调/配枪/阵容/心法/攻略/实况/喜加一…）→ 排除
  - 落在 game 领域又没有技术锚点 → 兜底排除

用法
----
  python scripts/apply_game_filter.py            # 只看清单，不写库（默认）
  python scripts/apply_game_filter.py --apply    # 写库：keep_status='drop'
  python scripts/apply_game_filter.py --apply --reason '我的补充说明'  # 追加理由

写库前自动备份数据库到 backups/。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402
from core.game_filter import (  # noqa: E402
    extract_tags,
    game_content_reason,
    strategy_game_reason,
    in_game_scope,
    score,
)
from plan_structure import classify  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def _tags(title: str) -> list[str]:
    """标题里的 # 话题（与 build_kb / plan_structure 同源口径）。"""
    return extract_tags(title or "")


def load_candidates(conn: sqlite3.Connection) -> list[dict]:
    """取所有未 drop 的条目，带上正文载体。"""
    bodies: dict[str, str] = {}
    for row in conn.execute(
        "select t.native_id, t.text, t.polished from transcripts t "
        " join items i on i.uid = t.uid where t.status='ok'"
    ):
        bodies[row["native_id"]] = ((row["polished"] or "") or (row["text"] or ""))[:800]

    # 摘要：也要参与判定。实测 seq=2949「安琪拉模块教学」的
    # 游戏名只出现在 OCR 与口播里，标题和摘要都没有。
    summaries: dict[str, str] = {}
    for row in conn.execute(
        "select native_id, summary from summaries where status='ok'"
    ):
        summaries[row["native_id"]] = row["summary"] or ""

    out: list[dict] = []
    for row in conn.execute(
        "select uid, native_id, seq, title, media_kind, ocr_text, keep_status, keep_reason "
        " from items where keep_status is null or keep_status != 'drop'"
    ):
        ocr = (row["ocr_text"] or "")
        summary = summaries.get(row["native_id"], "")
        if (row["media_kind"] or "") == "image":
            # 图文：知识全在画面里 → body = OCR
            body = ocr
        else:
            # 视频：摘要 + OCR + 口播，三样都要参与判定
            # （游戏名常只出现在其中一处，见 seq=2949）
            body = " ".join([summary, ocr, bodies.get(row["native_id"], "")])
        out.append({
            "uid": row["uid"],
            "seq": row["seq"],
            "title": row["title"] or "",
            "media_kind": row["media_kind"] or "",
            "body": body[:1500],
            "keep_status": row["keep_status"] or "",
            "keep_reason": row["keep_reason"] or "",
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只出清单）")
    ap.add_argument("--reason", default="", help="追加到排除理由后的补充说明")
    ap.add_argument("--limit", type=int, default=0, help="只看前 N 条")
    ap.add_argument("--out", default="", help="把清单写到文件（md）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)

    rows = load_candidates(conn)
    hits: list[tuple[dict, str]] = []
    kept_game: list[dict] = []
    out_of_scope = 0
    for r in rows:
        title = r["title"]
        # 【2026-12-05】第 1 层：策略/棋类游戏**共现判据**。
        # 这一层不依赖分类器、不依赖作品名——用户反馈「王者万象棋还是被
        # 收录了」查出来的两条（seq=2943/2949）标题里没有游戏名，
        # 作品名匹配（只看标题）匹配不上 → in_game_scope 为假 → 整条规则
        # 被跳过。共现判据正好补这个漏网路径。
        reason = strategy_game_reason(title, _tags(title), r["body"])
        if not reason:
            cls = classify({"tags": _tags(title), "title": title, "desc": title})
            if not in_game_scope(cls["domains"], title, _tags(title), r["body"]):
                out_of_scope += 1
                continue
            reason = game_content_reason(title, _tags(title), r["body"])
        if reason:
            hits.append((r, reason))
        else:
            kept_game.append(r)

    print(f"扫描条目：{len(rows)}")
    print(f"落在游戏范畴：{len(hits) + len(kept_game)}（其余 {out_of_scope} 条不属游戏，不适用本规则）")
    print(f"  → 判定为游戏内容（应排除）：{len(hits)}")
    print(f"  → 保留（技术侧胜出）：{len(kept_game)}")
    print()

    if kept_game:
        print("=== 保留（技术侧胜出）===")
        for r in kept_game:
            s = score(r["title"], _tags(r["title"]), r["body"])
            print(f"  {r['seq']:>5} | tech={s['tech']:>2} game={s['game']:>2} | "
                  f"技术词:{'、'.join(s['tech_hits'][:3]) or '—'} | {r['title'][:52]}")
        print()

    print("=== 排除清单 ===")
    lines = ["| seq | 媒体 | 标题 | 排除理由 |", "|---|---|---|---|"]
    for r, reason in hits:
        print(f"  {r['seq']:>5} | {(r['media_kind'] or '-'):5} | {r['title'][:52]} | {reason}")
        lines.append(
            f"| {r['seq']} | {r['media_kind'] or '-'} | "
            f"{(r['title'] or '').replace('|', '丨')} | {reason} |"
        )

    if args.out:
        out_path = ROOT / args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n清单已写入 {out_path}")

    if not args.apply:
        print("\n（未写库。加 --apply 执行排除）")
        conn.close()
        return

    # 写库前备份（WAL 安全：用 backup API，不用 copy2）
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    target = ROOT / "backups" / f"catalog-{stamp}.sqlite3"
    store.backup_database(DB, target)
    print(f"\n已备份数据库：{target}")

    for r, reason in hits:
        final = reason + (f"；{args.reason}" if args.reason else "")
        conn.execute(
            "update items set keep_status='drop', keep_reason=? where uid=?",
            (final, r["uid"]),
        )
    conn.commit()
    print(f"已排除 {len(hits)} 条（keep_status='drop'）")
    conn.close()


if __name__ == "__main__":
    main()
