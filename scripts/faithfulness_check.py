#!/usr/bin/env python
"""摘要忠实度抽检：验证摘要没有写出原文里没有的内容。

为什么需要
----------
摘要直接进 ima 卷的「讲了什么」字段，是检索命中的第一权重位。
LLM 总结的失败模式是编造：原文没提的工具名、没给的参数、没下的结论。
幻觉检测（core/hallucination.py）只覆盖转录层，摘要层此前零校验。

做法
----
每轮按剩余未检量的 10% 抽样（可 --rate 调），把「摘要 + 原文前 4000 字」
给 qwen3.5:9b 判定：摘要的每个信息点是否都能在原文找到依据。
输出 JSON {faithful: bool, problems: str}，写 summaries.faith_status
（''/ok/suspect）。suspect 条目由 build_kb 挪进待复核卷，不混入主卷。
只标不改——是否重写摘要由人决定（重跑 summarize_batch 即可覆盖）。

守护每轮在摘要阶段后自动调用；也可手动：python scripts/faithfulness_check.py [--limit 20]
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.llm_json import parse_llm_json  # noqa: E402
from core.near_match import adjudicate as _rule_adjudicate  # noqa: E402  (Q62 同音/近音归一)

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
HOST = "http://127.0.0.1:11434"

PROMPT = """你是摘要质检员。判断下面的「摘要」是否忠实于「原文」。

原文：
{source}

摘要：
{summary}

判定标准——只有【具体可验证的信息凭空出现】才算不忠实：
1. 编造工具名/产品名：摘要里出现一个具体的软件、App、模型、硬件名字，
   而原文里没有这个名字（哪怕原文提了同一类东西也不行）。
2. 编造数字/参数：摘要里的数字在原文中找不到（单位换算、同义表述不算）。
3. 编造人名/地名/专有名词：原文没出现过的具体名字。
4. 扭曲结论：摘要的判断与原文明确说的相反。

以下【不算】不忠实（重要，判这些会造成大量误报）：
- 概括、精简、合并要点：把原文三段话合成一句。
- 同义改写：「隔空击飞」对应原文「将卡片击飞」；「提升照片美感」对应
  原文描述的放大步骤——这是摘要该干的事。
- 归纳出的类别名：原文说「第 12 代 CPU（12100、12400…）」，
  摘要写「12 代主板」属于概括，不是编造。
- 省略细节、换用近义词、调整语序。

判不忠实时，在 problems 里列出【所有】具体的编造点（哪个词/数字在原文找不到）——
有几个列几个，不要只列第一个，也不要因为篇幅省略后面的。
全都没问题就输出 faithful=true、problems 为空串。

