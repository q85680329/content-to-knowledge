"""忠实度结论的**证据新鲜度**（2026-12-18 用户拍板「机制+分级都做」第 1 项）。

## 问题：判定是一次性的，证据却是后到的

忠实度判定把结论固化进 ``summaries.faith_status``。但**转录与 OCR 是后到的**：
判定那一刻正文还没抓下来，于是判「正文无可核验内容」；等转录到货，正文早就有了，
却没人重判——``core.store.FAITH_PENDING_WHERE`` 只捡 ``faith_status`` 为空的条目，
已判 suspect 的永远不会回到待检池。

实测（2026-12-18 生产库）：

* 全库 **117 条**当初判「口播有效字 0」，现码实算 **43 ~ 11350 字**；
  最大的偏差是「纯干货 30 分钟讲解 AI 概念」那条，判定时 0 字、现码 11350 字。
* 队列里 A 类（摘要证据不足）23 条中 **19 条**属于这一类。
* 它们的 ``faith_note`` 至今写着「口播有效字 0 < 40」，与库里的真实正文直接矛盾。

这不是「规则写错了」，是**判定没跟着证据更新**——所以修法不是改阈值，是补机制。

## 机制

判定时本来就会把证据指纹写进 ``summaries.faith_evidence``（``fp=xxx``，v14 既有机制）。
本模块用**现码**重算指纹，与库里那份比对：

===============  ==========================================================
比对结果          处置
===============  ==========================================================
一致              结论仍然成立，不动（零成本）
不一致            证据已变 → 结论过时 → 清空 ``faith_status``
没有指纹          无从确认当初是按什么证据判的 → 按过时处理
===============  ==========================================================

清空后 ``FAITH_PENDING_WHERE`` 自动把它捡回待检池，由忠实度主流程重新判定
（要花 LLM，所以只清真正过时的，不做无差别重判）。

## 两条不能碰的红线

1. **人工「复核通过」的条目一律跳过**。用户点过「通过」= 终审，机器不能把它
   拉回队列（否则「完成一条后续不再提醒」不成立）。判定入口：
   ``core.store.is_human_approved``。
2. **不改判定结果，只改「要不要重判」**。本模块永远不写 ``faith_status='ok'`` 或
   ``'suspect'``，只把它置空让重判机制接手；结论由 ``scripts/faithfulness_check``
   现算现写。
"""

from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.evidence import (  # noqa: E402
    build_pack,
    has_verifiable_body,
    ocr_evidence_chars,
    ocr_label_items,
)
from core.store import HUMAN_APPROVE_MARK, in_volume_where  # noqa: E402

# faith_evidence 形如 "p4-2026-12-07|标题+口播纠错稿(fp=1aadf2493f2f)"
_FP_RE = re.compile(r"\(fp=([0-9a-f]{6,})\)")
# faith_note 里记录的判定时证据量，形如 "口播有效字 0 < 40"
_SPEECH_RE = re.compile(r"口播有效字 (\d+)")
# faith_evidence 的口径版本前缀（如 "p4-2026-12-18|"）
_VER_RE = re.compile(r"^(p\d[\w\-]*)")


def _stored_ver(faith_evidence: str | None) -> str:
    """从 faith_evidence 里取出判定时的口径版本（没有就返回空串）。"""
    m = _VER_RE.match((faith_evidence or "").strip())
    return m.group(1) if m else ""


def _current_ver() -> str:
    """当前忠实度判定口径版本（与 scripts.faithfulness_check 同源）。"""
    try:
        from scripts.faithfulness_check import PROMPT_VERSION
        return PROMPT_VERSION
    except Exception:  # noqa: BLE001 — 取不到版本就退回"不比版本"
        return ""


def _stored_fp(faith_evidence: str | None) -> str:
    """从 faith_evidence 里取出判定时的证据指纹（没有就返回空串）。"""
    m = _FP_RE.search(faith_evidence or "")
    return m.group(1) if m else ""


def _human_approved(faith_note: str | None) -> bool:
    """人工复核通过（终审）→ 机器不得翻案。

    与 ``core.store.is_human_approved`` 同一判据（单参数调用）。
    """
    return HUMAN_APPROVE_MARK in (faith_note or "")


