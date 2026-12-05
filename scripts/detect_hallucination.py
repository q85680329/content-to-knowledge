#!/usr/bin/env python
"""给已有转录补跑幻觉检测（文本层规则），并生成人工确认清单。

转录时（transcribe_batch）已带段级信号实时检测；这个脚本负责两件事：
1. 历史数据补扫：halluc_status 为空的行，跑纯文本规则（重复字/重复句/黑名单）
2. 出确认清单：把 suspect 的渲染成 markdown，交给人在 ima/本地过目

清单只列证据，不删内容——是不是幻觉由人判断。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.hallucination import detect_text, numeric_drift  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"


def rescan(conn: sqlite3.Connection, limit: int = 0) -> int:
    # 未检的补扫 + clean 的重审（黑名单扩充后老 clean 可能变 suspect）。
    # detect_text/numeric_drift 都是纯规则，无 LLM 调用，重审成本低；
    # limit 只在守护常态接入（Q61）时用于收窄单轮工作量。
    sql = """
        select uid, native_id, text, halluc_status from transcripts
        where status = 'ok' and chars > 0
          and halluc_status in ('', 'clean')
    """
    if limit > 0:
        sql += f" limit {int(limit)}"
    rows = conn.execute(sql).fetchall()
    clean = suspect = 0
    # Q81（2026-12-05）：每 10 条一 commit 缩短写锁窗口（本脚本为纯规则
    # 判定无 LLM 调用，事务窗本来就短，此处是与其他审查脚本保持同一节奏）。
    for i, row in enumerate(rows, 1):
        result = detect_text(row["text"] or "")
        conn.execute(
            "update transcripts set halluc_status=?, halluc_note=? where uid=?",
            (result.status, result.note, row["uid"]),
        )
        if result.status == "suspect":
            suspect += 1
        else:
            clean += 1
        if i % 10 == 0:
            conn.commit()
    conn.commit()
    print(f"补扫 {len(rows)} 条：clean {clean}，suspect {suspect}")

    # 纠错数字漂移补扫：纠错脚本上线数字校验前的存量（polish ok）没有这层
    # 检查。已标 suspect 的保留原标记（复合污染优先级更高），clean 才补标。
    rows = conn.execute(
        """
        select uid, text, polished from transcripts
        where status = 'ok' and chars > 0 and polish_status = 'ok'
          and polished is not null and polished != ''
        """
    ).fetchall()
    drift = 0
    for row in rows:
        note = numeric_drift(row["text"] or "", row["polished"] or "")
        if not note:
            continue
        drift += 1
        if (conn.execute(
            "select halluc_status from transcripts where uid=?", (row["uid"],)
        ).fetchone()[0]) == "suspect":
            continue
        import json as _json

        conn.execute(
            "update transcripts set halluc_status='suspect', halluc_note=? where uid=?",
            (_json.dumps({"flags": [f"数字漂移：{note}"], "review": []},
                         ensure_ascii=False), row["uid"]),
        )
    conn.commit()
    print(f"纠错数字漂移补扫 {len(rows)} 条：suspect {drift}")
    return suspect + drift


def write_review_list(conn: sqlite3.Connection) -> Path | None:
    rows = conn.execute(
        """
        select t.uid, t.native_id, t.chars, t.halluc_note, t.text,
               i.title, i.author, i.bucket
        from transcripts t join items i on i.uid = t.uid
        where t.halluc_status = 'suspect'
        order by t.uid
        """
    ).fetchall()
    if not rows:
        print("没有 suspect 条目，无需清单")
        return None

    lines = [
        "# 幻觉待确认清单",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}。Whisper 在纯音乐/静音段会凭空编话，"
        f"以下是按破绽自动标记的 {len(rows)} 条，**标记不删除**，由你逐条过目后决定取舍。",
        "",
    ]
    for row in rows:
        import json

        flags = []
        raw_note = (row["halluc_note"] or "").strip()
        try:
            note = json.loads(raw_note or "{}")
            flags = note.get("flags") or []
        except ValueError:
            pass
        # note 有两种格式：transcribe 段级检测写 JSON {"flags": [...]},
        # polish 数字漂移/人工补标写纯文本（常见"旧JSON；追加原因"混合形态）。
        # 纯文本直接展示，不能丢原因；混合形态剥掉无信息的 JSON 前缀。
        reason = "；".join(flags) or raw_note or "见 note"
        if reason.startswith("{") and "}" in reason:
            head, sep, tail = reason.partition("}")
            if sep and tail.strip("； \t"):
                reason = tail.strip("； \t")
        lines.append(f"## {row['title'][:56]}")
        lines.append(f"- 作者：{row['author']}　分类：{row['bucket']}　{row['chars']} 字")
        lines.append(f"- 标记原因：{reason}")
        preview = (row["text"] or "")[:160].replace("\n", " ")
        lines.append(f"- 开头：{preview}…")
        lines.append(f"- UID：`{row['uid']}`")
        lines.append("")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "幻觉待确认清单.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"清单已写入 {path}（{len(rows)} 条）")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="补扫幻觉检测 + 出人工确认清单")
    parser.add_argument("--report-only", action="store_true", help="不补扫，只出清单")
    parser.add_argument("--limit", type=int, default=0,
                        help="单轮补扫条数上限，0 为不限（守护常态接入用 200，Q61）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)

    if not args.report_only:
        rescan(conn, limit=args.limit)

    counts = store.halluc_stats(conn)
    print(f"现状：clean {counts['clean']} / suspect {counts['suspect']} / 未检 {counts['unchecked']}")

    write_review_list(conn)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
