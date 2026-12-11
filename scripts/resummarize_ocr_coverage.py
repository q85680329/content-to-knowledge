"""一次性定向修复：口播是歌词/独白、核心知识在画面 OCR，但摘要跟着口播跑偏的条目。

背景（2026-12-10，output/coverage-blindspot-audit-20261210.md）：
    summarize_batch.pick_rows 的证据选择是「有口播就用口播，没口播才用 OCR」
    (item["text"] = speech if speech else ocr)，而忠实度 p4 只查编造、不查遗漏。
    当口播恰好是歌词/无关独白、核心知识全在 OCR 里时，摘要会忠实于口播、
    却漏掉整条内容的核心——覆盖率维度无人负责。

本脚本严格复用现码函数（OCR_TEMPLATE / call_ollama / parse_json / save_summary），
只把证据源换成这 5 条的 OCR，不改任何通用代码、不改判定口径、不改层态。
用 --apply 才写库；默认 dry-run 只读。写库前必须已有库备份。

回滚：config/state/backups/catalog-20261210-1712-pre-coverage-fix.sqlite3
      archive/coverage-fix-20261210/summaries-before.json（5 条旧摘要完整字段）
版本：prompt_hash 加 -ocrfix 后缀 -> save_summary 升 version、旧摘要归档到 summary_versions。
忠实度：写库后按现码 Q70 语义重置 faith_status/faith_note/needs_rewrite 为待检，
        交 scripts/faithfulness_check.py 下一轮重判。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

# 复用现码摘要链路的全部函数与模板，不重新实现任何摘要逻辑
import scripts.summarize_batch as sb  # noqa: E402
from scripts.summarize_batch import (  # noqa: E402
    OCR_TEMPLATE, call_ollama, parse_json, mask_sensitive, unmask_json,
    normalize_tools, verify_tools, normalize_concepts, verify_concepts,
    strip_boilerplate,
)

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 5 条已逐条核对完整 OCR（非凭标题判断）：口播是歌词/独白/乱码，核心在画面文字
UIDS = [
    "douyin:7200133808400764198",   # 麦克风摆放：口播=心碎独白，OCR=距离25/40cm、振膜摆位
    "douyin:7584095529685028148",   # Cognexos 网站：口播=飘雪独白，OCR=网站功能
    "douyin:7618166156272094473",   # Suno 600 指令：口播=英文歌词，OCR=600条咏唱指令
    "douyin:7593925733848763686",   # NotebookLM PPT：口播=情歌，OCR=12套提示词（摘要空）
    "douyin:7637441878819900712",   # Suno V5.5 人声：口播=乱码，OCR=界面+提示词（摘要空）
]

PROMPT_HASH_SUFFIX = "-ocrfix"


def build_prompt(row: sqlite3.Row, ocr: str) -> str:
    return OCR_TEMPLATE.format(
        title=row["title"] or "",
        author=row["author"] or "",
        bucket=row["bucket"] or "",
        text=ocr,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库；默认只读 dry-run")
    ap.add_argument("--model", default="qwen3.5:9b")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    print(f"=== {'APPLY' if args.apply else 'DRY-RUN'} | {len(UIDS)} 条定向 OCR 重摘要 ===")
    for uid in UIDS:
        row = conn.execute(
            "select i.uid, i.native_id, i.title, i.author, i.bucket, i.ocr_text, "
            "s.status s_status, s.summary old_summary, s.version old_version, "
            "s.faith_status old_faith "
            "from items i left join summaries s on s.uid=i.uid where i.uid=?",
            (uid,),
        ).fetchone()
        if not row:
            print(f"  !! {uid} 条目不存在，跳过")
            continue
        ocr = (row["ocr_text"] or "").strip()
        if len(ocr) < 20:
            print(f"  !! {uid} OCR 仅 {len(ocr)} 字，不适合走 OCR 模板，跳过")
            continue
        prompt = build_prompt(row, ocr)
        print(f"\n--- {uid}")
        print(f"  标题: {(row['title'] or '')[:70]}")
        print(f"  旧摘要[{row['s_status']}/faith={row['old_faith']}/v{row['old_version']}]: "
              f"{(row['old_summary'] or '(空)')[:90]}")
        print(f"  OCR 有效字: {len(ocr)} | prompt 长度: {len(prompt)}")
        if not args.apply:
            print("  [dry-run] 不写库。将用 OCR_TEMPLATE 生成，evidence='画面文字 OCR（图文）'")
        else:
            raw = call_ollama(args.host, args.model, prompt,
                              timeout=args.timeout, task="summarize")
            parsed = parse_json(raw)
            if parsed is None or not parsed.get("summary"):
                raw2 = call_ollama(args.host, args.model, prompt,
                                   num_predict=3000, timeout=args.timeout,
                                   task="summarize_retry")
                p2 = parse_json(raw2)
                if p2 and p2.get("summary"):
                    parsed = p2
            if not parsed or not parsed.get("summary"):
                print(f"  !! {uid} 模型输出无法解析，保留旧摘要，跳过")
                continue
            masked = mask_sensitive(ocr) if sb.USE_MASK else None
            if masked:
                parsed, unknown = unmask_json(parsed, masked)
                if unknown:
                    print(f"  占位符改写 {len(unknown)} 处: {unknown[:3]}")
            points = [str(p) for p in (parsed.get("points") or [])][:5]
            tags = [str(t) for t in (parsed.get("tags") or [])][:6]
            tools = normalize_tools(parsed.get("tools"))
            tools, dt = verify_tools(tools, ocr)
            concepts = normalize_concepts(parsed.get("concepts"))
            concepts, dc = verify_concepts(concepts, ocr)
            summary = str(parsed["summary"])
            if dt or dc:
                print(f"  丢弃脑补: tools={dt} concepts={dc}")
            base_hash = sb.prompt_hash()
            store.save_summary(
                conn,
                uid=uid, native_id=row["native_id"],
                summary=summary, points=points, value=str(parsed.get("value") or ""),
                tags=tags, tools=tools, questions=[str(q) for q in (parsed.get("questions") or [])][:5],
                concepts=concepts, evidence="画面文字 OCR（图文）",
                model=args.model, source_len=len(ocr), status="ok",
                platform=row["platform"] if "platform" in row.keys() else "douyin",
                prompt_hash=base_hash + PROMPT_HASH_SUFFIX,
            )
            # 现码 Q70 语义：新摘要待检，清掉旧 faith 结论与 needs_rewrite
            conn.execute(
                "update summaries set faith_status='', faith_note='', needs_rewrite=0 where uid=?",
                (uid,),
            )
            conn.commit()
            nv = conn.execute("select version from summaries where uid=?", (uid,)).fetchone()[0]
            print(f"  新摘要[{nv}]: {summary[:100]}")
            time.sleep(0.3)

    conn.close()
    if args.apply:
        print("\n写库完成。下一步：faithfulness_check 定向重判 + 重建卷 + 三方对账")
    else:
        print("\n[dry-run 结束，生产库未改动]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
