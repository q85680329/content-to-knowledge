#!/usr/bin/env python
"""按新分级重分类存量的转录质量标记（2026-12-18 用户拍板「机制+分级都做」）。

## 为什么需要单独一个脚本

`scripts/rescan_hallucination.py` 是「只收紧、不放宽」的复扫：它用纯文本规则
重算，**看不见纠错层的数字漂移 / 采样投票**，所以 suspect→clean 一律跳过，
怕把那些提示冲掉。本轮改造把「局部噪声」正式降级为提示（不再判 suspect），
如果直接用那个脚本覆盖 note，数字漂移的提示会一起丢——那是 17 条真问题。

所以这里走另一条路：**只重新分级，不重新检测**。
读库存 note 里已有的 flags，按 `core.hallucination.classify_flags` 重新分成
critical / advisory 两档：

  · 全是 advisory → 状态改 clean，flags 清空，advisory 写进 skipped（留痕）
  · 混有 critical → 只保留 critical 在 flags，advisory 挪进 skipped
  · 人工「复核通过」→ 一律跳过（人工终审优先于机器规则）
  · excluded/drop → 一律跳过（R249 二期永久化用户拍板：6 条整条求三连句
    保持 suspect 历史标记不动，规则放宽不代表要追溯改存量；纯函数不分四态，
    保护只加在本脚本的存量重判入口）

分级判据与增量路径（detect_text）**共用同一个纯函数**，两处不会漂移。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.hallucination import classify_flags  # noqa: E402
from core.store import is_human_approved  # noqa: E402

DB = "config/state/catalog.sqlite3"


def extract_flags(note_raw: str) -> list[str]:
    """从 halluc_note 里取出 flags（JSON 与纯文本两种格式都认）。

    与 scripts/detect_hallucination._extract_flags 同口径——那是库里唯一的
    解析实现，这里直接复用它，不另写一套。
    """
    from scripts.detect_hallucination import _extract_flags
    return _extract_flags((note_raw or "").strip())


def main() -> int:
    ap = argparse.ArgumentParser(
        description="按新分级重分类存量的转录质量标记（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真写库")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    sql = ("select t.uid, t.native_id, t.text, t.halluc_status, t.halluc_note, i.platform, "
           "i.decision_layer, i.decision_status "
           "from transcripts t join items i on i.uid = t.uid "
           "where t.status = 'ok' and t.halluc_status = 'suspect' "
           "and not (i.decision_layer = 'excluded' and i.decision_status = 'drop')")
    params: tuple = ()
    if args.limit:
        sql += " limit ?"
        params = (args.limit,)
    rows = conn.execute(sql, params).fetchall()

    to_clean: list[tuple] = []
    to_trim: list[tuple] = []
    protected = 0
    for r in rows:
        note_raw = (r["halluc_note"] or "").strip()
        flags = extract_flags(note_raw)
        if not flags:
            continue
        if is_human_approved(r["halluc_note"]):
            protected += 1
            continue
        critical, advisory = classify_flags(flags, r["text"] or "")
        if not critical:
            to_clean.append((r, note_raw, advisory))
        elif advisory:
            to_trim.append((r, note_raw, critical, advisory))

    print(f"扫描 suspect {len(rows)} 条｜全部降为提示级（改 clean）{len(to_clean)} 条"
          f"｜部分降级（保留硬信号）{len(to_trim)} 条｜人工复核通过跳过 {protected} 条")
    for r, note_raw, advisory in to_clean[:20]:
        print(f"  clean  {r['native_id'][:26]:28s} {'；'.join(advisory)[:78]}")
    for r, note_raw, critical, advisory in to_trim[:20]:
        print(f"  trim   {r['native_id'][:26]:28s} 保留:{'；'.join(critical)[:46]}"
              f" ｜降级:{'；'.join(advisory)[:40]}")
    if len(to_clean) > 20:
        print(f"  …另有 {len(to_clean) - 20} 条改 clean")
    if len(to_trim) > 20:
        print(f"  …另有 {len(to_trim) - 20} 条部分降级")

    if not args.apply:
        print("\ndry-run（加 --apply 才写库）")
        return 0

    for r, note_raw, advisory in to_clean:
        obj = {}
        if note_raw.startswith("{"):
            try:
                obj = json.loads(note_raw)
            except json.JSONDecodeError:
                obj = {}
        obj["flags"] = []
        obj["review"] = []
        skipped = list(obj.get("skipped") or [])
        skipped.extend(a + "（提示级，不判可疑）" for a in advisory)
        obj["skipped"] = skipped[:8]
        obj["reclassified"] = "2026-12-18 提示级降级（原疑点均为局部噪声/平台常规口播）"
        conn.execute("update transcripts set halluc_status='clean', halluc_note=? where uid=?",
                     (json.dumps(obj, ensure_ascii=False), r["uid"]))

    for r, note_raw, critical, advisory in to_trim:
        obj = {}
        if note_raw.startswith("{"):
            try:
                obj = json.loads(note_raw)
            except json.JSONDecodeError:
                obj = {}
        obj["flags"] = critical
        skipped = list(obj.get("skipped") or [])
        skipped.extend(a + "（提示级，不判可疑）" for a in advisory)
        obj["skipped"] = skipped[:8]
        obj["reclassified"] = "2026-12-18 部分降级（硬信号保留）"
        conn.execute("update transcripts set halluc_note=? where uid=?",
                     (json.dumps(obj, ensure_ascii=False), r["uid"]))

    conn.commit()
    print(f"\n已写库：改 clean {len(to_clean)} 条，部分降级 {len(to_trim)} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
