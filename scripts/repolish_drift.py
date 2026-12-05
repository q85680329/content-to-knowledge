#!/usr/bin/env python
"""重跑纠错，修复真正丢数字的条目（保守写回）。

背景
----
「纠错丢失数字 N/M」里有两类：
  · 误报：数字只是写法变了（500级→五百级），已由 core.numeric 口径修正
  · 真问题：纠错模型把数字改掉或删掉

真问题的修复靠重跑纠错。2026-12-04 修好了 prompt：
  · anchor 明确标为【参考资料·不要输出】，不再被抄进正文
  · 硬性要求「原文每一个数字、版本号、型号必须原样保留」
实测把一条漂移 8/41 修到 0/41。

安全约束（关键）
----------------
重跑会覆盖正文，必须保证「不比原来差」才写回：
  1. 闸门（gate）通过：长度比在安全带内、英文词保全率达标
  2. 数字漂移不劣于旧值（丢失数不增加、总数不减少）
  3. 新正文里不再含标签元信息
  4. 旧正文先备份到 output/polish-backup-<时间戳>.jsonl

不满足任何一条就丢弃新结果，保留旧正文，并记录到报告。

用法：
  python scripts/repolish_drift.py --dry-run     # 只看会改什么
  python scripts/repolish_drift.py --apply       # 真的重跑并写回
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.numeric import numeric_diff  # noqa: E402
from core.drift import audit  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

_spec = importlib.util.spec_from_file_location(
    "polish_transcript", ROOT / "scripts" / "polish_transcript.py")
pt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pt)

META_MARKERS = ("这条视频的标签是", "这些正是原文里出现过的产品名", "【参考资料")

# 高置信污染：模型写批注、整段编造。这两类**旧正文本身就不可用**，
# 重跑若再失败就该退回原文（而不是留着脏稿）。
# 数字改写是中等置信（块小、位置对应，但仍可能是口语数字的重复
# 修复，如「七七」→「7」），重跑失败时保留旧稿更稳妥——不能因为
# 一次没改好就把可用的润色稿丢掉。
SEVERE = ("批注", "编造")


def blocked(conn: sqlite3.Connection) -> list[tuple[str, str, list[str]]]:
    """返回 [(uid, 阻断原因, 命中的类别列表)]。

    判据统一走 core.drift.audit —— 这里原来自己算
    `lost >= 3 and lost/total > 0.2`，在长转录里会被稀释
    （「13 个案例→三个案例」在 200 个数字里只占 2.5%），
    把真篡改洗白成「写法变化」（2026-12-05 定位）。现在只有一个口径。
    """
    rows = conn.execute(
        """
        select t.uid, t.text, t.polished
        from transcripts t
        where t.polish_status = 'ok' and coalesce(t.polished, '') != ''
        """
    ).fetchall()
    out = []
    for row in rows:
        rep = audit(row["text"] or "", row["polished"] or "")
        if rep.ok:
            continue
        kinds = [k for k in SEVERE if k in rep.summary()]
        if "数字被改写" in rep.summary():
            kinds.append("数字改写")
        out.append((row["uid"], rep.summary(), kinds))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真的重跑并写回")
    ap.add_argument("--reset", action="store_true",
                    help="不走模型：清空旧稿 + 状态置回 not_requested，"
                         "交给守护重跑；重跑再失败就退回原文（只用于高置信污染）")
    ap.add_argument("--severe-only", action="store_true",
                    help="只处理批注泄漏 / 整段编造（旧稿确定不可用的那类）")
    ap.add_argument("--only", default="", help="只处理指定 uid（逗号分隔）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条")
    ap.add_argument("--workers", type=int, default=1, help="并发数")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        cands = blocked(conn)
        if args.severe_only:
            cands = [c for c in cands if any(k in SEVERE for k in c[2])]
        if args.only:
            want = {u.strip() for u in args.only.split(",") if u.strip()}
            cands = [c for c in cands if c[0] in want]
        if args.limit:
            cands = cands[: args.limit]
        print(f"待处理条目：{len(cands)} 条")

        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        OUT_DIR.mkdir(exist_ok=True)

        # ---- 模式一：清稿退回队列 -------------------------------------
        # 高置信污染（模型把批注写进正文、整段编造）的旧稿本身不可用，
        # 留着只会被 build_kb 拿去用。清空后由守护重跑：跑出干净稿就用，
        # 再被判脏就退 rejected → build_kb 自动回落到原文（准确的那份）。
        if args.reset:
            backup = OUT_DIR / f"polish-reset-{stamp}.jsonl"
            with backup.open("w", encoding="utf-8") as fh:
                for uid, _reason, _kinds in cands:
                    row = conn.execute(
                        "select polished from transcripts where uid=?", (uid,)
                    ).fetchone()
                    fh.write(json.dumps(
                        {"uid": uid, "polished": row["polished"] if row else ""},
                        ensure_ascii=False) + "\n")
            print(f"旧稿已备份：{backup}")
            if not args.apply:
                for uid, reason, _k in cands[:10]:
                    print(f"  [DRY-RUN] {uid}  {reason[:70]}")
                print(f"[DRY-RUN] 未写库（{len(cands)} 条），加 --apply 生效")
                return 0
            for uid, reason, _kinds in cands:
                conn.execute(
                    "update transcripts set polished='', polish_status='not_requested',"
                    " polish_note=? where uid=?",
                    (f"旧稿被复核判脏，退回原文重跑：{reason}"[:500], uid),
                )
            conn.commit()
            print(f"已重置 {len(cands)} 条为 not_requested（polished 清空，原文保留）")
            print("提示：守护下一轮会自动重跑；重跑再被判脏则落 rejected，build_kb 用原文")
            return 0

        # ---- 模式二：直接重跑，择优写回 -------------------------------
        tags = pt.load_tags()
        pt.USE_MASK = False        # 掩码对本模型无效，已在 polish_transcript 关闭
        results = []

        for n, (uid, reason, _kinds) in enumerate(cands, 1):
            row = conn.execute(
                """
                select t.uid, t.native_id, t.text, t.chars, i.title,
                       t.polished, t.polish_status, t.polish_note
                from transcripts t join items i on i.uid = t.uid
                where t.uid = ?
                """,
                (uid,),
            ).fetchone()
            if not row:
                continue
            row = dict(row)
            raw = row["text"] or ""
            old = row["polished"] or ""

            t0 = time.time()
            try:
                text, status, note = pt.polish_one(row, tags)
            except Exception as exc:  # noqa: BLE001
                status, note, text = "failed", f"{type(exc).__name__}: {exc}", ""
            took = time.time() - t0

            rec = {"uid": uid, "title": (row["title"] or "")[:60], "status": status,
                   "note": note[:120], "took": round(took), "old_reason": reason[:120]}
            if text:
                meta = any(m in text for m in META_MARKERS)
                new_rep = audit(raw, text)
                # 写回门槛：新稿必须整体通过漂移体检，且无元信息污染。
                # 不再用「丢失数不增加」这类比例比较——那个口径本身有 bug。
                ok = (not meta) and new_rep.ok
                rec["accept"] = ok
                if ok:
                    rec["text"] = text
                print(f"[{n}/{len(cands)}] {uid[-16:]} 新稿{'通过' if new_rep.ok else '仍脏'}"
                      f" meta={meta} {'接受' if ok else '保留旧稿'} ({took:.0f}s)")
            else:
                rec["accept"] = False
                print(f"[{n}/{len(cands)}] {uid[-16:]} status={status} {note[:50]} ({took:.0f}s)")
            results.append(rec)

        accepted = [r for r in results if r.get("accept")]

        # 备份旧正文
        if accepted:
            backup = OUT_DIR / f"polish-backup-{stamp}.jsonl"
            with backup.open("w", encoding="utf-8") as fh:
                for rec in accepted:
                    row = conn.execute("select polished from transcripts where uid=?",
                                       (rec["uid"],)).fetchone()
                    fh.write(json.dumps({"uid": rec["uid"], "polished": row["polished"]},
                                        ensure_ascii=False) + "\n")
            print(f"旧正文备份：{backup}")

        report = OUT_DIR / f"repolish-drift-{stamp}.md"
        lines = [
            "# 漂移条目重跑纠错报告",
            "",
            f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。判据统一为 core.drift.audit。",
            f"> 重跑 {len(results)} 条，写回 {len(accepted)} 条。",
            "",
            "| UID | 标题 | 状态 | 旧阻断原因 | 新稿 | 结果 |",
            "|---|---|---|---|---|---|",
        ]
        for r in results:
            title = r["title"].replace("|", "／")[:30]
            verdict = "✓ 写回" if r.get("accept") else "✗ 保留旧稿"
            lines.append(
                f"| `{r['uid']}` | {title} | {r['status']} | "
                f"{r['old_reason'].replace('|', '／')[:60]} | {r['note'][:40]} | {verdict} |"
            )
        report.write_text("\n".join(lines), encoding="utf-8")
        print(f"报告：{report}")

        if args.apply and accepted:
            for rec in accepted:
                conn.execute("update transcripts set polished=? where uid=?",
                             (rec["text"], rec["uid"]))
            conn.commit()
            print(f"已写回 {len(accepted)} 条 transcripts.polished")
            print("提示：受影响的摘要需要重跑（summarize_batch --force --limit 对应条目）")
        elif accepted:
            print("[DRY-RUN] 未写库，加 --apply 生效")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
