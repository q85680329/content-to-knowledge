#!/usr/bin/env python
"""一次性数据修复：清理阻塞守护的空转与无效质检状态。

背景（2026-12-04 自检发现）
--------------------------
scripts/selfcheck.py 报出三类遗留问题，它们会让守护永远等不到「全部完成」：

B3 无转录却有待检摘要（5 条）
    这些条目的 transcripts.status 是 skipped_no_video / empty（没有正文），
    但 summaries 里躺着早期生成的摘要。忠实度抽检永远选不到它们
    （pick 要求 join 到 chars>0 的转录），待检计数卡死 → 守护每轮都认为
    还有活干 → 空转到退出为止。
    处理：删除这些无正文条目的摘要（它们本来也进不了知识库正文）。

B4 drop 条目却处于待检状态（202 条）
    keep_status='drop' 的条目已被价值过滤剔除，不会进知识库，
    却在忠实度抽检的待检计数里占着位置。处理：直接标 ok（跳过质检），
    不删数据——审计时仍能查到它们曾经被审过。

B6 suspect 的 halluc_note 不是带 flags 的合法 JSON（3 条）
    早期有人把 '原JSON；补充说明' 拼在一起存，面板按 JSON 解析会失败，
    人工复核时看不到任何疑点。处理：解析出 flags 并把补充说明并入 flags。

只改这三个字段，不碰正文。默认 dry-run，加 --apply 才写库。
用法：python scripts/fix_state_anomalies.py [--apply]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
sys.stdout.reconfigure(encoding="utf-8")


def fix_b3(conn: sqlite3.Connection, apply: bool) -> int:
    """无正文的条目不该有摘要：删除。"""
    rows = conn.execute(
        """
        select s.uid, s.summary from summaries s
        where s.status='ok'
          and not exists (
              select 1 from transcripts t
              where t.uid=s.uid and t.status='ok' and t.chars>0)
        """
    ).fetchall()
    for row in rows:
        if apply:
            conn.execute("delete from summaries where uid=?", (row["uid"],))
    print(f"B3 无正文的摘要：{len(rows)} 条" + ("（已删除）" if apply else "（dry-run）"))
    return len(rows)


def fix_b4(conn: sqlite3.Connection, apply: bool) -> int:
    """drop 条目的待检摘要：标 ok 并注明跳过原因。"""
    rows = conn.execute(
        """
        select s.uid from summaries s join items i on i.uid=s.uid
        where s.status='ok' and i.keep_status='drop'
          and (s.faith_status='' or s.faith_status is null)
        """
    ).fetchall()
    for row in rows:
        if apply:
            conn.execute(
                "update summaries set faith_status='ok', faith_note=? where uid=?",
                ("条目已按价值过滤丢弃，无需忠实度抽检", row["uid"]),
            )
    print(f"B4 drop 条目的待检摘要：{len(rows)} 条"
          + ("（已标 ok 跳过）" if apply else "（dry-run）"))
    return len(rows)


def fix_b6(conn: sqlite3.Connection, apply: bool) -> int:
    """halluc_note 非法 JSON：解析出 flags，补充说明并入 flags。"""
    rows = conn.execute(
        """
        select uid, halluc_note from transcripts
        where halluc_status='suspect' and trim(coalesce(halluc_note,''))!=''
        """
    ).fetchall()
    fixed = 0
    for row in rows:
        raw = row["halluc_note"]
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("flags"):
                continue          # 已是合法格式
        except (json.JSONDecodeError, TypeError):
            obj = None
        # 形如 '{"flags": [], "review": []}；补充说明' —— 拆开重组
        flags: list[str] = []
        review: list[str] = []
        if isinstance(obj, dict):
            flags = [str(f) for f in (obj.get("flags") or [])]
            review = [str(r) for r in (obj.get("review") or [])]
        head, _, tail = raw.partition("；")
        if not flags:
            try:
                parsed_head = json.loads(head)
                if isinstance(parsed_head, dict):
                    flags = [str(f) for f in (parsed_head.get("flags") or [])]
                    review = [str(r) for r in (parsed_head.get("review") or [])]
            except (json.JSONDecodeError, TypeError):
                pass
        if tail.strip():
            flags.append(tail.strip())
        if not flags:
            flags = ["转录疑似幻觉（原始记录无法解析）"]
        merged = json.dumps({"flags": flags, "review": review[:6]}, ensure_ascii=False)
        if apply:
            conn.execute(
                "update transcripts set halluc_note=? where uid=?", (merged, row["uid"])
            )
        fixed += 1
        print(f"  修复 {row['uid']}: {merged[:120]}")
    print(f"B6 非法 JSON 的 halluc_note：{fixed} 条"
          + ("（已修复）" if apply else "（dry-run）"))
    return fixed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        print(f"{'应用修复' if args.apply else 'DRY-RUN（未写库）'}：{DB}\n")
        fix_b3(conn, args.apply)
        fix_b4(conn, args.apply)
        fix_b6(conn, args.apply)
        if args.apply:
            conn.commit()
            print("\n已提交。")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
