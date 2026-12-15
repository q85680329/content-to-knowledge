#!/usr/bin/env python
"""R216(2026-12-15):#22 幻觉清单补救——剥除优先、下架兜底。

背景
----
docs/幻觉待确认清单.md(2026-12-07)310 条 Whisper 幻觉嫌疑,标记分三类:
  A 机械类:命中已知幻觉句(明镜与点点/MING PAO CANADA/求三连)、
           ASR 卡带(同一句连说 N 次、单字连说几百次)
           → 转录文本层剥除即可,零语义损失,剥后交守护重摘。
  B 数字漂移:纠错环节改动数字(新增/丢失)
           → 重转取证:重出一份转录再走纠错,对照漂移是否复现。
  C 采样一致性:多次采样判有编造
           → 同 B,重转。

设计
----
用户裁定(2026-12-15 21:37):「补救优先,不删库」。本脚本两级:
  --strip        A 类机械剥除(core.hallucination 黑名单 + triage 的
                 strip_structural_noise 三条保守规则),verify_safe
                 不过关(剥后 <60% 或为空)的条目不动、只报告。
  --retranscribe B/C 类重置重转(check_transcript_coverage 同款:
                 delete transcripts + items.transcript_status=
                 'not_requested' → 守护自动重转)。keep_status=drop
                 的条目跳过(R213 B1 教训:drop 条目不进重转队列)。

--apply 前自动备份 DB,决策写入 decision-log.jsonl。默认 dry-run。

剥除后的条目 summaries.needs_rewrite=1,由守护用干净转录重产摘要,
faith_status 交 faithfulness_check 下一轮重判(R210e 同链路)。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

DB = ROOT / "config" / "state" / "catalog.sqlite3"
LIST_MD = ROOT / "docs" / "幻觉待确认清单.md"
DECISION_LOG = ROOT / "config" / "state" / "decision-log.jsonl"

UID_RE = re.compile(r"`(douyin:[0-9]+|bilibili:BV[0-9A-Za-z]+)`")


def load_list() -> list[dict]:
    """解析幻觉清单 → [{uid, markers:[类别...]}]。

    类别按标记原因行归并:A=命中已知幻觉句/连续重复, B=数字漂移,
    C=采样一致性。一行多标记全收。
    """
    entries: list[dict] = []
    cur: dict | None = None
    for line in LIST_MD.read_text(encoding="utf-8").splitlines():
        uids = UID_RE.findall(line)
        if uids and cur:
            cur["uid"] = uids[0]
            entries.append(cur)
            cur = None
            continue
        if line.startswith("## "):
            cur = {"title": line[3:].strip(), "uid": None, "markers": []}
        elif cur is not None and line.startswith("- 标记原因"):
            if "已知幻觉句" in line or "连续重复" in line:
                cur["markers"].append("A")
            if "数字漂移" in line:
                cur["markers"].append("B")
            if "采样一致性" in line:
                cur["markers"].append("C")
    missing = [e for e in entries if not e["uid"]]
    if missing:
        print(f"警告:{len(missing)} 条清单条目无 UID,跳过")
    return [e for e in entries if e["uid"]]


def backup_db() -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = DB.with_name(f"catalog.sqlite3.bak-pre-r216-{stamp}")
    shutil.copy2(DB, dst)
    return dst


def do_strip(uids: set[str], apply: bool) -> dict:
    from core.hallucination import KNOWN_PHRASES  # noqa: F401 (黑名单经 triage 引入)
    from triage_hallucination import strip_structural_noise, verify_safe

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    stats = {"ok": 0, "unchanged": 0, "unsafe": 0, "empty_after": 0,
             "no_transcript": 0, "dropped": 0, "chars_before": 0, "chars_after": 0}
    details: list[str] = []
    for uid in sorted(uids):
        row = conn.execute(
            "select t.text, t.polished, t.chars, i.keep_status, i.transcript_len"
            " from transcripts t join items i on i.uid=t.uid where t.uid=?",
            (uid,)).fetchone()
        if not row or not (row["text"] or "").strip():
            stats["no_transcript"] += 1
            continue
        if (row["keep_status"] or "") == "drop":
            stats["dropped"] += 1
            continue
        cleaned, detail = strip_structural_noise(row["text"])
        if cleaned == row["text"]:
            stats["unchanged"] += 1
            continue
        safe, reason = verify_safe(row["text"], cleaned)
        if not safe:
            if reason == "清理后正文为空":
                stats["empty_after"] += 1
                details.append(f"{uid} 整条皆幻觉(剥后为空)→ 留待人工")
            else:
                stats["unsafe"] += 1
                details.append(f"{uid} 不安全跳过:{reason}")
            continue
        stats["chars_before"] += row["chars"] or 0
        stats["chars_after"] += len(cleaned)
        if apply:
            conn.execute(
                "update transcripts set text=?, polished=0, chars=? where uid=?",
                (cleaned, len(cleaned), uid))
            conn.execute(
                "update items set transcript_len=? where uid=?",
                (len(cleaned), uid))
            conn.execute(
                "update summaries set needs_rewrite=1 where uid=? and uid in"
                " (select uid from summaries)", (uid,))
            details.append(f"{uid} 剥除 {row['chars']}→{len(cleaned)} 字 {detail}")
        else:
            details.append(f"{uid} (dry)剥除 {row['chars']}→{len(cleaned)} 字 {detail}")
        stats["ok"] += 1
    if apply:
        conn.commit()
    conn.close()
    return {"stats": stats, "details": details}


def do_retranscribe(uids: set[str], apply: bool) -> dict:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    stats = {"reset": 0, "skip_drop": 0, "skip_missing": 0}
    details: list[str] = []
    for uid in sorted(uids):
        item = conn.execute(
            "select keep_status, transcript_status from items where uid=?",
            (uid,)).fetchone()
        if not item:
            stats["skip_missing"] += 1
            continue
        if (item["keep_status"] or "") == "drop":
            stats["skip_drop"] += 1
            continue
        if apply:
            conn.execute("delete from transcripts where uid=?", (uid,))
            conn.execute(
                "update items set transcript_status='not_requested' where uid=?",
                (uid,))
            details.append(f"{uid} 已重置 → 守护自动重转")
        else:
            details.append(f"{uid} (dry)将重置重转")
        stats["reset"] += 1
    if apply:
        conn.commit()
    conn.close()
    return {"stats": stats, "details": details}


def log_decision(action: str, payload: dict, backup: Path | None) -> None:
    entry = {"ts": datetime.now().isoformat(timespec="seconds"),
             "action": action, "script": "fix_halluc_transcripts.py",
             **payload}
    if backup:
        entry["backup"] = backup.name
    with DECISION_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def write_report(grouped: dict, mode: str) -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = ROOT / "output" / f"R216-幻觉补救-{datetime.now():%Y-%m-%d}.md"
    lines = [f"# R216 幻觉清单补救({mode})\n", f"> {stamp}\n"]
    for name, res in grouped.items():
        lines.append(f"## {name}\n")
        lines.append(f"- 统计:`{res['stats']}`\n")
        for d in res["details"][:40]:
            lines.append(f"- {d}")
        if len(res["details"]) > 40:
            lines.append(f"- …(共 {len(res['details'])} 条)")
        lines.append("")
    lines += [
        "## 未闭环问题\n",
        "- A 类剥除后摘要由守护重产(needs_rewrite=1),faith_status 待重判",
        "- B/C 类重转后需复跑 detect_hallucination 对照漂移是否复现;"
        "复现者落「纠错环节缺陷」待修,不复现者出 clean",
        "- 剥后为空的整条幻觉条目待人工定终态\n",
        "## 下一轮计划\n",
        "1. 守护重摘 + faithfulness_check 重判跑完后复测清单残留\n",
        "2. B/C 重转完成后再出一轮 R216 复验报告\n",
    ]
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="#22 幻觉补救(剥除/重转)")
    ap.add_argument("--strip", action="store_true", help="A 类机械剥除")
    ap.add_argument("--retranscribe", action="store_true", help="B/C 类重置重转")
    ap.add_argument("--apply", action="store_true", help="落库(默认 dry-run)")
    args = ap.parse_args()
    if not args.strip and not args.retranscribe:
        ap.error("至少指定 --strip 或 --retranscribe")

    entries = load_list()
    print(f"清单条目 {len(entries)}")
    a_uids = {e["uid"] for e in entries if "A" in e["markers"]}
    bc_uids = {e["uid"] for e in entries if ("B" in e["markers"] or "C" in e["markers"])}
    print(f"A 类(机械剥除) {len(a_uids)} / B+C 类(重转) {len(bc_uids)}")

    backup = backup_db() if args.apply else None
    if backup:
        print(f"DB 已备份 → {backup.name}")

    grouped: dict[str, dict] = {}
    if args.strip:
        grouped["A 类剥除"] = do_strip(a_uids, args.apply)
    if args.retranscribe:
        grouped["B/C 类重转"] = do_retranscribe(bc_uids, args.apply)

    for name, res in grouped.items():
        print(f"\n[{name}] {res['stats']}")
        for d in res["details"][:12]:
            print(f"  - {d}")
        if len(res["details"]) > 12:
            print(f"  … 共 {len(res['details'])} 条")

    mode = "apply" if args.apply else "dry-run"
    rep = write_report(grouped, mode)
    print(f"\n报告:{rep}")
    if args.apply:
        log_decision("r216_halluc_fix", {"mode": mode, **{k: v["stats"] for k, v in grouped.items()}}, backup)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
