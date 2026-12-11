"""F 段：清空「整条摘要就是片尾话术」的 no_body 条目（2026-12-10）。

这 6 条已判 no_body（无有效口播），但摘要字段还留着上一版模型写的
「并鼓励观众点赞、订阅、转发和打赏支持栏目」——那是 ASR 在纯音乐/静音段
编出来的片尾话术，不是视频内容。no_body 的语义就是「没有可核验正文」，
留着一句点赞请求只会让人以为这条讲了什么。

7504387907927510272 已按画面文字重写出真实内容（A 小调布鲁斯音阶），
不在本清单内，不要清。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config/state/catalog.sqlite3"
NIDS = [
    "7616945960384723377",
    "7481679837208300839",
    "7493798187568876851",
    "7424776972124900634",
    "7673974721633023622",
]
CLEAR = ["summary", "points", "value", "tags", "tools", "questions", "concepts", "evidence"]


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    for nid in NIDS:
        r = conn.execute(
            "select s.uid, s.status, s.summary from summaries s join items i using(uid) "
            "where i.native_id=?", (nid,)).fetchone()
        if not r:
            print(f"!! {nid} 无摘要行")
            continue
        print(f"{nid} | {r['status']} | {(r['summary'] or '')[:70]}")
        if apply:
            sets = ", ".join(f"{f}=''" for f in CLEAR)
            conn.execute(
                f"update summaries set {sets}, faith_status='', faith_note='', "
                f"needs_rewrite=0 where uid=?", (r["uid"],))
    if apply:
        conn.commit()
        print(f"\n已清空 {len(NIDS)} 条")
    else:
        print("\n（dry-run；加 --apply 写库）")


if __name__ == "__main__":
    main()
