#!/usr/bin/env python
"""清洗转录**尾部**的 ASR 卡带（R244，2026-12-18）。

## 为什么需要这个脚本

实测 `bilibili:BV1MG41127Po`「这样做PPT封面，肯定让领导眼前一亮！」：
正文 500 字是一份**完整的 PPT 封面教程**（选形状→组合→复制→填充背景→
加阴影→加动画→设延迟），卡带「读完了」×10 只占**末尾 53 字（9%）**。

但因为这个标记，`scripts/build_kb.py` 会把它**隔离进 29-待复核卷**——
一条好内容因为结尾的噪声被踢出主卷。而尾部噪声是**可以确定的垃圾**：
音频收尾时的 ASR 复读，洗掉比隔离划算。

## 做了什么

对每条 `transcripts.halluc_status='suspect'` 且正文尾部命中「短语循环」的条目：

1. `core.hallucination.trim_repeat_tail()` 截掉尾部卡带（含复读变体）；
2. 同步清洗 `polished`（**送进摘要的正文就是它**）与 `ts_segments` 尾段；
3. 更新 `chars`；
4. `halluc_status` → `clean`，`halluc_note` 写清洗说明（留痕，不是人工终审）；
5. `summaries.needs_rewrite=1` → 守护下一轮按**新正文**重新摘要，
   避免摘要里留着旧尾巴；
6. `store.set_app_state(conn, "needs_rebuild", uid)` → 卷重建，条目回主卷。

## 安全边界

- **默认 dry-run**，只出清单；`--apply` 才写库。
- `--apply` 前必须已有备份（`scripts/backup_guard.py --snapshot --tag pre-r244-asr-tail`），
  缺备份直接拒绝执行——转录正文改写不可逆。
- 只动**尾部**循环段：中间循环可能是作者真的重复讲，洗掉会丢信息。
- 截掉量有上限（240 字 / 至少保留 60% 正文），超限不动。
- 原文 < 40 字不动（那种整条都是循环，删了等于删条目）。

用法
----
    python scripts/clean_asr_tail.py                # dry-run，出清单
    python scripts/clean_asr_tail.py --apply        # 真写库（需先备份）
    python scripts/clean_asr_tail.py --limit 5      # 只看前 5 条
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.hallucination import trim_repeat_tail  # noqa: E402
from core import store  # noqa: E402  R266：needs_rewrite 打标记走单一真相源

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_DIR = ROOT / "config" / "state" / "backups"
REQUIRED_BACKUP_TAG = "pre-r244-asr-tail"


def _has_backup() -> Path | None:
    """找本次操作的备份；找不到就拒绝 --apply。"""
    if not BACKUP_DIR.exists():
        return None
    hits = sorted(BACKUP_DIR.glob(f"*{REQUIRED_BACKUP_TAG}*.sqlite3"))
    return hits[-1] if hits else None


def _clean_segments(raw: str, keep_before: int) -> str:
    """删掉时间戳落在被截掉位置之后的分段。

    ts_segments 形如 [[start, end, "text"], ...]。被截掉的尾巴对应的分段
    一并去掉，避免「时间轴」与正文对不上（阅读器按 ts_segments 逐句高亮）。
    """
    if not raw:
        return raw
    try:
        segs = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(segs, list):
        return raw
    kept = [s for s in segs
            if isinstance(s, (list, tuple)) and len(s) >= 3
            and float(s[1]) <= keep_before + 1.0]
    return json.dumps(kept, ensure_ascii=False)


def main() -> int:
    ap = argparse.ArgumentParser(description="清洗转录尾部 ASR 卡带（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真写库（需先备份）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    sql = ("select t.uid, t.native_id, t.text, t.polished, t.chars, t.ts_segments,"
           " t.halluc_status, t.halluc_note, i.title, i.decision_layer, i.decision_status"
           " from transcripts t join items i on i.uid = t.uid"
           " where t.status='ok' and t.halluc_status='suspect' and coalesce(t.text,'')!=''")
    rows = conn.execute(sql).fetchall()

    plan: list[dict] = []
    for r in rows:
        cleaned, note = trim_repeat_tail(r["text"] or "")
        if not note:
            continue
        p_cleaned, p_note = trim_repeat_tail(r["polished"] or "")
        plan.append({
            "uid": r["uid"],
            "native_id": r["native_id"],
            "title": (r["title"] or "")[:40],
            "layer": f"{r['decision_layer']}/{r['decision_status']}",
            "old_chars": r["chars"] or 0,
            "new_chars": len(cleaned),
            "note": note,
            "polished_note": p_note,
            "text": cleaned,
            "polished": p_cleaned,
            "ts_segments": _clean_segments(r["ts_segments"] or "", len(cleaned)),
        })
    if args.limit:
        plan = plan[:args.limit]

    print(f"尾部 ASR 卡带清洗：命中 {len(plan)} 条 / 扫描 suspect {len(rows)} 条")
    for p in plan:
        print(f"  {p['uid'][:36]:38s} {p['layer']:14s} {p['old_chars']:5d}→{p['new_chars']:<5d} "
              f"| {(p['title'] or '')[:26]:28s} | {p['note']}")

    if not plan:
        print("没有可清洗的尾部卡带")
        conn.close()
        return 0

    if not args.apply:
        print("\n这是 dry-run。确认无误后先备份，再加 --apply 写库。")
        print(f"备份命令：python scripts/backup_guard.py --snapshot --tag {REQUIRED_BACKUP_TAG}")
        conn.close()
        return 0

    backup = _has_backup()
    if backup is None:
        print(f"✗ 没找到带 {REQUIRED_BACKUP_TAG} 标签的备份，拒绝写库"
              f"（转录正文改写不可逆）。")
        print(f"先跑：python scripts/backup_guard.py --snapshot --tag {REQUIRED_BACKUP_TAG}")
        conn.close()
        return 2

    from core import store

    now = datetime.now().isoformat(timespec="seconds")
    for p in plan:
        conn.execute(
            "update transcripts set text=?, polished=?, chars=?, ts_segments=?,"
            " halluc_status='clean', halluc_note=? where uid=?",
            (p["text"], p["polished"] or None, p["new_chars"], p["ts_segments"] or None,
             f"尾部卡带已清洗（{now}）：{p['note']}", p["uid"]))
        # 摘要按新正文重摘（否则摘要里留着旧尾巴）
        store.mark_needs_rewrite(conn, p["uid"], reset_attempts=True)
        store.set_app_state(conn, "needs_rebuild", p["uid"])
    conn.commit()
    conn.close()

    print(f"✓ 已清洗 {len(plan)} 条（备份：{backup.name}）")
    print("  摘要已置 needs_rewrite=1，守护下一轮按新正文重摘；卷将在轮末重建。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
