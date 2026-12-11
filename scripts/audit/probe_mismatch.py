import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.keyframe_text import onscreen_only  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402
from core.evidence import ocr_evidence_chars  # noqa: E402

IDS = [
    "7667491007609540273", "7174438640590802190", "7487222321099312435",
    "7643681911025865701", "7406567025755065636", "7621509874724118757",
    "7130933681115385088", "7250306329108057383", "7514704477098790154",
    "7464867650439515450",
]

c = sqlite3.connect("config/state/catalog.sqlite3")
c.row_factory = sqlite3.Row
for nid in IDS:
    r = c.execute(
        "select i.*, s.summary, s.status, s.faith_status, coalesce(t.text,'') tt, "
        "coalesce(t.polished,'') tp, t.duration, t.status tst "
        "from items i left join summaries s using(uid) left join transcripts t using(uid) "
        "where i.native_id=?", (nid,)).fetchone()
    if not r:
        print(nid, "NOT FOUND"); continue
    print("=" * 90)
    print(nid, "|", r["media_kind"], "| 作者", r["author"], "|", r["duration"], "s")
    print("  标题:", (r["title"] or "")[:70])
    sp = speech_evidence_chars(r["tp"] or "", r["tt"] or "")
    oc = ocr_evidence_chars(r["ocr_text"] or "")
    ons = onscreen_only(r["ocr_text"] or "")
    print(f"  证据: 口播{sp} 画面{oc} 净画面{len(ons)} | 摘要 {r['status']}/{r['faith_status']}")
    print("  摘要:", (r["summary"] or "")[:110])
    print("  口播前120:", (r["polished"] or r["tt"] or "-")[:120].replace("\n", " "))
    print("  净画面前120:", ons[:120].replace("\n", " "))
