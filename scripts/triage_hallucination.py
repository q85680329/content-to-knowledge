#!/usr/bin/env python
"""致幻与漂移的分级处置：把「确定是噪声」和「需要人判断」分开。

问题
----
幻觉检测目前只有一个二值结论：clean / suspect。200 条 suspect 里混着
三类完全不同的东西，人工逐条看很费劲：

  A 类·确定噪声（188 条）
     命中已知幻觉句（明镜与点点、求三连字幕组尾巴）、同一句连说 3 次、
     单字连说几百次——这些是 Whisper 在纯音乐/静音段编出来的固定套路，
     判定依据是「结构性证据」（同一句话重复三次、一个字重复 221 次），
     不是「内容像不像」。这类不需要人判断。

  B 类·数字漂移（24 条）
     纠错环节改动了数字。需要对照原文判断是「纠错改错了」还是
     「原文本来就是幻觉重复」。

  C 类·语义存疑（少数）
     转录内容与视频主题不符、跨条目逐字相同——这类最危险，
     必须人看。

本脚本做什么
------------
1. 读所有 suspect，按 flags 分成 A/B/C 三类，输出报告；
2. A 类自动处置：从正文里删掉确认是幻觉的那几句，转录与纠错后正文同步清理，
   然后把 halluc_status 改回 clean；
   ——这一步必须极保守：只删「完整匹配到已知幻觉句」的片段，
   重复句只删多出来的副本、保留一份，绝不整段丢弃；
3. B/C 类保持 suspect，留在待复核卷等人工拍板。

安全约束
--------
- 默认 dry-run，必须 --apply 才写库；
- 写库前自动备份数据库；
- 删改正文前逐条校验：清理后的正文长度不得低于原长的 60%，
  且必须仍含关键数字（原文里的数字一个都不能少）；
- 任一条校验不过就整条跳过，只报告不修改。

用法：
  python scripts/triage_hallucination.py            # 只报告
  python scripts/triage_hallucination.py --apply    # 执行 A 类自动清理
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.hallucination import KNOWN_PHRASES  # noqa: E402
from core.md_report import Report  # noqa: E402
from core.numeric import normalize_numeric_tokens  # noqa: E402
from core.store import backup_database  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT = ROOT / "output" / "致幻分级处置报告.md"

# A 类判定：flags 里出现这些关键词就算「结构性噪声」
_STRUCTURAL = (
    "命中已知幻觉句",
    "疑似「求三连」幻觉句式",
    "疑似字幕组幻觉句式",
    "疑似 Amara 幻觉句式",
    "同一句连说",
    "单字",
)
# B 类判定
_DRIFT = ("数字漂移",)


def classify(flags: list[str]) -> str:
    """返回 A / B / C。"""
    joined = "；".join(flags)
    if any(d in joined for d in _DRIFT):
        return "B"
    if any(s in joined for s in _STRUCTURAL):
        return "A"
    return "C"


def _sentences(text: str) -> list[str]:
    """切句，保留句末标点。

    原实现用 re.split 直接切、再用 "。".join 重组，会把所有句末标点
    统一成句号——「效果有多好呢?」变成「效果有多好呢。」。
    这会破坏正文标点（可读性下降），也可能让后续忠实度校验把
    「标点不同」误判成内容差异。所以这里保留原始标点。
    """
    parts = re.split(r"([。！？；!?;\n]+)", text)
    out: list[str] = []
    i = 0
    while i < len(parts):
        chunk = parts[i]
        if chunk and chunk.strip():
            end = parts[i + 1] if i + 1 < len(parts) else ""
            out.append(chunk + end)
        i += 2
    return out


def strip_structural_noise(text: str) -> tuple[str, dict]:
    """删掉结构性幻觉片段。返回 (清理后正文, 处置明细)。

    极保守的三条规则：
    1. 只删「整句命中已知幻觉黑名单」的句子（黑名单是固定套路，不是内容）；
    2. 同一句连说多次时，只保留第一份，删掉后面的副本；
    3. 单字连续重复 ≥20 次的片段，把连续重复压成一个字。

    除此之外一个字都不动——宁可留噪声，也不能误删真实内容。
    """
    detail = {"黑名单句": 0, "重复句副本": 0, "重复字": 0}

    # 规则 1：整句命中黑名单 → 删整句
    sents = _sentences(text)
    kept: list[str] = []
    for sent in sents:
        low = sent.lower().strip()
        if any(phrase in low for phrase in KNOWN_PHRASES):
            detail["黑名单句"] += 1
            continue
        kept.append(sent)
    if detail["黑名单句"]:
        text = "".join(kept)

    # 规则 2：同一句连续重复 → 只留第一份
    sents = _sentences(text)
    out: list[str] = []
    prev = None
    for sent in sents:
        key = "".join(ch for ch in sent if ch.isalnum())
        if key and key == prev:
            detail["重复句副本"] += 1
            continue
        out.append(sent)
        prev = key
    text = "".join(out)

    # 规则 3：单字连续重复 ≥20 → 压成一个
    def squash(m: re.Match) -> str:
        detail["重复字"] += 1
        return m.group(1)
    text = re.sub(r"(.)\1{19,}", squash, text)

    return text, detail


def verify_safe(original: str, cleaned: str) -> tuple[bool, str]:
    """清理后的正文必须仍然安全：长度够、数字没丢、还剩实质内容。

    返回 (是否可按 clean 处置, 原因)。返回 False 但原因为
    「清理后正文为空」时，表示这条整条都是幻觉——它该落 empty 终态，
    而不是 clean（clean 意味着「内容有效」，对空内容是误标）。
    """
    if not cleaned.strip():
        return False, "清理后正文为空"
    if len(cleaned) < len(original) * 0.6:
        return False, f"清理后长度 {len(cleaned)} < 原长 60%（{len(original)}）"
    # 数字不能丢：原文里出现的数字，清理后必须都还在。
    #
    # 但要排除「数字本来就在被删的幻觉句里」的情况——Whisper 幻觉句
    # 里也会带数字（「请不吝点赞3次支持明镜」），整句删掉后那个数字自然
    # 消失，那是正确的清理，不是丢内容。只对「原文中不在幻觉句里的数字」
    # 做校验。
    src_nums = normalize_numeric_tokens(original)
    dst_nums = normalize_numeric_tokens(cleaned)
    lost = sum((src_nums - dst_nums).values())
    if lost:
        # 用「只删幻觉句后仍存在的数字」做基准重算，判断是真丢还是随句删除
        base_nums = normalize_numeric_tokens(_remove_hallucination_lines(original))
        base_lost = sum((base_nums - dst_nums).values())
        if base_lost > 0:
            return False, f"清理后丢了 {base_lost} 个数字"
    if len(cleaned) < 20:
        return False, "清理后正文过短"
    return True, ""


def _remove_hallucination_lines(text: str) -> str:
    """只按「删幻觉句」处理（不删重复副本、不压缩重复字），
    用来算出「数字随幻觉句一起被删」这个基准。"""
    kept = []
    for sent in _sentences(text):
        low = sent.lower().strip()
        if any(phrase in low for phrase in KNOWN_PHRASES):
            continue
        kept.append(sent)
    return "".join(kept)


def load_suspects(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        select t.uid, t.native_id, t.text, t.polished, t.halluc_note, t.halluc_status,
               i.title, i.keep_status, i.transcript_status
        from transcripts t join items i on i.uid = t.uid
        where t.halluc_status = 'suspect'
        order by t.uid
        """
    ).fetchall()
    out = []
    for r in rows:
        flags: list[str] = []
        try:
            obj = json.loads(r["halluc_note"] or "{}")
            if isinstance(obj, dict):
                flags = [str(f) for f in (obj.get("flags") or [])]
        except (json.JSONDecodeError, TypeError):
            flags = []
        out.append({
            "uid": r["uid"],
            "native_id": r["native_id"],
            "title": r["title"] or "",
            "keep_status": r["keep_status"] or "",
            "transcript_status": r["transcript_status"] or "",
            "text": r["text"] or "",
            "polished": r["polished"] or "",
            "flags": flags,
            "kind": classify(flags),
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="致幻与漂移分级处置")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
    ap.add_argument("--skip-dry-items", action="store_true",
                    help="跳过已 drop / 无正文的条目（默认也跳过）")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    suspects = load_suspects(conn)
    conn.close()

    # 备份放在任何写操作之前——这是自动改正文，必须有回滚点
    if args.apply:
        backup = DB.with_suffix(f".sqlite3.bak-triage-{datetime.now():%H%M%S}")
        backup_database(DB, backup)
        print(f"已备份数据库 → {backup.name}")

    groups = {"A": [], "B": [], "C": []}
    for s in suspects:
        groups[s["kind"]].append(s)

    rep = Report(
        "致幻与漂移分级处置报告",
        summary=(f"共 {len(suspects)} 条 suspect｜"
                 f"A类结构性噪声 {len(groups['A'])} 条（可自动清理）｜"
                 f"B类数字漂移 {len(groups['B'])} 条（需对照原文）｜"
                 f"C类语义存疑 {len(groups['C'])} 条（必须人工看）"),
    )

    rep.h2("分级说明")
    rep.table(
        ["类别", "判定依据", "处置方式", "数量"],
        [
            ["A 结构性噪声", "命中已知幻觉句 / 同一句连说3次 / 单字连说20+",
             "自动删掉噪声句，保留实质内容", f"{len(groups['A'])} 条"],
            ["B 数字漂移", "纠错改动了数字", "对照原文判断，留在待复核卷",
             f"{len(groups['B'])} 条"],
            ["C 语义存疑", "内容与主题不符 / 跨条目逐字相同",
             "必须人工看，留在待复核卷", f"{len(groups['C'])} 条"],
        ],
    )

    # ---------------- A 类：自动清理
    cleaned = 0
    emptied = 0
    skipped: list[str] = []
    detail_rows = []
    empty_rows = []
    for s in groups["A"]:
        if s["keep_status"] == "drop" or s["transcript_status"] != "ok":
            skipped.append(f"{s['uid']}：drop 或非 ok 状态，不动")
            continue
        new_text, detail = strip_structural_noise(s["text"])
        ok, why = verify_safe(s["text"], new_text)

        # 整条都是幻觉（清理后为空）→ 落 empty 终态，不是 clean。
        # clean 的语义是「内容有效且已核对」，对一条全是幻觉胡话的条目
        # 标 clean 会让下游以为它有可用正文。
        if not ok and why == "清理后正文为空":
            empty_rows.append([s["native_id"], s["title"][:30],
                               f"{len(s['text'])} 字",
                               f"删{detail['黑名单句']}句"])
            if args.apply:
                conn = sqlite3.connect(DB, timeout=30)
                # status 和 chars 必须一起改。2026-12-05 发现：原语句只清 text，
                # 留下 status='ok'、chars=251、text='' 的僵尸行 —— 报告按
                # 「status='ok' and chars>0」统计，把这 40 条算成了「有正文」，
                # 摘要模块也照着它们生成摘要（只能靠标题猜）。
                conn.execute(
                    "update transcripts set text='', polished='', status='empty', "
                    "chars=0, halluc_status='clean', "
                    "halluc_note=? where uid=?",
                    (json.dumps({"flags": ["整条为结构性幻觉，已清空"],
                                 "review": [f"原文仅 {len(s['text'])} 字且全部为幻觉句"]},
                                ensure_ascii=False),
                     s["uid"]),
                )
                conn.execute(
                    "update items set transcript_status='empty', transcript_len=0 where uid=?",
                    (s["uid"],),
                )
                conn.commit()
                conn.close()
            emptied += 1
            continue

        if not ok:
            skipped.append(f"{s['uid']}：安全校验未过（{why}）")
            continue
        # 纠错后正文同步清理（若存在）
        new_polished = s["polished"]
        if s["polished"]:
            p_clean, _ = strip_structural_noise(s["polished"])
            ok2, why2 = verify_safe(s["polished"], p_clean)
            new_polished = p_clean if ok2 else s["polished"]
        if new_text == s["text"] and new_polished == s["polished"]:
            skipped.append(f"{s['uid']}：未发现可清理内容")
            continue
        detail_rows.append([s["native_id"], detail["黑名单句"],
                            detail["重复句副本"], detail["重复字"],
                            f"{len(s['text'])}→{len(new_text)}"])
        if args.apply:
            conn = sqlite3.connect(DB, timeout=30)
            conn.execute(
                "update transcripts set text=?, polished=?, halluc_status='clean', "
                "halluc_note=? where uid=?",
                (new_text, new_polished,
                 json.dumps({"flags": ["已自动清理结构性幻觉噪声"],
                             "review": [f"删除：黑名单句{detail['黑名单句']}、"
                                        f"重复句副本{detail['重复句副本']}、"
                                        f"重复字{detail['重复字']}"]},
                            ensure_ascii=False),
                 s["uid"]),
            )
            conn.commit()
            conn.close()
        cleaned += 1

    rep.h2("A 类自动清理明细" + ("（已执行）" if args.apply else "（dry-run，未写库）"))
    if detail_rows:
        rep.table(["条目", "删黑名单句", "删重复句", "压缩重复字", "字数变化"],
                  detail_rows, max_cell=40)
    else:
        rep.para("没有可自动清理的条目（可能已清理过，或全部被安全校验拦下）。")

    if empty_rows:
        rep.h3("整条幻觉 → 落 empty 终态")
        rep.para("这些条目原文全部是幻觉套话（如「请不吝点赞订阅转发打赏支持明镜与点点栏目」），"
                 "清理后没有实质内容。它们落 empty 终态，不进知识库正文。")
        rep.table(["条目", "标题", "原长度", "删除内容"], empty_rows)

    if skipped:
        rep.h2("跳过明细")
        rep.bullets(skipped[:30])

    rep.h2("B 类：数字漂移（需对照原文）")
    b_rows = [[s["native_id"], s["title"][:30], "；".join(s["flags"])[:60]]
              for s in groups["B"]]
    if b_rows:
        rep.table(["条目", "标题", "疑点"], b_rows)
        rep.para("这类不能自动改——纠错可能改对了（原文本来就是幻觉重复），"
                 "也可能改错了。留在待复核卷对照原文判断。")
    else:
        rep.para("无 ✅")

    rep.h2("C 类：语义存疑（必须人工看）")
    c_rows = [[s["native_id"], s["title"][:30], "；".join(s["flags"])[:60]]
              for s in groups["C"]]
    if c_rows:
        rep.table(["条目", "标题", "疑点"], c_rows)
        rep.para("这类最危险（内容与主题不符、跨条目逐字相同），"
                 "建议在面板上逐条对照视频确认。")
    else:
        rep.para("无 ✅")

    rep.next_steps([
        "在手机面板「待复核」页处理 B / C 类条目",
        "A 类已自动清理（本次 "
        + ("已写库" if args.apply else "dry-run，未写库")
        + "），可跑 selfcheck.py 复查状态机是否仍自洽",
    ])
    rep.write(REPORT)

    print(f"A类 {len(groups['A'])}（清理正文 {cleaned}，整条幻觉落 empty {emptied}，"
          f"跳过 {len(skipped)}）｜B类 {len(groups['B'])}｜C类 {len(groups['C'])}")
    print(f"报告：{REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
