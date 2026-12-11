"""本轮修复前的备份与归档（可回滚）。

1. core.store.backup_database 生成库快照
2. 把本轮所有涉及条目的 summaries / transcripts / items.title 全字段写入 JSON
3. 打印基线数字，供事后对账

零业务改动，只读 + 备份。
"""
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.store import backup_database  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"
REPORT = ROOT / "output/summary-defect-audit-20261210.md"
STAMP = "20261210-2115"
BK = ROOT / f"config/state/backups/catalog-{STAMP}-pre-summary-defects.sqlite3"
ARC = ROOT / f"archive/summary-defects-{STAMP}"

# F 段 6 条（报告里只有表格，正文另列）+ 7142 转录
F6 = [
    "7616945960384723377", "7481679837208300839", "7504387907927510272",
    "7493798187568876851", "7424776972124900634", "7673974721633023622",
]
EXTRA = ["7142845136089648420"]


def ids_from_report() -> list[str]:
    txt = REPORT.read_text(encoding="utf-8")
    return sorted(set(re.findall(r"`(\d{15,20})`", txt)))


def main():
    ids = sorted(set(ids_from_report()) | set(F6) | set(EXTRA))
    print(f"涉及条目 {len(ids)} 条")

    BK.parent.mkdir(parents=True, exist_ok=True)
    backup_database(DB, BK)
    print(f"库快照 {BK.name}  {BK.stat().st_size // 1024 // 1024} MB")

    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    marks = ",".join("?" for _ in ids)

    def dump(table, key="native_id"):
        out = {}
        for r in c.execute(
                f"select * from {table} where {key} in ({marks})", ids):
            out[r["uid"]] = dict(r)
        return out

    arc = {
        "summaries": dump("summaries"),
        "transcripts": dump("transcripts"),
        "items": {},
    }
    for r in c.execute(f"select * from items where native_id in ({marks})", ids):
        arc["items"][r["uid"]] = dict(r)

    ARC.mkdir(parents=True, exist_ok=True)
    (ARC / "before.json").write_text(
        json.dumps(arc, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"摘要 {len(arc['summaries'])} 条 / 转录 {len(arc['transcripts'])} 条 / "
          f"条目 {len(arc['items'])} 条 → {ARC/'before.json'}")

    print("\n基线：")
    print("  items", c.execute("select count(*) from items").fetchone()[0])
    print("  生效裁定", c.execute(
        "select count(*) from human_decisions where applied=1 and undone=0").fetchone()[0])
    print("  ok 摘要", c.execute("select count(*) from summaries where status='ok'").fetchone()[0])
    print("  no_body", c.execute("select count(*) from summaries where status='no_body'").fetchone()[0])
    print("  faith suspect", c.execute(
        "select count(*) from summaries where faith_status='suspect'").fetchone()[0])
    from core.store import in_volume_where
    print("  进卷(含asset)", c.execute(
        f"select count(*) from items i where {in_volume_where('i', include_asset=True)}").fetchone()[0])


if __name__ == "__main__":
    main()
