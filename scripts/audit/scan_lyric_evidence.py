#!/usr/bin/env python3
"""审计：BGM 唱词混入口播证据的只读扫描（R71 留观工具，2026-12-11）。

背景：弹奏/音乐视频的 BGM 歌词会被 whisper 合法转进 transcripts.text。
证据口径（speech_evidence_chars）数的是转写全文——理论上歌词可让纯演奏
条目混过 40 字门槛、摘要引用歌词当事实。detect_segments 有意放行唱段
（「孤立的低分段常是正常的唱段」），所以只能事后文本探测。

本脚本**只读、只报可疑、不写库、不接判定链**——0 实际案例阶段，
接入判定链只会为不存在的问题制造误伤（先例：拨片口诀「下上下下上下」
被朴素重复正则误报为歌词形态）。

探测规则（保守两则 + 风险量化）：
  A. 音乐符号 ♪ ♫ 出现即报；
  B. 同一 2~8 字短语连续重复 ≥3 次、且重复覆盖 ≥40% 全文（副歌特征）。

风险量化：对每条可疑，剥掉可疑文本后重算口播有效字，标注
「剥词后是否跌出 40 字门槛」——跌出的才是真正靠歌词撑证据的条目。

用法：
  python scripts/audit/scan_lyric_evidence.py            # 全库 alive
  python scripts/audit/scan_lyric_evidence.py --limit 50 # 限条数
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.hallucination import effective_chars, strip_boilerplate  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"

_MUSIC_NOTE = re.compile(r"[♪♫♬]")
# 连续重复短语：2~8 字块至少连打 3 次
_REPEAT = re.compile(r"(.{2,8}?)\1{2,}")


def suspicious_reasons(text: str) -> list[str]:
    """返回可疑原因清单；空清单 = 未见歌词形态。"""
    reasons: list[str] = []
    if _MUSIC_NOTE.search(text):
        reasons.append("音乐符号")
    total = len(text.strip())
    if total >= 20:
        covered = sum(len(m.group(0)) for m in _REPEAT.finditer(text))
        if covered / total >= 0.4:
            hits = {m.group(1) for m in _REPEAT.finditer(text)}
            reasons.append(f"短语重复覆盖{covered * 100 // total}%（{'、'.join(list(hits)[:3])}）")
    return reasons


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    sql = """
        select i.uid, i.native_id, i.title, i.decision_layer, i.decision_status,
               t.chars, t.text
        from items i join transcripts t on t.uid = i.uid
        where t.status = 'ok' and t.chars > 0
          and (i.gone_at is null or i.gone_at = '')
    """
    if args.limit:
        sql += f" limit {args.limit}"
    rows = conn.execute(sql).fetchall()

    n_sus = 0
    n_prop = 0
    for r in rows:
        raw = r["text"] or ""
        reasons = suspicious_reasons(raw)
        if not reasons:
            continue
        n_sus += 1
        # 风险量化：剥掉被重复短语占掉的文本后，口播有效字是否还过 40
        cleaned = _REPEAT.sub(lambda m: m.group(1), raw)
        cleaned = _MUSIC_NOTE.sub("", cleaned)
        full_eff = effective_chars(strip_boilerplate(raw)[0])
        clean_eff = effective_chars(strip_boilerplate(cleaned)[0])
        props = full_eff >= 40 > clean_eff
        n_prop += props
        print(f"{r['native_id']} {r['decision_layer']}/{r['decision_status']} "
              f"原始{r['chars']}字 有效{full_eff}→剥后{clean_eff} "
              f"{'【靠歌词撑证据】' if props else ''}| {(r['title'] or '')[:22]} "
              f"| {'; '.join(reasons)}")

    print()
    print(f"扫描 {len(rows)} 条 ok 转录：可疑 {n_sus} 条，其中剥词后跌出 40 字门槛（真靠歌词撑证据）{n_prop} 条")


if __name__ == "__main__":
    main()
