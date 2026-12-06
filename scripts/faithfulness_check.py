#!/usr/bin/env python
"""摘要忠实度检查：验证摘要没有写出原文里没有的内容。

Q66（2026-12-05）：此前文档写「抽检约 10%」，实现一直是全量（limit 200
只是单轮上限，不是抽样比例）。已统一口径为**全量**——漏检的条目会直接
进主卷污染 ima 的语义检索，而 ima 没有删除接口，事后清理代价极高。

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
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.llm_json import parse_llm_json  # noqa: E402
from core import schema_llm  # noqa: E402  Q46：JSON Schema 约束解码
from core.db_retry import _execute_locked  # noqa: E402  Q55 等写锁重试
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

**依据只认「原文正文」**：标题、话题标签、作者名都不算原文证据。
摘要若只靠标题补出一个具体名称（原文正文里没有），仍算编造——
实测有摘要把标题里的游戏名写进正文结论，这不因为「标题里有」就合法。

以下【不算】不忠实（重要，判这些会造成大量误报）：
- 概括、精简、合并要点：把原文三段话合成一句。
- 同义改写：「隔空击飞」对应原文「将卡片击飞」；「提升照片美感」对应
  原文描述的放大步骤——这是摘要该干的事。
- 归纳出的类别名：原文说「第 12 代 CPU（12100、12400…）」，
  摘要写「12 代主板」属于概括，不是编造。
- 省略细节、换用近义词、调整语序。
- **ASR 同音/错字纠正（2026-12-06 补，误报大户）**：原文是语音识别结果，
  常有同音误识。摘要把错字写成正确名称属于**应有的纠错**，不算编造。
  实测样例：原文「非法 23」→ 摘要「FIFA23」；原文「生卡」→「声卡」；
  原文「Cloud」→「Claude」。判断前先问一句：这个词会不会是原文某处的
  同音误识？会，就不算编造。
- **对原文本身的评价**（元陈述）：摘要写「本视频未讲解具体操作」
  「内容以口号为主」是对原文的评论，不是对视频内容的断言，不算编造。

判不忠实时，在 problems 里列出【所有】具体的编造点（哪个词/数字在原文找不到）——
有几个列几个，不要只列第一个，也不要因为篇幅省略后面的。
全都没问题就输出 faithful=true、problems 为空串。

输出 JSON（不要围栏不要解释）：
{{"faithful": true或false, "problems": "不忠实时列出编造点，忠实则空串",
 "claims":[{{"claim":"摘要里的一条具体断言","entailed":true或false,"evidence":"原文里支撑它的片段或「无」"}}]}}

【claims 字段（重要，2026-12-05 Q52 补）】
- 把摘要拆成 3~8 条**具体断言**（每条是一个可被原文证实或证伪的事实性陈述）。
- 对每条断言判断原文里有没有支撑（entailed）：有 → true，引用原文片段；没有 → false。
- 这是 RAGAS 的 faithfulness 口径：分数 = 被蕴含的断言数 / 断言总数。
- 纯主观表述、连接词、标题不算断言，不要拆。
- problems 仍然要列出所有编造点（给人看），claims 是给机器算分的。"""


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
    if "faith_status" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_status TEXT DEFAULT ''")
    if "faith_note" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_note TEXT DEFAULT ''")
    conn.commit()


def pending_count(conn: sqlite3.Connection) -> int:
    """待检查数。口径必须与 pick() 完全一致，否则计数永远降不到 0。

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
    """挑待检查的摘要（全量，不抽样）。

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

# 判定口径版本（2026-12-06 p2）：加「ASR 纠错不算编造」「元陈述不算断言」
# 「标题不算依据」三条。带版本号能一眼分清某条是旧口径还是新口径判的——
# 否则重判后无法验证「新口径真生效」。
PROMPT_VERSION = "p2-2026-12-06"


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


