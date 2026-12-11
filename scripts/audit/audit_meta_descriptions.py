"""只读审计：扫描「元描述式」脏摘要（摘要写的是证据形态而不是内容）。

目的：在已修 6 条幻觉摘要之后，全库摸底还有多少同类问题，按可修复性分级。
零写库。所有口径复用现码（speech_evidence_chars / ocr_evidence_chars / onscreen_only / in_volume_where）。

分级：
  A 图文核心在原图   -> 设计如此（image 走 ocr_lead），但若净画面文字=0 则卷面实际无内容
  B ASR 歌词/无关旁白 -> 口播非知识，摘要跟着跑偏；有净画面文字则可按 OCR 模板重建
  C 乱码/识别失败     -> 同上
  D 串台             -> 摘要讲的内容与标题领域完全不同（最严重）
  E 其他元描述
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.store import in_volume_where  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402
from core.evidence import ocr_evidence_chars  # noqa: E402
from core.keyframe_text import onscreen_only  # noqa: E402

DB = Path("config/state/catalog.sqlite3")

PATS = [
    "%仅包含%", "%转录内容%", "%转录正文%", "%无实际内容%", "%无有效内容%",
    "%无法确定%", "%未提供%", "%没有可%", "%不包含%", "%仅有一段%",
    "%无意义%", "%乱码%", "%无相关信息%", "%与标题无关%", "%无法识别%",
    "%无可提取%", "%没有可核验%", "%核心信息在原图%", "%画面文字仅%",
    "%未涉及%", "%未提及%", "%未讲解%", "%未包含%",
]

IMG_HINT = ["核心信息在原图", "图文内容", "图文笔记", "图文形式", "画面文字仅",
            "这是一条图文", "本条内容为图文", "这是一份"]
LYRIC_HINT = ["歌词", "仅包含品牌", "仅包含无关", "仅包含一段", "仅包含字符",
              "仅包含‘", '仅包含"', "仅包含 e", "旁白", "朗读", "抒情诗"]
GARBLE_HINT = ["乱码", "识别错误", "无意义", "无逻辑", "错别字", "语音识别", "无法提取"]


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)

    rows = {}
    for p in PATS:
        q = (f"select i.*, s.summary, s.status as sst, s.faith_status, "
             f"coalesce(t.text,'') as t_text, coalesce(t.polished,'') as t_polished "
             f"from summaries s join items i using(uid) "
             f"left join transcripts t on t.uid = i.uid where {iv} and s.summary like ?")
        for r in conn.execute(q, (p,)):
            rows[r["uid"]] = r

    buckets = {"A_图文": [], "B_歌词旁白": [], "C_乱码": [], "D_串台": [], "E_其他": []}
    for r in rows.values():
        s = r["summary"] or ""
        mk = r["media_kind"] or ""
        sp = speech_evidence_chars(r["t_polished"] or "", r["t_text"] or "")
        oc = ocr_evidence_chars(r["ocr_text"] or "")
        ons = onscreen_only(r["ocr_text"] or "")
        rec = (r["native_id"], mk, (r["title"] or "")[:28], sp, oc, len(ons),
               len(s), r["sst"], r["faith_status"] or "-")
        if any(k in s for k in IMG_HINT) or mk == "image":
            buckets["A_图文"].append(rec)
        elif any(k in s for k in GARBLE_HINT):
            buckets["C_乱码"].append(rec)
        elif any(k in s for k in LYRIC_HINT):
            buckets["B_歌词旁白"].append(rec)
        else:
            buckets["E_其他"].append(rec)

    print(f"命中并集 {len(rows)} 条（进卷口径含 asset）")
    for k, v in buckets.items():
        print(f"\n=== {k}  {len(v)} 条")
        v.sort(key=lambda t: (t[5], t[3] + t[4]))
        for t in v:
            print(f"  {t[0]} | {t[1]:6s} | {t[2]:28s} | 口{t[3]:4d} 画{t[4]:4d} 净{t[5]:4d} "
                  f"| 摘要{t[6]:3d} | {t[7]}/{t[8]}")


if __name__ == "__main__":
    main()
