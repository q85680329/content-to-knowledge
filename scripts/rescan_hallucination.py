#!/usr/bin/env python
"""用当前检测逻辑全量重扫 halluc_status，只改有变化的条目。

用途：黑名单匹配从「原样子串」改为「去空白标点后比对」（2026-12-07），
存量里带空格的变体（「请不吝点赞 订阅 …」）此前漏判成 clean。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.hallucination import detect_text  # noqa: E402
from core.store import is_human_approved  # noqa: E402

DB = "config/state/catalog.sqlite3"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-rescan", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select t.uid, t.native_id, t.text, t.halluc_status, t.halluc_note, i.platform"
        " from transcripts t join items i on i.uid = t.uid"
        " where t.status='ok' and t.text != ''"
    ).fetchall()

    changes = []
    skipped: list[tuple[str, str]] = []
    skipped_reviewed = 0
    for r in rows:
        res = detect_text(r["text"] or "", r["platform"])
        old = (r["halluc_status"] or "").strip()
        if old == res.status:
            continue
        # 复核通过的 clean 是人工终审结论（apply_review_decisions 写入），
        # 机器规则不得冲销——否则每加一条黑名单，历史复核成果就被反复
        # 打回复核队列。实测 2026-12-11：36 条「用户复核通过」命中旧黑名单
        # 句（明镜/ming pao），全是当年人工看过拍板的，跳过。
        # 2026-12-12 修：判定改用 store.is_human_approved 单一口径。
        # 旧写法只匹配「用户复核通过」，而控制台/手机端通过写的是「复核通过」，
        # 232 条人工通过里 28 条落在保护之外，下一次复扫就会被判回 suspect。
        if old == "clean" and is_human_approved(r["halluc_note"]):
            skipped_reviewed += 1
            continue
        # 只收紧、不放宽。理由：detect_text 是**纯文本规则**，看不见纠错层
        # 的「数字漂移 / 采样投票」——那些条目本就是 suspect（drift_only_note
        # 让它留在原卷，只打「数字要核对」的提示）。这里若顺手改成 clean，
        # 提示会消失，读者就不知道数字被纠错动过。实测 10 条属于这种情况。
        if old == "suspect" and res.status == "clean":
            skipped.append((r["native_id"], r["halluc_note"] or ""))
            continue
        changes.append((r["uid"], r["native_id"], old or "(空)", res.status,
                        res.flags[:2], res))

    print(f"扫描 {len(rows)} 条，状态需变更 {len(changes)} 条"
          f"（另有 {len(skipped)} 条 suspect→clean 被跳过：判据来自纠错层，"
          f"纯文本规则看不见；{skipped_reviewed} 条「用户复核通过」的 clean "
          "被跳过：人工终审结论优先于机器规则，不冲销复核成果）")
    for uid, nid, old, new, flags in [(c[0], c[1], c[2], c[3], c[4])
                                      for c in changes[:30]]:
        print(f"  {old:8} → {new:8} {nid}  {'；'.join(flags)[:80]}")
    if len(changes) > 30:
        print(f"  …另有 {len(changes) - 30} 条")

    if not args.apply:
        print("\n（dry-run，未写库；加 --apply --confirm-rescan 写入）")
        conn.close()
        return 0
    if not args.confirm_rescan:
        print("✗ 写库需要同时给 --apply 与 --confirm-rescan")
        conn.close()
        return 2

    for uid, _nid, _old, new, _flags, res in changes:
        conn.execute(
            "update transcripts set halluc_status=?, halluc_note=? where uid=?",
            (new, json.dumps({"flags": res.flags, "review": res.review[:6]},
                             ensure_ascii=False), uid),
        )
    conn.commit()
    print(f"✓ 已更新 {len(changes)} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
