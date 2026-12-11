"""清空 7142845136089648420 的转录层幻觉句（2026-12-10，用户授权）。

现状：transcripts.text = "MING PAO CANADA MING PAO TORONTO"（32 字）。
这是《明报》片头字幕被 whisper 当成正文，全库 16 条不同视频转过同一句
（core.hallucination.KNOWN_PHRASES 已收录 "ming pao canada"）。

摘要层已在 12-10 修好（no_body，空），但卷面「口播原文」段仍在显示这句，
读者会以为视频真在讲多伦多。清空后这条变成「无口播、只有画面文字」的目录条目。

影响：推翻 2026-12-09 对这条的「放行」决定（当时只判摘要不可信、正文保留）。
回滚：archive/summary-defects-20261210-2115/before.json 里有改前全文。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config/state/catalog.sqlite3"
NID = "7142845136089648420"
WHY = "转录为《明报》片头字幕被 ASR 误认为正文（MING PAO CANADA/多伦多），无实际内容"


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    r = conn.execute(
        "select i.uid, i.transcript_status, i.transcript_len, t.text, t.polished, "
        "t.chars, t.status from items i left join transcripts t on t.uid=i.uid "
        "where i.native_id=?", (NID,)).fetchone()
    print(f"{NID}")
    print(f"  items.transcript_status={r['transcript_status']} len={r['transcript_len']}")
    print(f"  transcripts.status={r['status']} chars={r['chars']}")
    print(f"  text={r['text']!r}")
    if not apply:
        print("\n（dry-run；加 --apply 写库）")
        return

    conn.execute(
        "update transcripts set text='', polished='', chars=0, status='empty', error=? "
        "where uid=?", (WHY, r["uid"]))
    conn.execute(
        "update items set transcript_status='empty', transcript_len=0 where uid=?",
        (r["uid"],))
    conn.commit()

    after = conn.execute(
        "select i.transcript_status, i.transcript_len, t.status, t.chars, t.text "
        "from items i left join transcripts t on t.uid=i.uid where i.native_id=?",
        (NID,)).fetchone()
    print(f"\n已清空 → items={after['transcript_status']}/{after['transcript_len']}, "
          f"transcripts={after['status']}/{after['chars']}, text={after['text']!r}")


if __name__ == "__main__":
    main()
