"""R197b:dead 占位收口——剥离尾部占位提示 + 队列状态账实同步。

背景:45 条 dead 队列条目中,44 条 transcripts.text 实际已有正文,
只是尾部残留「> 未取得文章正文,已保留原链接。文章可能需要在微信验证,
或已被删除。」提示句(污染摘要:摘要会写"文章可能已被删除"),
且 body_retry_queue 状态是 R197 seed 时的过时快照。

处理:
1. 剥离尾部占位提示句(保留正文与原文链接行);
2. transcripts.text / polished 同步更新;
3. items.transcript_len 重算;
4. summaries.needs_rewrite=1(守护恢复后重摘);
5. body_retry_queue: 正文可用(剥后≥100字)→ status='done';
   仍占位 → 维持 dead,输出人工兜底清单。

用法:
    python scripts/r197b_close_queue.py --dry-run   # 预览
    python scripts/r197b_close_queue.py --apply     # 落库(先备份)
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config/state/catalog.sqlite3"
PH_SENTENCE = "未取得文章正文，已保留原链接。文章可能需要在微信验证，或已被删除。"
MIN_USABLE = 100  # 剥离后正文字数低于此视为仍占位


def strip_placeholder(text: str) -> tuple[str, bool]:
    """剥掉尾部占位提示句。返回 (新文本, 是否有剥动)。"""
    if PH_SENTENCE not in text:
        return text, False
    idx = text.find(PH_SENTENCE)
    new = text[:idx]
    # 去掉提示句前可能残留的 "> " 引用前缀行
    new = new.rstrip(">").rstrip()
    return new, True


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        bak = DB.with_suffix(
            f".sqlite3.bak-{datetime.now().strftime('%Y%m%d-%H%M')}-pre-r197b")
        shutil.copy2(DB, bak)
        print(f"备份: {bak}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT q.uid, i.title, t.text, t.status
           FROM body_retry_queue q
           JOIN items i ON i.uid = q.uid
           LEFT JOIN transcripts t ON t.uid = q.uid
           WHERE q.status = 'dead'""").fetchall()
    print(f"dead 队列 {len(rows)} 条\n")

    done = kept_dead = 0
    manual_list = []
    for r in rows:
        uid, title, text = r["uid"], r["title"], r["text"] or ""
        new_text, stripped = strip_placeholder(text)
        usable = len(new_text.strip()) >= MIN_USABLE
        tag = "DONE" if usable else "人工"
        print(f"[{tag}] len {len(text.strip())}→{len(new_text.strip())} "
              f"剥提示={stripped} {uid[:26]} {title[:30]}")
        if usable:
            done += 1
            if args.apply:
                conn.execute(
                    "UPDATE transcripts SET text=?, polished=?, polish_status='ok', "
                    "polish_model='r197b-close', "
                    "polish_note='剥离尾部占位提示句(R197b),正文已核对存在' "
                    "WHERE uid=?", (new_text, new_text, uid))
                conn.execute(
                    "UPDATE items SET transcript_len=? WHERE uid=?",
                    (len(new_text), uid))
                cols = {x[1] for x in conn.execute("PRAGMA table_info(summaries)")}
                if "needs_rewrite" in cols:
                    conn.execute(
                        "UPDATE summaries SET needs_rewrite=1 WHERE uid=?", (uid,))
                conn.execute(
                    "UPDATE body_retry_queue SET status='done', "
                    "last_error='', "
                    "updated_at=datetime('now','localtime') WHERE uid=?", (uid,))
        elif not usable:
            kept_dead += 1
            manual_list.append((uid, title, len(new_text.strip())))

    if args.apply:
        conn.commit()
        print(f"\n落库: done={done} 维持dead={kept_dead}")
    else:
        print(f"\ndry-run: 将done={done} 维持dead={kept_dead}")

    if manual_list:
        print("\n== 人工兜底清单 ==")
        for uid, title, ln in manual_list:
            print(f"  {uid} | 剥后{ln}字 | {title}")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
