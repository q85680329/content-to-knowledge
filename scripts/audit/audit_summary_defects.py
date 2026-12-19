"""只读审计：三类摘要缺陷的系统扫描。

从 10 条样本反推出来的分类（不猜，全部用现码函数量化证据）：

X 型（形式误判）：口播证据充足（>=180 字），但摘要文本自述为「图文/画面」，
   说明 form 判成 image，把可用口播丢了。这是真实内容损失，最该修。
Y 型（口播非知识）：口播短/是歌词-BGM/无关音频，而画面文字（净）>=100 字，
   摘要却只复述口播、宣称「无内容」。真知识在画面里被整条漏掉。
Z 型（无证编造）：口播证据 <20 字、净画面文字 <30 字，摘要却 >=40 字并含具体描述，
   属于凭空生成，卷面靠 has_verifiable_body 拦，但库内是脏的。

零写库。输出按型分列，供人工/LLM 二审。
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # R267：同目录的 _defect_patterns.py

from core.store import in_volume_where  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402
from core.evidence import ocr_evidence_chars  # noqa: E402
from core.keyframe_text import onscreen_only  # noqa: E402

DB = Path("config/state/catalog.sqlite3")
# R267：判据词表收敛到单一来源（scripts/audit/_defect_patterns.py）。
# 原先本文件与 export_summary_defect_list.py 各写一份逐项相同的副本，
# 改一处不同步另一处 → 同一个库两种判据两份报告。
from _defect_patterns import IMG_SELF, NOINFO_SELF  # noqa: E402

q = ("select i.native_id,i.title,i.author,i.media_kind,i.ocr_text,t.duration,"
     "i.transcript_status,s.uid,s.summary,s.status,s.faith_status,"
     "coalesce(t.text,'') t_txt, coalesce(t.polished,'') t_pol "
     "from items i left join summaries s using(uid) left join transcripts t on t.uid=i.uid "
     "where {iv} and s.summary is not null and trim(s.summary)<>''")


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(q.format(iv=in_volume_where("i", include_asset=True))).fetchall()

    X, Y, Z = [], [], []
    for r in rows:
        s = r["summary"] or ""
        sp = speech_evidence_chars(r["t_pol"] or "", r["t_txt"] or "")
        oc = ocr_evidence_chars(r["ocr_text"] or "")
        ons = onscreen_only(r["ocr_text"] or "")
        rec = (r["native_id"], (r["title"] or "")[:30], sp, oc, len(ons),
               len(s), r["status"], r["faith_status"] or "-", s)
        if sp >= 180 and any(k in s for k in IMG_SELF):
            X.append(rec)
        if sp < 90 and len(ons) >= 100 and any(k in s for k in NOINFO_SELF):
            Y.append(rec)
        if sp < 20 and len(ons) < 30 and len(s) >= 40:
            Z.append(rec)

    for name, lst, order in [("X 形式误判（有口播却当图文）", X, lambda t: -t[2]),
                             ("Y 口播非知识（知识在画面却被漏）", Y, lambda t: -t[4]),
                             ("Z 无证编造（无口播无画面却写描述）", Z, lambda t: -t[5])]:
        lst.sort(key=order)
        print(f"\n{'='*100}\n### {name}  {len(lst)} 条")
        for t in lst:
            print(f"  {t[0]} | 口{t[2]:4d} 画{t[3]:4d} 净{t[4]:4d} 摘要{t[5]:3d} | {t[6]}/{t[7]} | {t[1]}")
            print(f"      摘要: {t[8][:88]}")


if __name__ == "__main__":
    main()