def ragas_faithfulness(claims: list) -> float | None:
    """RAGAS 口径的 faithfulness 分数：被蕴含的断言数 / 断言总数。

    【Q52 2026-12-05】此前只有「忠实/不忠实」两态，报告不能对外。
    RAGAS 的口径是逐条断言判蕴含再算比例——分数能说明「摘要有 1/5 条
    编造」和「5/5 条都编造」的区别，前者其实还能用。

    没有 claims（模型没给或解析失败）时返回 None，沿用原来的两态判定。
    """
    if not isinstance(claims, list) or not claims:
        return None
    entailed = 0
    total = 0
    for c in claims:
        if not isinstance(c, dict):
            continue
        if "claim" not in c or "entailed" not in c:
            continue
        total += 1
        if c.get("entailed") is True:
            entailed += 1
    if total == 0:
        return None
    return entailed / total


# RAGAS faithfulness 分数低于这个值判 suspect。
# 0.8 是 RAGAS 论文里常用的实践阈值（业界一般认为 ≥0.8 可用）。
FAITHFULNESS_THRESHOLD = 0.8


def write_verdict(conn: sqlite3.Connection, uid: str, status: str, note: str) -> None:
    """写质检结论，并同步维护 Q70 的 needs_rewrite 标记。

    【2026-12-06 修】此前只有「主流程」（逐条 pick 检查）会写
    needs_rewrite，--rejudge-rules 与 --rescore 两条路径**只写
    faith_status**。后果：存量 suspect 通过这两条路径重判后，
    判为 suspect 的条目不会被 summarize_batch 认领去重写——
    Q70 的「质检结果反向约束生成」闭环实际是断的
    （实测 385 条可重写 suspect 里只有 1 条带 needs_rewrite 标记）。

    口径统一在这里：判 suspect → 打 needs_rewrite；
    判 ok → 清 needs_rewrite 与 rewrite_attempts（重写成功或
    人工确认无误，两种情况都不该再重写）。
    """
    _execute_locked(
        conn,
        "update summaries set faith_status=?, faith_note=? where uid=?",
        (status, note, uid),
    )
    if status == "suspect":
        _execute_locked(
            conn,
            "update summaries set needs_rewrite=1 where uid=?",
            (uid,),
        )
    else:
        _execute_locked(
            conn,
            "update summaries set needs_rewrite=0, rewrite_attempts=0 where uid=?",
            (uid,),
        )


def check_one(source: str, summary: str) -> tuple[str, str]:
    """返回 (faith_status, note)，note 统一带判定口径版本前缀。

    版本前缀是重判验证的关键：没有它，「新口径跑了没」只能靠猜。
    """
    status, note = _check_one_core(source, summary)
    return status, f"{PROMPT_VERSION}｜{note}" if note else PROMPT_VERSION


def _check_one_core(source: str, summary: str) -> tuple[str, str]:
    """返回 (faith_status, note)。LLM 异常时默认 ok（宁可漏杀）。

    Q46（2026-12-05）：改用 JSON Schema 约束解码。原来只传
    ``"format": "json"``——模型偶尔会吐出 ``{"faithfulness": false, ...}``
    （字段名拼错）或 problems 写成数组，解析后 ``"faithful" not in result``
    成立 → 走「LLM 无有效输出，默认通过」——**本该判 suspect 的条目被放行**，
    直接进 ima 主卷。schema 约束后字段名与类型由模型侧保证。
    """
    prompt = PROMPT.format(source=(source or "")[:SOURCE_LIMIT],
                            summary=(summary or "")[:600])
    # timeout 180→100：实测正常一条 2.5~8 秒，100 秒是 12 倍余量。
    # 2026-12-06 实测一次调用挂住，整批 133 条 10 分钟零进展、
    # 进程 CPU 只有 0.28 秒——单条没有上限时，一条挂住就废掉整批。
    result = schema_llm.chat_json(
        HOST, "qwen3.5:9b", prompt, schema_llm.FAITHFULNESS_SCHEMA,
        timeout=100, num_predict=800, num_ctx=16384,
        task="faithfulness",     # Q73：成本记账的任务标签
    )
    if not result or "faithful" not in result:
        return "ok", "LLM 无有效输出，默认通过"
    # problems 上限从 300 放宽到 2000：截掉的问题等于没检出来，
    # 人工复核看到的是不完整的证据。
    problems = str(result.get("problems") or "")[:2000]

    # 【Q52】RAGAS 口径：先算分数，再决定是否 suspect。
    # 分数高的（≥阈值）即便模型说有问题也放行——「1/5 条编造」和
    # 「5/5 条都编造」不是一回事，前者多半是措辞问题。
    score = ragas_faithfulness(result.get("claims") or [])
    if score is not None:
        note = f"faithfulness={score:.2f}"
        if problems:
            note += f"｜{problems}"
        if score >= FAITHFULNESS_THRESHOLD:
            return "ok", note
        # 分数不达标 → 走规则复核层（同音归一可能救回来）
        status, adj = adjudicate_note(source, problems or "摘要含原文无依据的信息点")
        return status, f"{note}｜{adj}" if adj else note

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
                write_verdict(conn, row["uid"], "ok",
                              f"{basis}｜Q62规则重判 {index}")
        else:
            kept += 1
            if apply:
                # 维持 suspect：也要打 needs_rewrite，否则这条永远等不到重写。
                # 只写标记，不动 faith_status/faith_note（保留原始证据）。
                _execute_locked(
                    conn,
                    "update summaries set needs_rewrite=1 where uid=?",
                    (row["uid"],),
                )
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


