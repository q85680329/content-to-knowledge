# 一次性：剥除 WPS 文档自带的 AI 免责水印（非内容元数据）。
# 实测形态：全角括号开头、半角括号收尾「（注：文档部分内容可能由 AI 生成)」。
# 文档正式注释条款（如「(注：完成率低于80%此项不得分)」）不匹配、保留。
import json
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"

stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
bak = DB.with_name(f"catalog.sqlite3.bak-pre-wps-stamp-{stamp}")
shutil.copy2(DB, bak)
print("备份:", bak.name)

STAMP = re.compile(
    r"\s*[（(]\s*注\s*[：:]\s*文档部分内容可能由\s*AI\s*生成\s*[）)]\s*")

con = sqlite3.connect(DB)
rows = con.execute(
    "select t.uid, t.text, t.polished from transcripts t"
    " join items i on i.uid=t.uid where i.platform='wps'").fetchall()
n_text = n_pol = 0
for uid, text, polished in rows:
    if text and STAMP.search(text):
        new = STAMP.sub("\n", text).strip()
        con.execute("update transcripts set text=?, chars=? where uid=?",
                    (new, len(new), uid))
        con.execute("update items set transcript_len=? where uid=?",
                    (len(new), uid))
        n_text += 1
    if polished and STAMP.search(polished):
        new = STAMP.sub("\n", polished).strip()
        con.execute("update transcripts set polished=? where uid=?", (new, uid))
        n_pol += 1
con.commit()
print(f"水印剥除：text {n_text} 条 / polished {n_pol} 条")
con.close()

with (ROOT / "config/state/decision-log.jsonl").open("a", encoding="utf-8") as f:
    f.write(json.dumps({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": "r204c_wps_ai_stamp_strip",
        "script": "strip_wps_ai_stamp.py", "backup": bak.name,
        "text": n_text, "polished": n_pol,
        "note": "WPS 文档自带 AI 免责水印, 非内容, 剥除; 文档正式注释条款保留",
    }, ensure_ascii=False) + "\n")
print("决策日志已记")
