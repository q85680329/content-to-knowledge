"""统计本轮改动（对比 21:15 备份库），供报告使用。只读。"""
import sqlite3
from pathlib import Path

NEW = Path("config/state/catalog.sqlite3")
OLD = Path("config/state/backups/catalog-20261210-2115-pre-summary-defects.sqlite3")


def load(path, sql):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return {r["uid"]: dict(r) for r in c.execute(sql)}


def main():
    summ_sql = ("select uid, summary, status, faith_status, points from summaries")
    item_sql = ("select uid, title, reason_codes, decision_layer, decision_status, "
                "transcript_status from items")
    tr_sql = "select uid, text, chars, status from transcripts"

    so, sn = load(OLD, summ_sql), load(NEW, summ_sql)
    io_, inn = load(OLD, item_sql), load(NEW, item_sql)
    to, tn = load(OLD, tr_sql), load(NEW, tr_sql)

    summary_changed = [u for u in so if u in sn and
                       (so[u]["summary"] or "") != (sn[u]["summary"] or "")]
    status_changed = [u for u in so if u in sn and so[u]["status"] != sn[u]["status"]]
    faith_changed = [u for u in so if u in sn and
                     (so[u]["faith_status"] or "") != (sn[u]["faith_status"] or "")]
    title_changed = [u for u in io_ if u in inn and io_[u]["title"] != inn[u]["title"]]
    codes_changed = [u for u in io_ if u in inn and
                     (io_[u]["reason_codes"] or "") != (inn[u]["reason_codes"] or "")]
    layer_changed = [u for u in io_ if u in inn and
                     (io_[u]["decision_layer"], io_[u]["decision_status"]) !=
                     (inn[u]["decision_layer"], inn[u]["decision_status"])]
    tr_changed = [u for u in to if u in tn and
                  (to[u]["text"] or "") != (tn[u]["text"] or "")]

    print(f"摘要正文改动 {len(summary_changed)} 条")
    print(f"摘要状态改动 {len(status_changed)} 条")
    for u in status_changed:
        print(f"   {so[u]['status']} → {sn[u]['status']}  ({(sn[u]['summary'] or '')[:40]})")
    print(f"忠实度结论改动 {len(faith_changed)} 条")
    print(f"标题改动 {len(title_changed)} 条")
    print(f"reason_codes 改动 {len(codes_changed)} 条")
    print(f"层态改动 {len(layer_changed)} 条 {layer_changed}")
    print(f"转录改动 {len(tr_changed)} 条")

    c = sqlite3.connect(NEW)
    print("\n当前：")
    print("  items", c.execute("select count(*) from items").fetchone()[0])
    print("  ok", c.execute("select count(*) from summaries where status='ok'").fetchone()[0])
    print("  no_body", c.execute(
        "select count(*) from summaries where status='no_body'").fetchone()[0])
    print("  suspect", c.execute(
        "select count(*) from summaries where faith_status='suspect'").fetchone()[0])
    print("  needs_rewrite", c.execute(
        "select count(*) from summaries where needs_rewrite=1").fetchone()[0])
    print("  裁定", c.execute(
        "select count(*) from human_decisions where applied=1 and undone=0").fetchone()[0])


if __name__ == "__main__":
    main()