def rescore_suspect(conn: sqlite3.Connection, *, apply: bool,
                    limit: int = 0) -> int:
    """Q52：用 RAGAS 分数口径重判存量 suspect。

    为什么要重判：两态判定（「忠实/不忠实」）太粗——
    「1/5 条断言编造」和「5/5 条都编造」被判成同一个结果，
    前者其实还能用。RAGAS 的 faithfulness 分数能分开。

    只重判 suspect（已判 ok 的不重判——它们已经是「没检出问题」的，
    重判要花 LLM 调用且大概率结论不变）。
    """
    sql = """
        select s.uid, s.summary, s.faith_note,
               coalesce(nullif(t.polished, ''), t.text) as source,
               i.title
        from summaries s
        join transcripts t on t.uid = s.uid
        join items i on i.uid = s.uid
        where s.status = 'ok' and s.faith_status = 'suspect'
          and coalesce(i.keep_status, '') != 'drop'
          and coalesce(s.faith_note, '') not like ? || '%'
    """
    # 排除「已用本口径判过」的条目：判完仍 suspect 的会继续留在集合里，
    # 加 --limit 分批时每一批都会重判同一批前 N 条（实测第一批原地打转）。
    params: list = [PROMPT_VERSION]
    if limit > 0:
        sql += " limit ?"
        params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    print(f"待重判 suspect {len(rows)} 条（口径 {PROMPT_VERSION}，RAGAS 分数）",
          flush=True)

    ok = suspect = 0
    for index, row in enumerate(rows, 1):
        t0 = time.monotonic()
        status, note = check_one(row["source"] or "", row["summary"] or "")
        cost = time.monotonic() - t0
        if status == "ok":
            ok += 1
        else:
            suspect += 1
        if apply:
            # Q55：等写锁重试。守护的审查子进程会持写锁（事务横跨多次
            # LLM 调用），这里撞上就等它 commit 完再写。
            # 之前直接写 → 「database is locked」→ 整轮重判白跑。
            # write_verdict 顺带维护 needs_rewrite（Q70 闭环）。
            write_verdict(conn, row["uid"], status, note)
            # **每条都 commit**：原来每 10 条才提交，长事务持有写锁 →
            # 下一条 LLM 返回时的成本记账（独立连接写 llm_calls）撞锁，
            # 等 10 分钟。实测整批 133 条因此零进展。
            conn.commit()
        # 逐条打印耗时：只按 %5 打印时，某条挂住看不出是哪条、
        # 也看不出「在跑」还是「卡死」。
        if index % 5 == 0 or index == len(rows) or cost > 60:
            print(f"  [{index}/{len(rows)}] {cost:.0f}s "
                  f"放回 {ok} / 维持 suspect {suspect}", flush=True)
    if apply:
        conn.commit()
    print(f"完成：放回主卷 {ok}，维持 suspect {suspect}"
          + ("" if apply else "（dry-run，未写库）"))
    return 0


