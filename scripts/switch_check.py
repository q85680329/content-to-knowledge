#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""切生产前置检查（只读）。回答一个问题：现在能不能切。

为什么要单独有这一步
--------------------
切生产的动作是四步：升 POLICY_VERSION → 全库重判 → 重建全部卷 → 重启守护。
其中「全库重判」会改写库内每一条判定，「重建卷」会覆盖 ima-export/*.md 全部
文件。做完之后唯一的路是回滚，而回滚要付出一整天的数据。
（不写死条数与卷数：这两个数会随救援/新增收藏变化，以脚本实测为准。）

所以切之前必须逐项确认「证据齐了、备份有、差异看清了」。这些条件分散在
待办计数、备份目录、差异报告三处，靠人眼核对必然漏项——本项目已经因为
「口径分叉是静默的」踩过四次。

本脚本只读，不改任何数据，可以反复跑。全部 ✓ 才动手。

用法
----
    python scripts/switch_check.py
"""

from __future__ import annotations

import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

DB = ROOT / "config" / "state" / "catalog.sqlite3"
BK_DIRS = [ROOT / "backups", ROOT / "config" / "state" / "backups"]
# 待办清零才叫「证据齐了」：这一列有空，切完还得再切一次
CLEAR_STAGES = ("transcribe", "polish", "summarize", "rewrite",
                "images", "keyframes", "faith", "halluc")


def _row(name: str, ok: bool, detail: str) -> tuple[str, bool, str]:
    return (name, ok, detail)


def check_pending() -> tuple[str, bool, str]:
    """待办必须清零。带证据不齐就切，等于把「还没查」写成终态。"""
    try:
        import pipeline_supervisor as sup
        s = sup.pending_counts()
    except Exception as exc:  # noqa: BLE001
        return _row("流水线待办", False, f"取不到：{type(exc).__name__}: {exc}")
    left = {k: v for k, v in s.items() if k in CLEAR_STAGES and v}
    if left:
        return _row("流水线待办", False,
                    "未清零 " + "、".join(f"{k} {v}" for k, v in left.items()))
    return _row("流水线待办", True, "全部清零")


def check_backup() -> tuple[str, bool, str]:
    """必须有一份「今天做的活」在里面的备份，且 schema 是当前版本。

    12-08 那次教训：最新备份停在 13:13，人工裁定 0 条、没有 evidence_fp。
    真回滚等于抹掉一整天。所以这里比的是「备份里的人工裁定数」，不是时间。
    """
    files = sorted(((p, datetime.fromtimestamp(p.stat().st_mtime))
                    for d in BK_DIRS if d.is_dir() for p in d.glob("*.sqlite3")),
                   key=lambda t: t[1], reverse=True)
    if not files:
        return _row("备份", False, "没有任何备份")
    from core.store import SCHEMA_VERSION

    live_hd = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True).execute(
        "select count(*) from human_decisions where undone=0").fetchone()[0]
    newest, mtime = files[0]
    conn = sqlite3.connect(f"file:{newest.as_posix()}?mode=ro", uri=True)
    try:
        sch = conn.execute("pragma user_version").fetchone()[0]
        try:
            hd = conn.execute(
                "select count(*) from human_decisions where undone=0").fetchone()[0]
        except sqlite3.Error:
            hd = -1
    finally:
        conn.close()
    age_h = (datetime.now() - mtime).total_seconds() / 3600
    problems = []
    if sch != SCHEMA_VERSION:
        problems.append(f"schema {sch} ≠ 线上 {SCHEMA_VERSION}")
    if hd < live_hd:
        problems.append(f"备份里人工裁定 {hd} < 线上 {live_hd}（回滚会丢裁决）")
    detail = (f"{newest.name}｜{age_h:.1f} 小时前｜schema {sch}｜人工裁定 {hd}")
    if problems:
        return _row("备份", False, detail + "｜" + "；".join(problems))
    return _row("备份", True, detail)


def check_evidence_complete() -> tuple[str, bool, str]:
    """证据待补（V_FRAME）必须归零，否则重判结果和切完再跑一遍不一样。"""
    from core.forms import from_row as form_from_row

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "select * from items where decision_layer != 'excluded'").fetchall()
    finally:
        conn.close()
    pending = 0
    for r in rows:
        if form_from_row(r).pending:
            pending += 1
    if pending:
        return _row("证据齐备", False, f"{pending} 条证据还在路上（关键帧未抽完）")
    return _row("证据齐备", True, "无待补证据条目")


def check_layers_consistent() -> tuple[str, bool, str]:
    """库里层与态必须自洽：每层的 status 只能是规定的那一个。"""
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        bad = conn.execute(
            "select decision_layer, decision_status, count(*) from items"
            " group by 1,2").fetchall()
    finally:
        conn.close()
    expect = {"core": "keep", "asset": "keep", "review": "hold", "excluded": "drop"}
    wrong = [f"{l}/{s} {n}" for l, s, n in bad
             if l in expect and s != expect[l]]
    unknown = [f"{l}/{s} {n}" for l, s, n in bad if l not in expect]
    if wrong or unknown:
        return _row("层态自洽", False, "；".join(wrong + unknown))
    return _row("层态自洽", True, "、".join(f"{l}/{s} {n}" for l, s, n in sorted(bad)))


def check_policy_version() -> tuple[str, bool, str]:
    """还没切的时候应停在旧版本；切完应是 a17-form-2。两种都是「已知状态」。"""
    from core import decision_policy as dp

    src = (ROOT / "core" / "decision_policy.py").read_text(encoding="utf-8")
    m = re.search(r'^POLICY_VERSION\s*=\s*"([^"]+)"', src, re.M)
    cur = m.group(1) if m else "?"
    if cur == dp.POLICY_VERSION_FORM:
        return _row("口径版本", True, f"已切换（{cur}）")
    return _row("口径版本", True,
                f"未切换（{cur}）→ 目标 {dp.POLICY_VERSION_FORM}")


def check_diff_report() -> tuple[str, bool, str]:
    """差异报告要够新：切之前的判断依据必须是基于当前证据算的。

    **只认默认变体**（`decision-diff-<date>.md`）。`decision_diff.py` 现在会额外
    产出 `-strict` / `-nogate` / `-strict-nogate` 三份候选变体的报告，它们通常
    比默认那份更新；按 mtime 取最新会把「候选口径的数字」当成「要切的口径的
    数字」——结论就悄悄换了。
    """
    files = [p for p in ROOT.glob("output/decision-diff-*.md")
             if not re.search(r"-(strict|nogate)(-|\.md$)", p.name)]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return _row("差异报告", False, "没有 decision-diff 报告")
    p = files[0]
    age_h = (datetime.now() - datetime.fromtimestamp(p.stat().st_mtime)).total_seconds() / 3600
    txt = p.read_text(encoding="utf-8", errors="replace")[:4000]
    m = (re.search(r"证据待补[^\d]{0,8}(\d+)", txt)
         or re.search(r"待补证据[^\d]{0,8}(\d+)", txt))
    pend = m.group(1) if m else "?"
    if age_h > 12:
        return _row("差异报告", False, f"{p.name}｜{age_h:.1f} 小时前，太旧，需重跑")
    return _row("差异报告", True, f"{p.name}｜{age_h:.1f} 小时前｜报告内待补证据 {pend}")


def main() -> int:
    checks = [
        check_pending(),
        check_evidence_complete(),
        check_backup(),
        check_diff_report(),
        check_layers_consistent(),
        check_policy_version(),
    ]
    print("切生产前置检查")
    print("=" * 78)
    for name, ok, detail in checks:
        print(f"  {'✓' if ok else '✗'} {name:8} {detail}")
    print("=" * 78)
    blocked = [name for name, ok, _ in checks if not ok]
    if blocked:
        print(f"结论：还不能切（{len(blocked)} 项未通过：{'、'.join(blocked)}）")
        return 1
    print("结论：可以切。建议顺序：")
    print("  1) backup_guard.py --snapshot --tag pre-switch（若上面备份不是刚打的）")
    print("  2) 升 core/decision_policy.py 的 POLICY_VERSION → "
          "a17-form-2，decide() 改走 _decide(form_aware=True)")
    print("  3) python scripts/shadow_decision.py --apply --only-unmarked")
    print("  4) python scripts/redecide_stale.py --apply")
    print("  5) build_briefing --all → build_kb --export → topic_grow overview"
          " → build_preview")
    print("  6) 重启守护（schtasks /run /tn DouyinKB_PipelineDaemon）")
    print("  7) 核对卷数与分层计数，跑 selfcheck + pytest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