def scan_stale(conn: sqlite3.Connection, limit: int | None = None) -> dict[str, Any]:
    """只读扫描：找出判定时证据已变、结论已过时的条目。

    覆盖两类：

    1. **suspect 且证据已变** —— 转录/OCR 后到货，判定时的「证据不足」已不成立。
    2. **ok 但口径已变** —— 结论本身没过期，但它是用**旧口径**判的，而新口径
       下它其实过不了证据闸门（2026-12-18 实测 57 条：旧口径的「口播有效字」
       回退到了画面文字，于是图文条目被蒙混放行）。这类要重判，不重判就会
       变成「口径改了、存量没跟上」——正是本模块要消灭的那类漂移。

    Returns:
        {"checked": int, "stale": [{"uid", "title", "reason", "old_fp", "new_fp"}],
         "protected": int}
    """
    cur_ver = _current_ver()
    sql = (
        "select s.uid, i.title, s.faith_evidence, s.faith_note, s.faith_status "
        "from summaries s join items i on i.uid = s.uid "
        # 【R262，2026-12-18】'insufficient'（证据不足）**必须**进扫描范围。
        # 本模块存在的意义就是「证据后来到货 → 结论过时 → 重判」。
        # 证据不足这一类恰恰是「证据最可能后来到货」的（转录/OCR 后到），
        # 漏掉它就等于 R240 的机制对新状态完全失效——证据到了也没人重判。
        # 漏改的后果是静默的：条目永远停在 insufficient，摘要永远不可核验。
        f"where s.status = 'ok' and s.faith_status in ('suspect', 'ok', 'insufficient') "
        f"and {in_volume_where('i')} "
        "order by s.uid"
    )
    params: tuple = ()
    if limit:
        sql += " limit ?"
        params = (int(limit),)

    checked = 0
    protected = 0
    stale: list[dict[str, Any]] = []
    for row in conn.execute(sql, params):
        uid = row["uid"]
        note = row["faith_note"] or ""
        if _human_approved(note):
            protected += 1
            continue
        is_suspect = (row["faith_status"] or "") in ("suspect", "insufficient")
        if not is_suspect:
            # ok 条目：只有「口径版本失配 且 新口径下证据不足」才需要重判。
            # 否则（fp 一致 / 新口径仍达标）一律不动——全库 ok 有 3793 条，
            # 无差别重判要烧 3793 次 LLM。
            old_ver = _stored_ver(row["faith_evidence"])
            if not cur_ver or not old_ver or old_ver == cur_ver:
                continue
            pack = build_pack(conn, uid)
            if pack is None:
                continue
            speech = pack.effective_speech_chars
            ocr_c = ocr_evidence_chars(pack.ocr_text)
            lab = len(ocr_label_items(pack.ocr_text))
            if has_verifiable_body(speech, pack.ocr_text):
                continue
            # 旧口径下它是被「口播有效字=画面文字字数」放行的
            old_speech = pack.effective_body_chars
            if old_speech < 40:
                continue
            checked += 1
            stale.append({
                "uid": uid,
                "title": (row["title"] or "")[:80],
                "reason": (f"口径已升级（{old_ver} → {cur_ver}），新口径下证据不足"
                           f"（旧口径口播 {old_speech} 字其实是画面文字字数）"),
                "old_fp": _stored_fp(row["faith_evidence"]) or "(无)",
                "new_fp": pack.fingerprint or "(无)",
            })
            continue
        checked += 1
        old_fp = _stored_fp(row["faith_evidence"])
        pack = build_pack(conn, uid)
        if pack is None:
            continue
        new_fp = pack.fingerprint or ""
        if old_fp:
            if old_fp == new_fp:
                continue
            reason = "证据指纹已变"
        else:
            # 没有指纹（判定时走的是规则分支、没写 evidence）——退一步用
            # 证据量比对：note 里记着判定时的口播有效字，与现码的
            # has_verifiable_body 比。
            #   现码仍判「无可核验正文」→ 原结论**仍然成立**，不用重判
            #     （否则每次扫都白跑一轮 LLM）；
            #   现码已有可核验正文 → 转录/OCR 后来到货了，结论确已过时。
            speech = pack.effective_speech_chars
            ocr_c = ocr_evidence_chars(pack.ocr_text)
            lab = len(ocr_label_items(pack.ocr_text))
            if not has_verifiable_body(speech, pack.ocr_text):
                continue
            old_speech = _SPEECH_RE.search(note)
            reason = (f"证据后来到货（判定时口播 {old_speech.group(1) if old_speech else '?'} 字"
                      f" → 现码 {speech} 字）")
        stale.append({
            "uid": uid,
            "title": (row["title"] or "")[:80],
            "reason": reason,
            "old_fp": old_fp or "(无)",
            "new_fp": new_fp or "(无)",
        })
    return {"checked": checked, "stale": stale, "protected": protected}


def invalidate_stale(conn: sqlite3.Connection, apply: bool = False,
                      limit: int | None = None) -> dict[str, Any]:
    """把判定已过时的 suspect 条目清空 ``faith_status``，让重判机制接手。

    Args:
        apply: False = 只报告不改库（默认）；True = 真清。
    Returns:
        {"checked", "invalidated", "protected", "stale": [...]}
    """
    res = scan_stale(conn, limit=limit)
    stale = res["stale"]
    if apply:
        from core.db_retry import _execute_locked
        for item in stale:
            # 只清 faith_status，不写结论。faith_note 保留（历史留痕），
            # 下一轮重判会覆盖它。needs_rewrite 一并清：旧的"要重写"标记
            # 基于过时证据，别让它继续占重写池。
            _execute_locked(
                conn,
                "update summaries set faith_status='', needs_rewrite=0 where uid=?",
                (item["uid"],),
            )
        conn.commit()
    return {
        "checked": res["checked"],
        "invalidated": len(stale) if apply else 0,
        "would_invalidate": len(stale),
        "protected": res["protected"],
        "stale": stale,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    from pathlib import Path

    from core.store import connect

    ap = argparse.ArgumentParser(
        description="找出并清空判定时证据已变的忠实度结论（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真清库（清空 faith_status）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=不限）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    db = Path("config/state/catalog.sqlite3")
    with connect(db) as conn:
        res = invalidate_stale(conn, apply=args.apply,
                               limit=args.limit or None)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"扫描 {res['checked']} 条 suspect（人工已通过 {res['protected']} 条跳过）")
        print(f"判定已过时：{res['would_invalidate']} 条"
              + ("→ 已清空 faith_status" if args.apply else "（dry-run，加 --apply 才清）"))
        for item in res["stale"][:30]:
            print(f"  {item['uid'][:32]:34s} {item['reason']:16s} "
                  f"{item['old_fp']} → {item['new_fp']}  {item['title'][:30]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
