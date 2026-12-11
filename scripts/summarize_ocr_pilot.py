"""OCR 图文补摘要试点（2026-12-08）。

问题：摘要流水线 summarize_batch 的选条 SQL 是 `from transcripts t join items i`，
只有图片、OCR 有字、无口播的图文条目永远进不了摘要队列 → 无摘要 → 判定层
判 NO_EVIDENCE → 永久弃权。实测 264 条有 OCR 无转录无摘要，85 条在 review/hold。

本脚本**试点**：对「有 OCR、无转录、无 ok 摘要」的图文条目生成摘要，
用专门的 OCR head（说明是画面文字、可能有识别误差、知识在原图），
不复用口播 TEMPLATE——把画面文字说成「口播转录」会误导模型。

只写 summaries 表，不改 items 判定（摘要补完后再单独重判）。
默认 dry-run 只打印候选；--apply 才真正调模型 + 写摘要。

用法：
  python scripts/summarize_ocr_pilot.py --limit 3            # 试点 3 条
  python scripts/summarize_ocr_pilot.py --limit 3 --apply    # 真正生成
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.hallucination import strip_boilerplate  # noqa: E402
from scripts.summarize_batch import (  # noqa: E402
    OCR_TEMPLATE, SYSTEM, call_ollama, parse_json,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# OCR head 已移到 scripts/summarize_batch.py（单源）：主流水线也要处理
# 「无口播只有画面文字」的条目，模板定义两份必然漂移。


def pick(conn: sqlite3.Connection, limit: int) -> list[dict]:
    sql = """
        select i.uid, i.native_id, i.title, coalesce(i.author,'') author,
               coalesce(i.bucket,'') bucket, coalesce(i.platform,'douyin') platform,
               coalesce(i.ocr_text,'') ocr_text
        from items i
        left join transcripts t on t.uid = i.uid and t.status = 'ok'
        left join summaries s on s.uid = i.uid and s.status = 'ok'
        where length(coalesce(i.ocr_text,'')) >= 20
          and coalesce(t.text,'') = ''
          and coalesce(s.status,'') != 'ok'
          and i.decision_layer = 'review' and i.decision_status = 'hold'
        order by length(i.ocr_text) desc
        limit ?
    """
    return [dict(r) for r in conn.execute(sql, (limit,)).fetchall()]


def pick_uids(conn: sqlite3.Connection, keys: list[str]) -> list[dict]:
    """指定条目强制重写（2026-12-08）。

    补摘要那轮的选条条件是「无转录 + 无 ok 摘要」，选不到的恰恰是**最需要
    重写**的一类：当时摘要只喂了口播，而口播是 ASR 乱码/一句口号，于是摘要
    写成「未包含标题说的内容」。这类摘要 status='ok'，既不进补摘要队列，也
    不会被 pick 选到，却是错的。实测 3 条（撸车清单/吉他和弦/mesh 组网），
    真正的知识全在画面文字里。

    这里绕开层/转录/摘要状态限制，只要 OCR 有字就按 key 精确取。
    """
    rows = []
    for key in keys:
        r = conn.execute(
            "select i.uid, i.native_id, i.title, coalesce(i.author,'') author,"
            " coalesce(i.bucket,'') bucket, coalesce(i.platform,'douyin') platform,"
            " coalesce(i.ocr_text,'') ocr_text, coalesce(s.status,'') sstat"
            " from items i left join summaries s on s.uid = i.uid"
            " where i.uid = ? or i.native_id = ?", (key, key)
        ).fetchone()
        if not r:
            print(f"  ! {key} 库中不存在，跳过")
            continue
        if len((r["ocr_text"] or "").strip()) < 20:
            print(f"  ! {r['native_id'][-12:]} 画面文字不足 20 字，跳过（无原文可写）")
            continue
        rows.append(dict(r))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--uids", default="",
                    help="指定条目强制重写（uid 或 native_id，逗号分隔）。"
                         "忽略层/转录/摘要状态限制，用于修正「摘要在空口播上生成」的错误摘要")
    ap.add_argument("--host", default="http://127.0.0.1:11434")
    ap.add_argument("--model", default="qwen3.5:9b")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    only = [x.strip() for x in args.uids.split(",") if x.strip()]
    if only:
        rows = pick_uids(conn, only)
        print(f"指定重写 {len(rows)} 条（绕开默认筛选）")
    else:
        rows = pick(conn, args.limit)
        print(f"候选 {len(rows)} 条（有OCR无转录无摘要，review/hold）")
    for r in rows:
        print(f"  {r['native_id'][-12:]} OCR {len(r['ocr_text']):5} 字 | {r['title'][:40]}")

    if not args.apply:
        print("\n（dry-run，未调模型；加 --apply 真正生成摘要）")
        conn.close()
        return 0

    ok = fail = 0
    for r in rows:
        text = strip_boilerplate(r["ocr_text"])[0][:2500]
        prompt = OCR_TEMPLATE.format(
            title=r["title"], author=r["author"], bucket=r["bucket"], text=text)
        print(f"\n--- 处理 {r['native_id'][-12:]}（OCR {len(text)} 字）")
        try:
            raw = call_ollama(args.host, args.model, prompt + "\n\n" + SYSTEM,
                              task="ocr_summary")
            parsed = parse_json(raw)
            if not parsed or not parsed.get("summary"):
                raw2 = call_ollama(args.host, args.model, prompt + "\n\n" + SYSTEM,
                                   num_predict=3000, task="ocr_summary_retry")
                parsed = parse_json(raw2)
            if not parsed or not parsed.get("summary"):
                raise ValueError(f"无法解析: {raw[:100]}")
            store.save_summary(
                conn, uid=r["uid"], native_id=r["native_id"],
                summary=str(parsed["summary"]),
                points=[str(p) for p in (parsed.get("points") or [])][:5],
                value=str(parsed.get("value") or ""),
                tags=[str(t) for t in (parsed.get("tags") or [])][:6],
                tools=[],
                questions=[str(q) for q in (parsed.get("questions") or [])][:5],
                concepts=[],
                evidence="画面文字 OCR（图文）",
                model=args.model, source_len=len(text),
                platform=r["platform"],
            )
            # 重写成功后必须清 needs_rewrite，否则它在重写队列里虚挂
            # （R34 踩过：needs_rewrite 只在 faith 判 ok 时才清，重写成功
            #  却没清 → 队列永远不空）。
            store.clear_needs_rewrite(conn, r["uid"])
            conn.commit()
            ok += 1
            print(f"    ✓ {str(parsed['summary'])[:80]}")
        except Exception as e:
            fail += 1
            print(f"    ✗ {e}")
    print(f"\n完成：成功 {ok} / 失败 {fail}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
