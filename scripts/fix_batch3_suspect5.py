"""C 段收尾：5 条重写后仍 suspect 的逐条裁定（2026-12-10 22:00）。

全部逐字核对口播原文后判定：

7144206109941796127  重写已改成「意甲绝杀马竞」——正确，标 ok
7147640632650091790  口播原文「新一季 B 队」「2017 年 9 月开播到现在已经 6 季」
                     → 摘要「《B 队》第六季第一集」有依据，质检误判，标 ok
7328370940331527465  口播原文逐个点了 Eazy-E / 50 cent / Gucci Man / Yang Ze …
                     → 摘要把 ASR 错认的中文名（杨泽王勇麦里）删掉、只留 3 个真名，
                       是更保守的写法，标 ok
7342813959361170728  口播原文「我要复活我的老爸」「AI 换了」「我奶太想他了」
                     → 「在 AI 技术帮助下录制与父亲的对话」有依据，标 ok
7618166156272094473  口播是纯英文歌（I need somebody to heal…），
                     摘要却写歌名《Somebody to Love》——歌名是编的，重写摘要
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config/state/catalog.sqlite3"

OK_NOTE = "人工复核：逐字核对口播原文，摘要所述均有原文支持（模型质检误判）"
OK_NIDS = [
    "7144206109941796127",
    "7147640632650091790",
    "7328370940331527465",
    "7342813959361170728",
]
SUNO = "7618166156272094473"
SUNO_SUMMARY = ("标题指向 Suno 的 600 个咏唱指令，但口播实际是一段英文歌曲"
                "（歌词 I need somebody to heal…），未出现任何指令内容。")
SUNO_POINTS = [
    "标题称「600 个神级咏唱指令」",
    "口播实际播放的是一段英文歌曲，无人声讲解",
    "未出现可提取的指令文本",
]


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    marks = ",".join("?" for _ in OK_NIDS)
    for r in conn.execute(
            f"select s.uid, s.summary, s.faith_status, i.native_id from summaries s "
            f"join items i using(uid) where i.native_id in ({marks})", OK_NIDS):
        print(f"{r['native_id']}  {r['faith_status']} → ok")
        print(f"   {(r['summary'] or '')[:80]}")
        if apply:
            conn.execute(
                "update summaries set faith_status='ok', faith_note=?, needs_rewrite=0 "
                "where uid=?", (OK_NOTE, r["uid"]))

    row = conn.execute(
        "select s.*, s.uid from summaries s join items i using(uid) "
        "where i.native_id=?", (SUNO,)).fetchone()
    print(f"\n{SUNO}")
    print(f"  改前: {(row['summary'] or '')[:90]}")
    print(f"  改后: {SUNO_SUMMARY}")
    if apply:
        conn.execute(
            "update summaries set summary=?, points=?, faith_status='ok', faith_note=?, "
            "needs_rewrite=0 where uid=?",
            (SUNO_SUMMARY, "|".join(SUNO_POINTS),
             "人工改写：删去原文没有的歌名，保留「口播是歌、无指令内容」这一事实",
             row["uid"]))

    if apply:
        conn.commit()
        print("\n已写库：4 条标 ok，1 条改摘要")
    else:
        print("\n（dry-run）")


if __name__ == "__main__":
    main()
