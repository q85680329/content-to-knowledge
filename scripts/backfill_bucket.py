# -*- coding: utf-8 -*-
"""回填 items.bucket：把「未归类」改成真正的领域名。

背景（R27）：items.bucket 只在采集时写一次（ingest_generic --bucket，默认空
→ 未归类），全仓没有第二处写入。而卷归属走 build_kb 的实时分类，所以
「库里 1039 条未归类、卷里只有 172 条」——字段是旧快照，不是现状。

这个脚本只做一件事：用**和 build_kb 完全同一个分类器**（含模型标签兜底）
重算，把 bucket='未归类' 的条目改成对应领域中文名。

安全边界：
- 只填「未归类」，**不覆盖已有非空 bucket**——存量那套旧命名（AI与编程、
  穿搭时尚…）涉及历史导出脚本的分组键，改名要单独评审，不在这一步。
- drop / 已消失的条目不处理（不进卷，字段留着无害）。
- 默认 dry-run，--apply 才写库；一次事务，失败整体回滚。

用法：
    python scripts/backfill_bucket.py            # 看会改多少、改成什么
    python scripts/backfill_bucket.py --apply    # 写库
"""
import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

import build_kb as bk  # noqa: E402
from plan_structure import (  # noqa: E402
    DOMAIN_CN,
    classify_item_with_fallback,
    model_tags,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"


def decide(rows: list[dict], content: dict[str, dict]) -> list[tuple[str, str, dict]]:
    """返回 [(uid, 新 bucket, row)]，只含「现在是未归类但判得出领域」的条目。"""
    out = []
    for row in rows:
        if (row["bucket"] or "") != "未归类":
            continue
        extra = content.get(row.get("native_id") or "") or {}
        cls = classify_item_with_fallback(
            row["title"],
            desc=row["desc"],
            tags=row["tags"],
            extra_tags=model_tags(extra.get("tags") or "", row.get("media_kind") or ""),
            media_kind=row.get("media_kind") or "",
            # R30：uid 必须传。兜底链最后一环是 model_classify 的判定缓存
            # （config/state/model_classify.json，按 uid 存），不传 uid 就等于
            # 把「模型已判出领域」的条目当判不出——库会永远显示 268 条未归类，
            # 而卷里实际只剩 24 条（卷归属走的是 build_kb，它传了 uid）。
            uid=row["uid"],
        )
        if not cls["domains"]:
            continue
        name = DOMAIN_CN.get(cls["domains"][0]) or cls["domains"][0]
        out.append((row["uid"], name, row))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真写库（默认只 dry-run）")
    parser.add_argument("--auto", action="store_true",
                        help="守护专用：有回填才写库并输出；无可回填静默返回 0，零副作用")
    parser.add_argument("--samples", type=int, default=15, help="抽样条数")
    args = parser.parse_args()

    rows = bk.load_rows()
    content = bk.load_content()
    pending = decide(rows, content)
    unclassified = sum(1 for r in rows if (r["bucket"] or "") == "未归类")

    # Q180：守护每轮调用。无待回填必须零写库、零输出——空转签名门禁靠
    # 「无输入变化 → 签名稳定」跳过重复重建，这里哪怕一次空 UPDATE / 一行
    # print 都不能有，否则每轮都被误判成有变化而重建 67 卷。
    if args.auto and not pending:
        return 0

    print(f"入卷条目 {len(rows)}｜bucket='未归类' {unclassified}｜可回填 {len(pending)}")
    print(f"回填后仍为未归类 {unclassified - len(pending)}\n")

    dist = Counter(name for _, name, _ in pending)
    print("=== 回填去向 ===")
    for name, n in dist.most_common():
        print(f"  {name:<8} {n:>4}")

    print(f"\n=== 抽样 {args.samples} 条 ===")
    for _, name, row in pending[: args.samples]:
        print(f"  {row['seq']}| {name:<6} | {row['title'][:44]}")

    if not (args.apply or args.auto):
        print("\n（dry-run，未写库。确认后加 --apply）")
        return 0

    conn = sqlite3.connect(DB, timeout=60)
    try:
        changed = 0
        for uid, name, _ in pending:
            cur = conn.execute(
                "update items set bucket=? where uid=? and bucket='未归类'",
                (name, uid),
            )
            changed += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        left = conn.execute(
            "select count(*) from items where bucket='未归类'"
        ).fetchone()[0]
        # 入卷口径才是「分类欠账」：drop 条目本来就不进卷，它的 bucket 是采集期
        # 旧快照，留着无害。只报全库数会让人以为回填没生效（488 里大半是 drop）。
        left_keep = conn.execute(
            "select count(*) from items where bucket='未归类' and keep_status='keep'"
        ).fetchone()[0]
        conn.close()
    print(f"\n已回填 {changed} 条；入卷条目里 bucket='未归类' 余 {left_keep}；"
          f"全库（含 drop）余 {left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
