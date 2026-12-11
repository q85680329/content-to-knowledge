import glob
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.store import in_volume_where  # noqa: E402

c = sqlite3.connect("config/state/catalog.sqlite3")
iv = in_volume_where("i", include_asset=True)

print("=== 基线对账（前值见括号） ===")
print("items", c.execute("select count(*) from items").fetchone()[0], "(前 3418)")
for r in c.execute("select decision_layer,decision_status,count(*) from items "
                   "group by 1,2 order by 3 desc"):
    print("  ", r)
print("进卷(含asset)", c.execute(
    f"select count(*) from items i where {iv}").fetchone()[0], "(前 2930)")
print("进卷(默认)", c.execute(
    f"select count(*) from items i where {in_volume_where('i')}").fetchone()[0], "(前 2525)")
print("gone", c.execute(
    "select count(*) from items where gone_at is not null and gone_at != ''").fetchone()[0])

print("--- 摘要状态")
for r in c.execute("select status,count(*) from summaries group by 1 order by 2 desc"):
    print("  ", r)
print("--- 忠实度")
for r in c.execute("select faith_status,count(*) from summaries group by 1 order by 2 desc"):
    print("  ", r)

print("--- 脏数据（应全为 0，needs_rewrite 除外）")
checks = {
    "摘要含 MING PAO": "select count(*) from summaries where summary like '%MING PAO%'",
    "摘要含 明波": "select count(*) from summaries where summary like '%明波%'",
    "摘要含 多伦多": "select count(*) from summaries where summary like '%多伦多%'",
    "摘要含 版本过低": "select count(*) from summaries where summary like '%版本过低%'",
    "摘要含 关键帧": "select count(*) from summaries where summary like '%关键帧%'",
    "摘要含 请不吝点赞": "select count(*) from summaries where summary like '%请不吝点赞%'",
    "摘要含 明镜与点点": "select count(*) from summaries where summary like '%明镜与点点%'",
    "标题含 版本过低": "select count(*) from items where title like '%版本过低%'",
    "no_body 但摘要非空": "select count(*) from summaries where status='no_body' "
                          "and summary is not null and trim(summary) <> ''",
    "no_body 但 faith 非空": "select count(*) from summaries where status='no_body' "
                             "and faith_status is not null and faith_status <> ''",
    "reason_codes 重复": "select count(*) from items where reason_codes like '%DECIDED\", \"HUMAN_DECIDED%'",
}
for label, q in checks.items():
    print(f"  {label}: {c.execute(q).fetchone()[0]}")

print("needs_rewrite", c.execute(
    "select count(*) from summaries where needs_rewrite=1").fetchone()[0])
print("生效裁定", c.execute(
    "select count(*) from human_decisions where applied=1 and undone=0").fetchone()[0], "(前 992)")
print("topic_entries", c.execute("select count(*) from topic_entries").fetchone()[0], "(前 2732)")

print("=== 卷面 ===")
files = glob.glob("ima-export/*.md")
print("来源行合计", sum(len(re.findall(r"^\| 来源 \|", open(f, encoding="utf-8").read(), re.M))
                     for f in files))
print("卷文件", len(files))