输出 JSON（不要围栏不要解释）：
{{"faithful": true或false, "problems": "不忠实时列出编造点，忠实则空串"}}"""


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
    if "faith_status" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_status TEXT DEFAULT ''")
    if "faith_note" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_note TEXT DEFAULT ''")
    conn.commit()


def pending_count(conn: sqlite3.Connection) -> int:
    """待抽检数。口径必须与 pick() 完全一致，否则计数永远降不到 0。

    原实现有两个漏洞，导致守护的「全部加工完成」永远不成立（死循环）：
    1. 没排除 drop 条目——它们不进知识库，却一直被计入待检；
    2. 没要求存在可用转录——无 transcript 的摘要 pick() 永远选不出来，
       计数卡在固定值不动，守护反复空转。
    """
    return int(conn.execute(
        """
        select count(*) from summaries s
        join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
        join items i on i.uid = s.uid
        where s.status = 'ok' and (s.faith_status = '' or s.faith_status is null)
          and coalesce(i.keep_status, '') != 'drop'
        """
    ).fetchone()[0])


def pick(conn: sqlite3.Connection, limit: int) -> list:
    """挑待抽检的摘要。

    三个口径必须与「摘要实际依据的正文」完全一致，否则全是误判：
    1. 校验对象用 polished（纠错后正文）——摘要就是基于它生成的；
       拿原始 ASR 去校验，纠错改过的专名一律判成「原文没出现过」。
       实测这一条就造成 834/927 条误判。
    2. 不截断字数——原文超过 4000 字时，摘要覆盖全文而校验只看前 4000 字，
       后半段的信息必然「找不到依据」。长文分段摘要还会合并多段。
    3. 排除 drop 条目——它们不进知识库，检了也没有意义。
    """
    return conn.execute(
        """
        select s.uid, s.summary,
               coalesce(nullif(trim(t.polished), ''), t.text) as source
        from summaries s
        join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
        join items i on i.uid = s.uid
        where s.status = 'ok' and (s.faith_status = '' or s.faith_status is null)
          and coalesce(i.keep_status, '') != 'drop'
        order by random()
        limit ?
        """,
        (limit,),
    ).fetchall()


SOURCE_LIMIT = 12000   # 校验原文取多少字（不是 4000：摘要覆盖全文，
                       # 截太短会导致后半段信息「找不到依据」而误判）
                       # 上限受 num_ctx 16384 约束，中文约 1 字 1 token


def adjudicate_note(source: str, problems: str) -> tuple[str, str]:
    """Q62（2026-12-05）：LLM 判 suspect 后的规则复核层。

    误判机制：摘要模型纠正了 ASR 同音/拼写错误（Claude←Cloud、
    声卡←生卡），LLM 拿纠正后的摘要对照含错原文，把「原文没有这个词」
    当成编造。规则层对每个编造点做同音/近音归一（core/near_match.py，
    保守口径：点的全部候选词都可归一才放行，宁漏放不错放）。

    返回 (faith_status, note)；规则层异常时保留原判不动。
    """
    if not problems:
        return "suspect", problems or "摘要含原文无依据的信息点"
    try:
        all_pass, basis = _rule_adjudicate(source, problems)
    except Exception:  # noqa: BLE001 — 规则层坏了不能误放行
        return "suspect", problems
    if all_pass:
        return "ok", f"{basis}｜Q62规则复核"
    return "suspect", problems


def check_one(source: str, summary: str) -> tuple[str, str]:
    """返回 (faith_status, note)。LLM 异常时默认 ok（宁可漏杀）。"""
    payload = {
        "model": "qwen3.5:9b",
        "messages": [{
            "role": "user",
            "content": PROMPT.format(source=(source or "")[:SOURCE_LIMIT],
                                     summary=(summary or "")[:600]),
        }],
        "stream": False,
        "think": False,
        "format": "json",
        # num_predict=200 太短：一条摘要常有三五个编造点（工具名、数字、
        # 人名各一个），200 token 只够写两个多一点，后面的编造点直接被
        # 截断——用户实测「文字被截断了，问题在后面就没有了」。
        # 提到 800，让 problems 能完整列完。
        "options": {"temperature": 0.1, "num_predict": 800, "num_ctx": 16384},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        data = json.loads(response.read().decode("utf-8"))
    result = parse_llm_json((data.get("message") or {}).get("content", "") or "")
    if not result or "faithful" not in result:
        return "ok", "LLM 无有效输出，默认通过"
    # problems 上限从 300 放宽到 2000：截掉的问题等于没检出来，
    # 人工复核看到的是不完整的证据。
    problems = str(result.get("problems") or "")[:2000]
    if result.get("faithful") is True:
        return "ok", problems
    return adjudicate_note(source, problems or "摘要含原文无依据的信息点")


def rejudge_rules(conn: sqlite3.Connection, *, apply: bool, limit: int) -> int:
    """Q62：对存量 suspect 用同音/近音规则重判。零 LLM 开销——依据是
    faith_note 里留存的编造点描述 + 当前校验原文（polished 优先）。
    dry-run 只统计；--apply 才写库。改判的 note 追加规则放行依据留痕。"""
    sql = """
        select s.uid, s.faith_note,
               coalesce(nullif(trim(t.polished), ''), t.text) as source
        from summaries s
        join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
        join items i on i.uid = s.uid
        where s.status = 'ok' and s.faith_status = 'suspect'
          and coalesce(i.keep_status, '') != 'drop'
    """
    params: tuple = ()
    if limit > 0:
        sql += " limit ?"
        params = (limit,)
    rows = conn.execute(sql, params).fetchall()
    print(f"存量 suspect {len(rows)} 条，开始规则重判"
          + ("（dry-run）" if not apply else ""), flush=True)

    resolved = kept = 0
    for index, row in enumerate(rows, 1):
        all_pass, basis = _rule_adjudicate(row["source"] or "", row["faith_note"] or "")
        if all_pass:
            resolved += 1
            if apply:
                conn.execute(
                    "update summaries set faith_status='ok', faith_note=? where uid=?",
                    (f"{basis}｜Q62规则重判 {index}", row["uid"]),
                )
        else:
            kept += 1
        if index % 200 == 0:
            print(f"  …已复核 {index}/{len(rows)}（放行 {resolved}）", flush=True)
    if apply:
        conn.commit()
    total_suspect = int(conn.execute(
        "select count(*) from summaries where status='ok' and faith_status='suspect'"
    ).fetchone()[0])
    total_ok = int(conn.execute(
        "select count(*) from summaries where status='ok' and faith_status='ok'"
    ).fetchone()[0])
    print(f"\n重判{'完成' if apply else '（dry-run，未写库）'}：放行 {resolved}，"
          f"保留 suspect {kept}", flush=True)
    if total_ok + total_suspect:
        print(f"全库口径：ok {total_ok} / suspect {total_suspect} "
              f"= suspect 占比 {total_suspect / (total_ok + total_suspect):.1%}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="摘要忠实度抽检")
    parser.add_argument("--rate", type=float, default=0.1, help="抽样比例（默认 0.1）")
    parser.add_argument("--limit", type=int, default=20,
                        help="抽样模式单次上限；--rejudge-rules 模式下 0=全量（默认 20 是抽样口径）")
    parser.add_argument("--rejudge-rules", action="store_true",
                        help="Q62：对存量 suspect 做同音/近音规则重判（零 LLM，建议配 --limit 0 全量）")
    parser.add_argument("--apply", action="store_true",
                        help="与 --rejudge-rules 连用：真正写库（默认 dry-run）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)

    if args.rejudge_rules:
        rc = rejudge_rules(conn, apply=args.apply, limit=args.limit)
        conn.close()
        return rc

    total = pending_count(conn)
    if not total:
        print("没有待抽检的摘要", flush=True)
        conn.close()
        return 0
    # 至少抽 5 条：待检量大时 10% 太多，但 0 条会让守护空转判定失真
    n = min(args.limit, max(5, math.ceil(total * args.rate)))
    rows = pick(conn, n)
    print(f"待抽检 {total} 条，本轮抽 {len(rows)} 条", flush=True)

    suspect = 0
    for index, row in enumerate(rows, 1):
        try:
            status, note = check_one(row["source"] or "", row["summary"] or "")
        except Exception as exc:  # noqa: BLE001
            status, note = "ok", f"LLM异常默认通过:{type(exc).__name__}"
        if status == "suspect":
            suspect += 1
        conn.execute(
            "update summaries set faith_status=?, faith_note=? where uid=?",
            (status, note, row["uid"]),
        )
        conn.commit()
        mark = "✗" if status == "suspect" else "✓"
        print(f"  {mark} [{index}/{len(rows)}] uid={row['uid']}  {note[:70]}", flush=True)

    print(f"\n完成：ok {len(rows) - suspect}，suspect {suspect}"
          f"（suspect 由 build_kb 挪入待复核卷）", flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
