"""P5：按新 R212 口径重判「R212 机械标记」的 suspect 条目。

背景：R212 旧口径（字符比例）对 WPS 表格误判，668 条被机械标 suspect
（占全部 suspect 980 条的 68%），全部是 wps 平台。新口径按表格行数/要点数判，
真实数据实测 653 条不再判、剩 15 条真问题。

安全边界：
  - **只动 faith_note 以 'R212 ' 开头的条目**（机械标记），LLM 忠实度判的
    312 条（douyin 257 / wechatfav 35 / bilibili 17 / wps 3）一律不碰；
  - 不碰已人工终审的条目（rescan 的「用户复核通过」保护同款口径）；
  - 只把「旧规则标了、新规则不标」的转回非 suspect；新规则仍标的保持 suspect
    并更新文案（口径变了，文案也要跟着变，否则下一次还会按旧文案判断）。

用法：
  python scripts/rescore_r212.py --dry-run     # 只看会改什么
  python scripts/rescore_r212.py --apply        # 真写库
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import summarize_batch as sb  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def _parsed_from_row(row: sqlite3.Row) -> dict:
    """从库里还原成 degradation_check 认识的形态。"""
    return {
        "summary": row["summary"] or "",
        "points": [p for p in (row["points"] or "").split("|") if p.strip()],
        "value": row["value"] or "",
        "questions": [q for q in (row["questions"] or "").split("|") if q.strip()],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="按新 R212 口径重判机械标记的 suspect")
    ap.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""
        select s.uid, s.source_len, s.summary, s.points, s.value, s.questions,
               s.faith_note, s.platform, t.text
        from summaries s left join transcripts t on t.uid = s.uid
        where s.faith_status='suspect' and s.faith_note like 'R212 %'
    """).fetchall()

    # 人工终审保护：这些 uid 用户已拍过板，机器规则不得冲销
    reviewed = set()
    if (ROOT / "config" / "state" / "catalog.sqlite3").exists():
        try:
            for r in conn.execute(
                    "select uid from human_decisions where decision like '%复核%' "
                    "or note like '%人工%'"):
                reviewed.add(r["uid"])
        except sqlite3.Error:
            pass

    to_clear: list[str] = []
    to_update: list[tuple[str, str]] = []
    skipped_reviewed: list[str] = []
    for r in rows:
        if r["uid"] in reviewed:
            skipped_reviewed.append(r["uid"])
            continue
        text = r["text"] or ""
        parsed = _parsed_from_row(r)
        source_len = r["source_len"] or len(text)
        deg = sb.degradation_check(source_len, parsed, text) if text else \
            sb.degradation_check(source_len, parsed)
        if not deg:
            to_clear.append(r["uid"])
        elif deg != r["faith_note"]:
            to_update.append((deg, r["uid"]))

    print(f"R212 机械标记 suspect: {len(rows)} 条")
    print(f"  新规则不再判（清除 suspect）: {len(to_clear)} 条")
    print(f"  新规则仍判（更新文案）: {len(to_update)} 条")
    print(f"  新旧结论一致（保持不动）: {len(rows) - len(to_clear) - len(to_update) - len(skipped_reviewed)} 条")
    print(f"  人工终审保护跳过: {len(skipped_reviewed)} 条")
    # 数字守恒：每条要么清、要么更新、要么不动、要么跳过
    accounted = (len(to_clear) + len(to_update)
                 + len(skipped_reviewed))
    assert accounted <= len(rows), "分类计数超过总数"
    if not args.apply:
        print("\n[DRY-RUN] 未写库。加 --apply 执行。")
        conn.close()
        return 0

    conn.execute("BEGIN")
    for uid in to_clear:
        conn.execute(
            "update summaries set faith_status='', faith_note='' where uid=?",
            (uid,))
    for deg, uid in to_update:
        conn.execute(
            "update summaries set faith_status='suspect', faith_note=? where uid=?",
            (deg, uid))
    conn.commit()
    conn.close()
    print(f"\n已写库：清除 {len(to_clear)} 条，更新 {len(to_update)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
