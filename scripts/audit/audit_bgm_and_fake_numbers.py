"""只读审计：两类高危细节。

C 口播是 BGM/歌词/片尾话术（非知识），摘要却当成内容复述。
G 摘要里出现具体数字/参数，但证据（标题+口播+OCR原始，含关键帧描述）里找不到，
  属于编造参数——用户最可能照着做的错误。

零写库。G 型只报「数字在证据中不出现」的，人工再判是否等价表述。
"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # R267：同目录的 _defect_patterns.py

from core.store import in_volume_where  # noqa: E402

DB = Path("config/state/catalog.sqlite3")

# R267：判据词表收敛到单一来源（scripts/audit/_defect_patterns.py）。
from _defect_patterns import BGM_MARKS  # noqa: E402
LATIN_RATIO = re.compile(r"[A-Za-z]")

NUM = re.compile(r"\d+(?:\.\d+)?")


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)
    rows = conn.execute(
        f"select i.native_id,i.title,i.ocr_text,i.media_kind,s.summary,s.status,s.faith_status,"
        f"coalesce(t.text,'') t_txt,coalesce(t.polished,'') t_pol,t.duration "
        f"from summaries s join items i using(uid) left join transcripts t on t.uid=i.uid "
        f"where {iv}").fetchall()

    C, G = [], []
    for r in rows:
        s = r["summary"] or ""
        sp = (r["t_pol"] or r["t_txt"] or "")
        # C：口播带 BGM 标记，或口播短且英文占比高（儿歌/歌词），摘要 >=25 字
        is_bgm = any(k in sp for k in BGM_MARKS)
        latin_short = 0 < len(sp) <= 220 and len(LATIN_RATIO.findall(sp)) > len(sp) * 0.55
        if (is_bgm or latin_short) and len(s) >= 25:
            C.append((r["native_id"], (r["title"] or "")[:28], sp[:60], s[:80],
                      r["status"], r["faith_status"] or "-"))
        # G：摘要数字全部不在证据字符串中
        nums = NUM.findall(s)
        nums = [n for n in nums if n not in ("1", "2", "3")]
        if len(nums) >= 1:
            ev = (r["title"] or "") + " " + r["t_txt"] + " " + r["t_pol"] + " " + (r["ocr_text"] or "")
            miss = [n for n in nums if n not in ev]
            if miss and len(miss) == len(nums):
                G.append((r["native_id"], (r["title"] or "")[:26], miss, s[:80],
                          r["status"], r["faith_status"] or "-"))

    print(f"=== C 口播是 BGM/歌词   {len(C)} 条")
    for t in C:
        print(f"  {t[0]} | {t[1]:28s} | {t[4]}/{t[5]} | 口播: {t[2]}")
        print(f"      摘要: {t[3]}")
    print(f"\n=== G 摘要数字全不在证据   {len(G)} 条")
    for t in G:
        print(f"  {t[0]} | {t[1]:26s} | 缺{t[2]} | {t[4]}/{t[5]}")
        print(f"      摘要: {t[3]}")


if __name__ == "__main__":
    main()
