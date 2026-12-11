"""把摘要里的内部术语「关键帧」改成读者能懂的「画面」（2026-12-10）。

背景：关键帧抽帧是流水线的内部环节，成品摘要里说「三个关键帧画面」
「实拍关键帧」读者不知道是什么。卷层早有 Q92「正文不写内部状态词」，
但摘要层没有对应规则。

区分：以下 3 条是**视频制作术语**，必须保留——
  7564742376451869993  AE 教程讲「位置关键帧动画」
  7590411432160660777  AI 视频工作流「分镜脚本、关键帧及提示词」
  7714639982173932827  onetake「支持生成关键帧」
其余 8 条是拿「关键帧」当「画面/截图」用，替换。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "config/state/catalog.sqlite3"
KEEP = {"7564742376451869993", "7590411432160660777", "7714639982173932827"}

# 有序替换：先长后短，避免「三个关键帧画面」变成「三个画面画面」
RULES = [
    ("关键帧画面", "画面"),
    ("关键帧截图", "画面截图"),
    ("视频关键帧", "视频画面"),
    ("实拍关键帧", "实拍画面"),
    ("的关键帧", "的画面"),
    ("关键帧呈现", "画面呈现"),
    ("关键帧展示", "画面展示"),
    ("关键帧", "画面"),
]


def rewrite(text: str) -> str:
    for a, b in RULES:
        text = text.replace(a, b)
    return text


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select s.uid, i.native_id, s.summary from summaries s join items i using(uid) "
        "where s.summary like '%关键帧%'").fetchall()
    changed = 0
    for r in rows:
        if r["native_id"] in KEEP:
            print(f"  保留（视频制作术语） {r['native_id']}")
            continue
        new = rewrite(r["summary"])
        if new == r["summary"]:
            continue
        changed += 1
        print(f"--- {r['native_id']}")
        print(f"  前: {r['summary'][:88]}")
        print(f"  后: {new[:88]}")
        if apply:
            conn.execute("update summaries set summary=? where uid=?", (new, r["uid"]))
    print(f"\n改动 {changed} 条")
    if apply:
        conn.commit()
        left = conn.execute(
            "select count(*) from summaries where summary like '%关键帧%'").fetchone()[0]
        print(f"仍含「关键帧」{left} 条（应等于保留的 3 条）")
    else:
        print("（dry-run；加 --apply 写库）")


if __name__ == "__main__":
    main()
