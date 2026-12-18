#!/usr/bin/env python
"""R248 方向2：把「整条口播只有已知求三连幻觉句」的进卷条目降为 clean。

## 范围（用户 2026-12-18 拍板「方向2 保守版」）
只处理同时满足以下全部条件的条目：
  1. transcripts.halluc_status = 'suspect'
  2. 整条口播 chars = 23（就是那句 ASR 编出来的求三连）
  3. halluc_note 命中明镜/点点词
  4. 进卷（core/keep 或 asset/keep）——**6 条 excluded/drop 不动**
  5. B 组（正文有实质内容、只是 review 里列了明镜词）**不碰**

合计预期 36 条（35 asset/keep + 1 core/keep）。

## 改什么
只改 transcripts 两列：halluc_status='clean'，halluc_note 里把 flags 清空、
原疑点移到 skipped 留痕、加 downgraded_by 说明。**不动摘要/四态/正文/层**。

## 为什么不写「复核通过」
这是机器规则降级，不是人工终审。写 HUMAN_APPROVE_MARK 会让人工结论失真
（Q225 守卫就靠这个标记）。守护每轮只跑 detect 补空状态，不跑 rescan/reclassify，
所以为这 36 条写一次性备注不会被自动冲销；将来真要全量重判时再按备注白名单跳过。

## 安全
默认 dry-run；--apply 必须有 pre-r248-mingjing 标签的备份；不投递、不重建卷。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_TAG = "pre-r248-mingjing"
BOILER = "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目"
# 标记单一来源在 core.store；脚本与 Q116/Q230 守卫共用，不得各写一遍。
DOWNGRADE_NOTE = store.MINGJING_DOWNGRADE_MARK + "：整条口播仅 ASR 求三连模板句，无实际口播内容"

SQL = """
select i.uid, i.decision_layer, i.decision_status, t.text, t.chars,
       t.halluc_note, t.halluc_status
from transcripts t
join items i on i.uid = t.uid
where t.halluc_status = 'suspect'
  and coalesce(t.chars, 0) = 23
  and (t.halluc_note like '%明镜%' or t.halluc_note like '%点点%')
"""


def collect() -> tuple[list[dict], list[dict]]:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(SQL).fetchall()]
    conn.close()

    fix: list[dict] = []
    keep: list[dict] = []
    for r in rows:
        in_volume = (r["decision_layer"], r["decision_status"]) in (
            ("core", "keep"), ("asset", "keep"), ("review", "hold"))
        if in_volume and BOILER in (r["text"] or ""):
            fix.append(r)
        else:
            keep.append(r)
    return fix, keep


def rewrite_note(raw: str) -> str:
    try:
        obj = json.loads(raw or "{}")
    except (ValueError, TypeError):
        obj = {}
    flags = list(obj.get("flags") or [])
    review = list(obj.get("review") or [])
    skipped = list(obj.get("skipped") or [])
    for f in flags:
        if f not in skipped:
            skipped.append(f)
    obj["flags"] = []
    obj["review"] = review[:6]
    obj["skipped"] = skipped[:10]
    obj["downgraded_by"] = DOWNGRADE_NOTE
    return json.dumps(obj, ensure_ascii=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真写库（须已有备份）")
    ap.add_argument("--backup", action="store_true", help="打一份 WAL 安全备份")
    args = ap.parse_args()

    if args.backup:
        target = DB.parent / (
            f"catalog-{BACKUP_TAG}-{datetime.now():%Y%m%d-%H%M%S}.sqlite3")
        store.backup_database(DB, target)
        print(f"备份完成：{target.name}（WAL 安全）")
        return 0

    if args.apply:
        backups = sorted(DB.parent.glob(f"catalog-{BACKUP_TAG}-*.sqlite3"))
        if not backups:
            print(f"错误：没有 {BACKUP_TAG} 标签的备份，拒绝写库。先跑 --backup",
                  file=sys.stderr)
            return 2
        print(f"使用备份：{backups[-1].name}")

    fix, keep = collect()
    keep_layers = dict(Counter(
        "{}/{}".format(r["decision_layer"], r["decision_status"]) for r in keep))
    fix_layers = dict(Counter(
        "{}/{}".format(r["decision_layer"], r["decision_status"]) for r in fix))
    print(f"待降级 {len(fix)} 条｜保留不动 {len(keep)} 条（{keep_layers}）")
    print("--- 待降级分层 ---", fix_layers)
    for r in fix[:5]:
        print(f"  {r['uid']}  {r['decision_layer']}/{r['decision_status']}  "
              f"chars={r['chars']}  text={r['text'][:30]!r}")

    if not args.apply:
        print("（dry-run，未写库；要写库先 --backup 再 --apply）")
        return 0

    conn = sqlite3.connect(DB, timeout=30)
    changed = 0
    for r in fix:
        new_note = rewrite_note(r["halluc_note"])
        cur = conn.execute(
            "update transcripts set halluc_status='clean', halluc_note=? "
            "where uid=? and halluc_status='suspect'",
            (new_note, r["uid"]))
        changed += cur.rowcount
    conn.commit()
    conn.close()
    print(f"\n已写库：降级 {changed} 条 suspect → clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
