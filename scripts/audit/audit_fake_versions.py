"""只读：摘要里的版本号/参数型数字是否在证据里有依据。

模式包括 GLM-4.5、WorkBuddy 8.0、Nano Banana3、v2.1 这类「产品名 + 版本」。
判据：把 `数字(.数字)+` 从摘要里抽出来，看它是否出现在
      标题 + 口播(原文/纠错) + 画面文字 里。不在 = 编造嫌疑。

零写库，先看规模再决定要不要加通用护栏。
"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.store import in_volume_where  # noqa: E402

DB = Path("config/state/catalog.sqlite3")
VER = re.compile(r"(?<![\d.])\d+(?:\.\d+)+(?![\d.])")


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)
    rows = conn.execute(
        f"select i.native_id,i.title,i.ocr_text,s.summary,s.status,s.faith_status,"
        f"coalesce(t.text,'') tt,coalesce(t.polished,'') tp "
        f"from summaries s join items i using(uid) left join transcripts t on t.uid=i.uid "
        f"where {iv} and s.status='ok' and s.summary is not null").fetchall()

    hits = []
    for r in rows:
        s = r["summary"] or ""
        vers = set(VER.findall(s))
        if not vers:
            continue
        ev = " ".join([r["title"] or "", r["tt"], r["tp"], r["ocr_text"] or ""])
        miss = [v for v in vers if v not in ev]
        if miss:
            hits.append((r["native_id"], (r["title"] or "")[:26], miss,
                         r["faith_status"] or "-", s[:80]))

    print(f"摘要含版本号且证据里查不到：{len(hits)} / {len(rows)} 条\n")
    for t in hits:
        print(f"  {t[0]} | {t[1]:26s} | 缺{t[2]} | {t[3]}")
        print(f"      {t[4]}")


if __name__ == "__main__":
    main()