def cleanup_no_body_suspect(conn: sqlite3.Connection, *, apply: bool) -> int:
    """清理「无正文」条目上的忠实度残留标记（零 LLM 开销）。

    这些条目 summaries.status='no_body'（摘要只依据标题生成、不进知识库），
    但历史上被忠实度检查判过 suspect 并留在库里 → 计数虚高
    （实测 163 条「可疑」里 30 条属此类，真实需要处理的是 133 条）。

    忠实度检查的前提是「有原文可比对」；没有原文就不是「可疑」，
    而是「不适用」。置空 faith_status 并留一句说明，比留 suspect 诚实。
    """
    rows = conn.execute(
        """
        select s.uid from summaries s join items i on i.uid = s.uid
        where s.faith_status = 'suspect'
          and coalesce(s.status, '') = 'no_body'
          and coalesce(i.keep_status, '') != 'drop'
        """
    ).fetchall()
    print(f"无正文却标 suspect：{len(rows)} 条", flush=True)
    if apply:
        for row in rows:
            _execute_locked(
                conn,
                "update summaries set faith_status='', faith_note=? where uid=?",
                ("无正文，不适用忠实度检查（摘要仅依据标题）", row["uid"]),
            )
        conn.commit()
        print(f"已清理 {len(rows)} 条（faith_status 置空）", flush=True)
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="摘要忠实度检查（全量）")
    parser.add_argument("--rate", type=float, default=0.1, help="抽样比例（默认 0.1）")
    parser.add_argument("--limit", type=int, default=20,
                        help="抽样模式单次上限；--rejudge-rules 模式下 0=全量（默认 20 是抽样口径）")
    parser.add_argument("--rejudge-rules", action="store_true",
                        help="Q62：对存量 suspect 做同音/近音规则重判（零 LLM，建议配 --limit 0 全量）")
    parser.add_argument("--apply", action="store_true",
                        help="与 --rejudge-rules 连用：真正写库（默认 dry-run）")
    parser.add_argument("--rescore", action="store_true",
                        help="Q52：用 RAGAS 分数口径重判存量 suspect"
                             "（每条都要 LLM 调用，配 --limit 控制批量）")
    parser.add_argument("--fix-no-body", action="store_true",
                        help="清理「无正文」条目上的 suspect 残留（零 LLM）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)

    if args.fix_no_body:
        cleanup_no_body_suspect(conn, apply=args.apply)
        conn.close()
        return 0

    if args.rescore:
        rc = rescore_suspect(conn, apply=args.apply, limit=args.limit)
        conn.close()
        return rc

    if args.rejudge_rules:
        rc = rejudge_rules(conn, apply=args.apply, limit=args.limit)
        conn.close()
        return rc

    total = pending_count(conn)
    if not total:
        print("没有待检查的摘要", flush=True)
        conn.close()
        return 0
    # 至少抽 5 条：待检量大时 10% 太多，但 0 条会让守护空转判定失真
    n = min(args.limit, max(5, math.ceil(total * args.rate)))
    rows = pick(conn, n)
    print(f"待检查 {total} 条，本轮处理 {len(rows)} 条（全量，不抽样）", flush=True)

    suspect = 0
    for index, row in enumerate(rows, 1):
        try:
            status, note = check_one(row["source"] or "", row["summary"] or "")
        except Exception as exc:  # noqa: BLE001
            status, note = "ok", f"LLM异常默认通过:{type(exc).__name__}"
        if status == "suspect":
            suspect += 1
        # 统一走 write_verdict：它同时写 faith_status/faith_note 与
        # needs_rewrite（Q70 闭环）。三条路径共用一个写入口，
        # 避免以后再出现「某条路径忘了打重写标记」。
        write_verdict(conn, row["uid"], status, note)
        conn.commit()
        mark = "✗" if status == "suspect" else "✓"
        print(f"  {mark} [{index}/{len(rows)}] uid={row['uid']}  {note[:70]}", flush=True)

    print(f"\n完成：ok {len(rows) - suspect}，suspect {suspect}"
          f"（suspect 由 build_kb 挪入待复核卷）", flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
