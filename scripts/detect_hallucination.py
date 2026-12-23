#!/usr/bin/env python
"""给已有转录补跑幻觉检测（文本层规则），并生成人工确认清单。

转录时（transcribe_batch）已带段级信号实时检测；这个脚本负责两件事：
1. 历史数据补扫：halluc_status 为空的行，跑纯文本规则（重复字/重复句/黑名单）
2. 出确认清单：把 suspect 的渲染成 markdown，交给人在 ima/本地过目

清单只列证据，不删内容——是不是幻觉由人判断。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.hallucination import detect_text, numeric_drift  # noqa: E402
from core.selfcheck import check_consistency  # noqa: E402  Q47 采样一致性
from core.store import is_human_approved  # noqa: E402  R260 人工终审保护单一口径

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"


def _extract_flags(note_raw: str) -> list[str]:
    """从 halluc_note 里取出可疑点列表。

    **note 有两种格式**（实测）：
    - JSON：`{"flags": [...], "review": [...]}`（transcribe 段级检测写的）
    - 纯文本：`单字 'x' 连续重复 30 次；命中已知幻觉句「…」`（rescan 写的）

    只认 JSON 的话，纯文本那批（有 62 条 suspect）会被全部跳过——
    实测第一次跑只检查了 10 条，因为绝大多数 note 的 flags 是空的。
    """
    note_raw = (note_raw or "").strip()
    if not note_raw:
        return []
    if note_raw.startswith("{"):
        try:
            data = json.loads(note_raw)
        except json.JSONDecodeError:
            return []
        flags = data.get("flags") or []
        return [f for f in flags if f]
    # 纯文本：按「；」拆，每段就是一个可疑点
    parts = [p.strip() for p in note_raw.replace("\n", "；").split("；")]
    return [p for p in parts if p and len(p) > 3]


def _run_selfcheck(conn: sqlite3.Connection, limit: int = 0) -> dict:
    """Q47：对规则层有 flags 的条目跑采样一致性判定。"""
    # 【2026-12-05 修】limit 之前作用在 SQL 上（取前 N 条**全部**转录），
    # 而 2367 条里只有 132 条带可疑点 → limit=200 实际只检查到 15 条。
    # 现在改成：先筛出「有可疑点」的，再取前 N 条。
    sql = """
        select t.uid, t.text, t.halluc_status, t.halluc_note
        from transcripts t join items i on i.uid = t.uid
        where t.status = 'ok' and t.chars > 0
          and (t.halluc_note like '%flags%' or t.halluc_note != '')
          -- R23：只判会进知识库的条目。keep_status='drop' 的（带货/广告，
          -- 实测 50 条）无论判成什么都进不了卷，重判纯属烧 GPU。
          and coalesce(i.keep_status, '') != 'drop'
    """
    rows = conn.execute(sql).fetchall()
    # 先筛出真正有可疑点的（note 格式两种，见 _extract_flags）
    rows = [r for r in rows if _extract_flags((r["halluc_note"] or "").strip())]
    # 【R260 修】人工终审条目不参与采样投票，也不被投票结果覆盖。
    # 采样只是「模型意见」，人工看过拍板的结论优先于模型意见。
    # 口径与 rescan_hallucination.py 一致（store.is_human_approved 单一口径）。
    rows = [r for r in rows if not is_human_approved(r["halluc_note"])]
    if limit > 0:
        rows = rows[:int(limit)]
    checked = suspect = cleared = unstable = 0
    for i, row in enumerate(rows, 1):
        note_raw = (row["halluc_note"] or "").strip()
        flags = _extract_flags(note_raw)
        checked += 1
        res = check_consistency(row["text"] or "")
        try:
            old_note = json.loads(note_raw) if note_raw.startswith("{") else {}
        except (json.JSONDecodeError, AttributeError):
            old_note = {}
        old_note["selfcheck"] = {
            "votes": res.votes, "total": res.total, "status": res.status,
        }
        if res.note:
            old_note["selfcheck_note"] = res.note

        old_status = row["halluc_status"]
        if old_status == "suspect" and res.status == "clean":
            # 规则误伤：采样一致认为没有编造 → 放回主卷
            old_note["flags"] = []
            old_note["review"] = []
            old_note["cleared_by"] = "SelfCheckGPT 一致判无编造"
            conn.execute(
                "update transcripts set halluc_status='clean', halluc_note=? "
                "where uid=?",
                (json.dumps(old_note, ensure_ascii=False), row["uid"]),
            )
            cleared += 1
        elif res.status == "suspect":
            old_note["flags"] = list(old_note.get("flags") or []) + [
                f"采样一致性：{res.votes}/{res.total} 次认为有编造"]
            conn.execute(
                "update transcripts set halluc_status='suspect', halluc_note=? "
                "where uid=?",
                (json.dumps(old_note, ensure_ascii=False), row["uid"]),
            )
            suspect += 1
        elif res.status == "unstable":
            old_note["flags"] = list(old_note.get("flags") or []) + [
                f"采样不一致：{res.votes}/{res.total}"]
            conn.execute(
                "update transcripts set halluc_note=? where uid=?",
                (json.dumps(old_note, ensure_ascii=False), row["uid"]),
            )
            unstable += 1
        # 【R23】必须**每条**提交，不能每 10 条一次：每条本身就要跑 3 次
        # LLM 调用（约 10~15 秒），10 条攒一个事务等于持写锁 2 分钟，
        # core.schema_llm._log_call 用独立连接写 llm_calls 会一直撞锁
        # （实测日志刷满「记账失败：database is locked」，成本表整段缺失）。
        # 同一坑在 faithfulness_check（R19）已经踩过一次。
        conn.commit()
    conn.commit()
    return {"checked": checked, "suspect": suspect,
            "cleared": cleared, "unstable": unstable}


def rescan(conn: sqlite3.Connection, limit: int = 0,
           selfcheck: bool = False, selfcheck_limit: int = 0) -> int:
    # R30：只补扫「未检」。历史 clean 的重审改由 --rescan-clean 显式触发。
    # 旧版把 clean 一起放进 limit 200 的池子且没有排序：老 clean 占满名额，
    # 新入库的未检条目排不进去 → 补扫「无进展」、守护误判停滞；
    # 而且每轮都用规则结果覆盖 clean 行的 note，会把采样一致性 / 人工复核
    # 留下的痕迹抹掉。规则变更后跑一次 --rescan-clean 即可，且只升级不覆盖。
    sql = """
        select t.uid, t.native_id, t.text, t.halluc_status, i.platform
        from transcripts t join items i on i.uid = t.uid
        where t.status = 'ok' and t.chars > 0
          and (t.halluc_status = '' or t.halluc_status is null)
        order by t.uid
    """
    if limit > 0:
        sql += f" limit {int(limit)}"
    rows = conn.execute(sql).fetchall()
    clean = suspect = 0
    # Q81（2026-12-05）：每 10 条一 commit 缩短写锁窗口（本脚本为纯规则
    # 判定无 LLM 调用，事务窗本来就短，此处是与其他审查脚本保持同一节奏）。
    for i, row in enumerate(rows, 1):
        result = detect_text(row["text"] or "", row["platform"])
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

    # ---------------------------------------------------------------- Q47
    # 采样一致性（SelfCheckGPT）：对**规则层已标 flags** 的条目再跑 N 次
    # LLM 采样，看模型对「这段有没有编造」的判断是否一致。
    #
    # 只对有 flags 的条目跑——规则层 clean 的是绝大多数真内容，让 LLM 逐条
    # 采样 3 次会多花几十倍的钱，而这些条目本来就不该有问题。
    #
    # 判定：规则 suspect + 采样多数说有 → 保持 suspect（隔离）
    #       规则 suspect + 采样都说没有 → 降级 clean（规则误伤，放回主卷）
    #       规则 clean   + 采样不一致 → 标 unstable（可疑但不放行，写 note）
    if selfcheck:
        res = _run_selfcheck(conn, limit=selfcheck_limit)
        print(f"采样一致性：检查 {res['checked']} 条 → "
              f"确认幻觉 {res['suspect']}，规则误伤放回 {res['cleared']}，"
              f"不稳定 {res['unstable']}")

    # 纠错数字漂移补扫：纠错脚本上线数字校验前的存量（polish ok）没有这层
    # 检查。已标 suspect 的保留原标记（复合污染优先级更高），clean 才补标。
    #
    # 【R260 修】必须跳过**人工终审**条目，且不得覆盖它们的 note。
    # 实测三条人工通过条目会被本段冲销：
    #   douyin:7206106336805899531（note 含「用户复核通过」）
    #   douyin:7717647329456688393 / douyin:7591462072031812954（note='复核通过'）
    # 三条都是 clean + drift 非空 → 本段原本会重新标 suspect 并**整段覆盖**
    # 人工备注，把「复核通过」四个字抹掉（人工终审结论就此丢失）。
    # 口径与 scripts/rescan_hallucination.py 一致：store.is_human_approved
    # 单一口径（不要自己写「用户复核通过」字面匹配，控制台/手机端写的
    # 是「复核通过」，字面匹配会漏掉一批）。
    rows = conn.execute(
        """
        select uid, text, polished, halluc_status, halluc_note from transcripts
        where status = 'ok' and chars > 0 and polish_status = 'ok'
          and polished is not null and polished != ''
        """
    ).fetchall()
    drift = 0
    drift_skipped_human = 0
    drift_skipped_suspect = 0
    for row in rows:
        note = numeric_drift(row["text"] or "", row["polished"] or "")
        if not note:
            continue
        if row["halluc_status"] == "suspect":
            drift_skipped_suspect += 1
            continue
        if is_human_approved(row["halluc_note"]):
            drift_skipped_human += 1
            continue
        drift += 1
        import json as _json

        conn.execute(
            "update transcripts set halluc_status='suspect', halluc_note=? where uid=?",
            (_json.dumps({"flags": [f"数字漂移：{note}"], "review": []},
                         ensure_ascii=False), row["uid"]),
        )
    conn.commit()
    print(f"纠错数字漂移补扫 {len(rows)} 条：suspect {drift}"
          f"（已 suspect 跳过 {drift_skipped_suspect}，人工终审跳过 {drift_skipped_human}）")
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
    path = ROOT / "docs" / "幻觉待确认清单.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"清单已写入 {path}（{len(rows)} 条）")
    return path


def rescan_clean(conn: sqlite3.Connection, limit: int = 0) -> dict[str, int]:
    """用当前文本规则重审 halluc_status='clean' 的历史转录（R30）。

    为什么要单开一个开关：守护的 count_pending_halluc() 只算「未检」，
    规则升级（新增短语循环检测）后，老 clean 永远不会再进补扫队列。
    一次性重扫即可把漏网捞回来。

    只升级 clean→suspect；仍判 clean 的行**不动**（保留采样一致性 / 人工
    复核写进 note 的痕迹，不被规则结果覆盖）。
    """
    sql = (
        "select t.uid, t.text, t.halluc_note, i.platform "
        "from transcripts t join items i on i.uid = t.uid "
        "where t.status='ok' and t.chars > 0 and t.halluc_status='clean'"
    )
    if limit > 0:
        sql += f" limit {int(limit)}"
    rows = conn.execute(sql).fetchall()
    upgraded = 0
    skipped_human = 0
    skipped_non_asr = 0
    for row in rows:
        result = detect_text(row["text"] or "", row["platform"])
        if result.status != "suspect":
            continue
        # 【B19 修】入库时有意跳过幻觉检测的非 ASR 文本（B站字幕/公众号正文/
        # 通用文章）不得被 --rescan-clean 误升级——detect_text 只按 platform
        # 跳过文档平台，不认 halluc_note。实测 20 条歌词/真实重复/零宽字符
        # 会被误判 suspect → 隔离建卷（详见审查禁错清单 §7.14）。
        if store.is_non_asr_skipped(row["halluc_note"]):
            skipped_non_asr += 1
            continue
        # 【R260 修】人工终审条目不得被规则升级冲销（与 rescan_hallucination.py
        # 同口径）。实测 douyin:7591462072031812954 是 clean + note='复核通过'
        # 且 detect_text 判 suspect → 本段原本会把它升级成 suspect 并覆盖
        # 人工备注。人工看过拍板的结论优先于机器规则。
        if is_human_approved(row["halluc_note"]):
            skipped_human += 1
            continue
        try:
            old = json.loads(row["halluc_note"] or "{}")
        except (json.JSONDecodeError, TypeError):
            old = {}
        note = {
            "flags": list(old.get("flags") or []) + list(result.flags),
            "review": list(old.get("review") or []) + list(result.review[:6]),
        }
        conn.execute(
            "update transcripts set halluc_status='suspect', halluc_note=? where uid=?",
            (json.dumps(note, ensure_ascii=False), row["uid"]),
        )
        upgraded += 1
        conn.commit()   # 纯规则、无 LLM；短事务即可
    conn.commit()
    print(f"clean 重审 {len(rows)} 条：升级 suspect {upgraded} 条（规则版本变化），"
          f"人工终审跳过 {skipped_human} 条，非 ASR 跳过 {skipped_non_asr} 条")
    return {"checked": len(rows), "upgraded": upgraded,
            "skipped_human": skipped_human, "skipped_non_asr": skipped_non_asr}


def main() -> int:
    parser = argparse.ArgumentParser(description="补扫幻觉检测 + 出人工确认清单")
    parser.add_argument("--report-only", action="store_true", help="不补扫，只出清单")
    parser.add_argument("--rescan-clean", action="store_true",
                        help="R30：用现行文本规则重审历史 clean 转录，只升级漏网为 suspect")
    parser.add_argument("--limit", type=int, default=0,
                        help="单轮补扫条数上限，0 为不限（守护常态接入用 200，Q61）")
    parser.add_argument("--selfcheck", action="store_true",
                        help="Q47：对规则层有 flags 的条目跑采样一致性判定"
                             "（SelfCheckGPT，每条采样 3 次问模型）")
    parser.add_argument("--selfcheck-limit", type=int, default=0,
                        help="采样一致性的条数上限（每条 3 次 LLM 调用，先小批量试）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)

    if not args.report_only:
        rescan(conn, limit=args.limit,
               selfcheck=args.selfcheck,
               selfcheck_limit=args.selfcheck_limit)
        if args.rescan_clean:
            rescan_clean(conn)

    counts = store.halluc_stats(conn)
    print(f"现状：clean {counts['clean']} / suspect {counts['suspect']} / 未检 {counts['unchecked']}")

    write_review_list(conn)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
