#!/usr/bin/env python
"""摘要忠实度检查：验证摘要没有写出原文里没有的内容。

R320（2026-12-24 口径核实）：Q66（2026-12-05）文档曾称「已统一为全量」，
但现码 `--rate` 默认 0.1 仍在，实际**不是全量**：
- 手动跑默认 10% 抽样、单次上限 20（`--rate 0.1 --limit 20`）；
- 守护调用 `faithfulness_check.py --limit 200` 不传 `--rate`，即按待检量的
  10% 抽样、单轮上限 200（待检 ≤2000 时就是 10%）；
- `pick()` 自身不按比例筛，只按给定 n 取 pending；要真全量须显式
  `--rate 1 --limit 0`。
把守护改为全量属质检覆盖率口径变更，须用户拍板后才动。

为什么需要
----------
摘要直接进 ima 卷的「讲了什么」字段，是检索命中的第一权重位。
LLM 总结的失败模式是编造：原文没提的工具名、没给的参数、没下的结论。
幻觉检测（core/hallucination.py）只覆盖转录层，摘要层此前零校验。

做法
----
每轮按剩余未检量的 10% 抽样（可 --rate 调），把「摘要 + 多源证据包
（原文上限 SOURCE_LIMIT=12000 字）」给 qwen3.5:9b 判定：摘要的每个信息点
是否都能在原文找到依据。输出结构化违规列表，写 summaries.faith_status
（''/ok/suspect）。suspect 条目由 build_kb 挪进待复核卷，不混入主卷。
只标不改——是否重写摘要由人决定（重跑 summarize_batch 即可覆盖）。

守护每轮在摘要阶段后自动调用；也可手动：python scripts/faithfulness_check.py [--limit 20]
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.llm_json import parse_llm_json  # noqa: E402
from core import schema_llm  # noqa: E402  Q46：JSON Schema 约束解码
from core import store  # noqa: E402  R266：needs_rewrite 打标记走单一真相源
from core.db_retry import _execute_locked  # noqa: E402  Q55 等写锁重试
from core.near_match import (  # noqa: E402  (Q62 同音/近音归一)
    adjudicate as _rule_adjudicate, extract_terms, resolve_term,
)
from core.grounding import check_grounding  # noqa: E402  R26：确定性校验作线索
from core.title_anchor import title_conflicts  # noqa: E402  p4：标题数字冲突
from core.performance_demo import (  # noqa: E402  弹奏词面单源（12-11 form-7）
    is_performance_demo, performance_demo_reason,
)
from core.evidence import (  # noqa: E402  p4：证据包（同源、含 OCR、带指纹）
    MIN_OCR_EVIDENCE, MIN_LABEL_ITEMS, EvidencePack, build_pack,
    full_source, has_verifiable_body, ocr_label_items,
    ocr_evidence_chars, render_for_judge,
)

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
HOST = "http://127.0.0.1:11434"

PROMPT = """你是摘要质检员。判断下面的「摘要」是否忠实于这条视频的内容。

{evidence}

【摘要】
{summary}

【判定口径 · 只判忠实度】
忠实度只回答一个问题：摘要里的具体断言，能不能由上面的证据支撑。
不判内容好不好、全不全、有没有价值。

一、以下必须放行（判这些会造成大量误报）
1. 概括、合并要点、同义改写、调整语序、省略细节。
2. 摘要照抄了原文里的错字/同音字：原文写「释迦个人」，摘要也写
   「释迦个人」→ 忠实。原文本身听错是语音识别的问题，不是摘要编造。
3. 摘要里的名字来自标题或话题标签（证据 1）。
4. ASR 同音/错字被摘要纠正：原文「非法 23」→ 摘要「FIFA23」；
   「生卡」→「声卡」；「Cloud」→「Claude」。判断前先自问：
   这个词会不会是原文某处的同音误识？会，就不算编造。
5. 术语换写法：原文「推拉变焦」→ 摘要「Dolly Zoom」；
   「时间拉伸」→「Timestretch」。同义，不算编造。
6. 归纳出的类别名：原文列举「12100、12400」，摘要写「12 代」。
7. 元陈述：对转录质量或内容本身的评价，如「本视频未讲解具体操作」
   「转录内容是一段无逻辑独白，未提及标题所述内容」。这类**一律不算**
   不忠实——哪怕你认为这个评价不准确（比如画面上其实有讲解），
   那也是转录跑偏的问题，不是摘要编造。

二、以下算不忠实，写进 violations（每条一个）
- fabricated_entity：具体名字（软件/产品/公司/人名/歌名）在所有证据里
  都找不到，也不是同音误识、也不在标题里。
- fabricated_number：数字、参数、价格、比例在所有证据里都找不到。
  中文数字与阿拉伯数字算同一事实（七十五家 = 75 家）。
- distortion：摘要的判断与证据明确说的相反（证据说「不建议」，摘要写「推荐」）。
- unsupported_detail：给出了证据里没有的具体步骤、参数或结论。

三、遗漏写进 omissions，**不算不忠实**
摘要没写到证据里的某段内容 → 放进 omissions。摘要本来就该省略，
省略多少不影响忠实度，不要因此判 suspect。

【证据之间互相矛盾时怎么判】
不同证据本来就可能对不上：口播可能跑偏（背景音乐被当成说话、ASR 崩溃），
画面文字可能来自另一条内容或广告页。按摘要**说的是哪一路**判：
- 摘要说「转录/口播里讲了 X」→ 只要证据 2 或 3 里有 X 就算忠实，
  证据 4 相反也不影响。
- 摘要说「画面/视频展示了 X」→ 看证据 4。
- 只有摘要给出**任何一路证据都没有**的具体事实，才算编造。
不要因为「画面上是另一个主题」就判摘要扭曲——先看摘要在描述哪一路。

【特别注意证据 4（画面文字）】
它生成摘要时没有提供给模型。若某个断言只有画面文字能支撑，
仍写进 violations（type=unsupported_detail）——它说明摘要来源由模型
自行推出、不是照着给的原文写的，属于来源可疑；但只有画面文字有、
而摘要又写得具体，才列，泛泛而谈的不列。

【确定性校验（代码已机械比对，只作参考线索，不是判决）】
{grounding}
上面是代码查出的「摘要里有、证据里没有」的数字/引文/英文词。
按上述口径复核：若它在标题里、是同音误识、或只是术语换写法，就不算
编造；确实所有证据都没有，才算。

把 violations 列全，有几个列几个；没有就给空数组。

【输出】
只输出一个 JSON 对象，不要解释、不要代码围栏：
{{"violations": [{{"claim": "摘要里那条没有依据的断言",
   "type": "fabricated_entity或fabricated_number或distortion或unsupported_detail"}}],
  "omissions": ["摘要省略掉的内容"]}}

- violations 只放**确实不忠实**的断言；没有就给 []。每条 claim 一句话，
  不超过 60 字，不要把整段摘要抄进来。
- omissions 只记录摘要省略了什么，不影响结论；拿不准就留空数组。
"""


def _grounding_hint(pack: EvidencePack, summary: str) -> str:
    """确定性校验结果，作为**线索**塞进 prompt（不是判决）。

    R26：core/grounding 早就有（数字/年份/引文/英文专名机械比对），
    但一直只是离线报告脚本，没进判定链路。这里接上，让 LLM 带着
    「哪些词代码查不到」去看，比让它自己回忆更省上下文。

    p4：比对源从「标题 + 口播」扩到**全部证据**（含画面文字）。
    此前只喂标题+正文，OCR 里明明有的专名会被列为缺口，等于用错原文
    给模型递了假线索。

    为什么不当硬闸门：实测 82 条 suspect 加上标题后仍有 3 条硬缺口，
    全部是术语换写法（正文「推拉变焦」→ 摘要「Dolly Zoom」、
    「时间拉伸」→「Timestretch」）和 ASR 拆分（Shift+Warp），
    机械判 suspect 会误杀。所以只做线索。
    """
    try:
        # 噪音画面文字（拼豆图纸/谱面编号那种，有效汉字 <18%）不进确定性
        # 校验的比对源：它的数字/字母太多，会把真正的缺口掩盖掉。
        # 图片/教程类 OCR 是合法证据，正常参与。
        src = "\n".join(p for p in (pack.title, pack.asr_polished, pack.asr_raw) if p)
        if pack.has_ocr and not pack.ocr_is_noise:
            src += "\n" + pack.ocr_text
        report = check_grounding(summary or "", src)
    except Exception:  # noqa: BLE001 — 校验层坏了不能挡判定
        return "（确定性校验不可用）"
    if report.ok:
        return "未发现机械缺口。"
    return "；".join(report.failures[:12])


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
    if "faith_status" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_status TEXT DEFAULT ''")
    if "faith_note" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_note TEXT DEFAULT ''")
    # v14（2026-12-07）：证据溯源。旧库走 ensure_columns 兜底，
    # 新库由 core.store 的 VERSIONED_MIGRATIONS 建。
    if "faith_evidence" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN faith_evidence TEXT DEFAULT ''")
    if "source_hash" not in cols:
        conn.execute("ALTER TABLE summaries ADD COLUMN source_hash TEXT DEFAULT ''")
    conn.commit()


def pending_count(conn: sqlite3.Connection) -> int:
    """待检查数。与 pick() 共用 core.store 的 FAITH_PENDING_* 常量。

    口径：进卷（core/keep + review/hold）＋有可核验证据（口播 chars>0 **或**
    画面文字 ≥20 字）＋faith 未判。asset/excluded 不进卷，检了没意义；
    纯图文条目没有转录，历史实现 join transcripts 会让它们永远检不到。
    """
    return int(conn.execute(
        f"select count(*) {FAITH_PENDING_FROM} where {FAITH_PENDING_WHERE}"
    ).fetchone()[0])


def pick(conn: sqlite3.Connection, limit: int) -> list:
    """挑待检查的摘要（全量，不抽样）。

    筛选口径必须与 pending_count 一致，否则计数永远降不到 0：
    1. 要求存在可用证据——转录 chars>0 **或** 画面文字 ≥20 字（图文本无口播，
       原来只 join transcripts 会让只有 OCR 的摘要永远检不到，faith 永远为空）；
    2. 排除 drop 条目（不进知识库，检了没意义）。

    p4（2026-12-07）：**只取 uid/summary，证据由 core.evidence 统一组装**。
    此前这里用 `polished or text` 拼一个字符串当原文，判定只看得到口播；
    图文条目真正的原文（画面文字）根本没进判定——这就是「拿错原文」。
    现在证据包把标题/话题/口播纠错稿/原始 ASR/画面 OCR/分段小结
    一次取齐，判定与生成看到同一份证据。
    """
    return conn.execute(
        f"select s.uid, s.summary, i.title {FAITH_PENDING_FROM} "
        f"where {FAITH_PENDING_WHERE} order by random() limit ?",
        (limit,),
    ).fetchall()


SOURCE_LIMIT = 12000   # 校验原文取多少字（不是 4000：摘要覆盖全文，
                       # 截太短会导致后半段信息「找不到依据」而误判）
                       # 上限受 num_ctx 16384 约束，中文约 1 字 1 token

# 判定口径版本（p4 2026-12-07）：证据从「标题+口播」改为**多源证据包**，
# 并把「遗漏」从违规里摘出去（RAGAS 的 faithfulness 不含 coverage）。
# 带版本号能一眼分清某条是旧口径还是新口径判的——
# 否则重判后无法验证「新口径真生效」。
#
# p3（2026-12-06）：证据源从「仅正文」改为「标题 + 正文」。
# p2（2026-12-06）：RAGAS 分数口径。
# p4-2026-12-18（2026-12-18 用户拍板「机制+分级都做」）：
#   ①「口播有效字」口径修正——core.evidence.effective_speech_chars 此前
#      算的是 primary_text()，无口播时会回退到画面文字，于是图文条目的
#      「口播有效字」其实是 OCR 字数，与 core.forms.speech_evidence_chars()
#      （只算口播，被 5 个审计脚本与形态判定共用）口径不一致。现统一为
#      只算口播。实测 57 条 ok 条目是靠旧口径蒙混过关的，需重判。
#   ② 规则分支也写证据指纹（此前只有 LLM 分支带 fp=xxx）。
PROMPT_VERSION = "p4-2026-12-18"

# 【R264 2026-12-19】原文写「已被取代的口径版本。core.faith_freshness 用它识别
# 『结论是旧口径判的』」——**与实现不符**：`core/faith_freshness.py` 实际用的是
# **指纹比对**（读本模块当前的 `PROMPT_VERSION` 作现值，比对条目里存的历史指纹），
# 从不读这个元组。保留它会让人以为「改旧口径版本号就能让一批条目自动重判」，
# 而真实机制是改 `PROMPT_VERSION` → 指纹变了 → faith_freshness 自行识别。
# 故删除这个零引用元组，并把机制说明写准。

# 正文有效口播字数下限：低于此值视为「没有可核验的正文」。
# 依据（2026-12-07 实测 58 条幻觉句命中）：整条只有一句 ASR 幻觉的，
# 剔除后有效字为 0；长文夹一句的，剔除后仍在 49 字以上。
# 40 落在空档里，两侧都没有样本贴边。
NO_SPEECH_MIN_CHARS = 40

# 进卷口径（必须与 scripts/build_kb.load_rows 完全一致）。
# A17 切生产（2026-12-07）后，进卷不再是 keep_status!='drop'：
#   core/keep   → 主卷
#   review/hold → 30 弃权卷（也进 ima，用户自己判断）
#   asset/excluded → 不进卷
# 用旧口径的后果（2026-12-07 实测）：52 条 suspect 摘要跟着进卷，
# 其中 2 条直接进主卷，但重判池按 keep_status 过滤把它们全漏掉，
# 主卷里留着「⚑ 摘要忠实度待核」而永远不会被处理。
# 进卷口径唯一来源在 core.store —— 本文件不再自己写一份。
# 【2026-12-07】此前这里和 store._REWRITE_WHERE、build_kb.load_rows 各自写了
# 一份等价字符串，出现「重判池 52 条 / 重写池 0 条」这种静默分叉。
from core.store import (  # noqa: E402  A17 进卷口径（唯一来源）
    FAITH_PENDING_FROM, FAITH_PENDING_WHERE, IN_VOLUME_WHERE,
)

# 硬违规（隔离）：名字编造会直接误导读者；结论扭曲会让知识库答反；
# 标题数字冲突是错误扩散的确证。其余（数字无依据、细节无依据）只提示。
HARD_VIOLATION_TYPES = {"fabricated_entity", "distortion", "title_conflict"}


def _squash(text: str) -> str:
    """去掉空白与标点后的小写串，用于「这个词是否出现在摘要里」。"""
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


# 模型自报的违规类型白名单。schema 里没有用 enum（ollama 对嵌套 enum
# 的支持在不同版本上不一致，返回 None 会让整批变 unknown），
# 改为代码侧归一：不认识的类型一律当 unsupported_detail。
VIOLATION_TYPES = (
    "fabricated_entity", "fabricated_number", "distortion", "unsupported_detail",
    # 标题数字与摘要数字冲突（代码判定，不来自模型）。见 _title_number_conflicts。
    "title_conflict",
)


def adjudicate_note(source: str, problems: str, *, title: str = "") -> tuple[str, str]:
    """Q62（2026-12-05）：LLM 判 suspect 后的规则复核层。

    误判机制：摘要模型纠正了 ASR 同音/拼写错误（Claude←Cloud、
    声卡←生卡），LLM 拿纠正后的摘要对照含错原文，把「原文没有这个词」
    当成编造。规则层对每个编造点做同音/近音归一（core/near_match.py，
    保守口径：点的全部候选词都可归一才放行，宁漏放不错放）。

    R26：title 一并交给规则层——摘要在生成时就能看到标题，
    标题里的专名不是编造。

    返回 (faith_status, note)；规则层异常时保留原判不动。
    """
    if not problems:
        return "suspect", problems or "摘要含原文无依据的信息点"
    try:
        all_pass, basis = _rule_adjudicate(source, problems, title=title)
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


# RAGAS faithfulness 分数的实践阈值（0.8 是 RAGAS 论文里常用的业界阈值）。
#
# 【R264 2026-12-19】**这个阈值当前未被使用**——`ragas_faithfulness()` 本身
# 也是零调用函数：RAGAS 评分被实现了（Q52，2026-12-05）但**从未接进判定链**，
# 现行判定走 check_pack 的规则层 + LLM 两态裁决。原文注释写着「RAGAS 分数
# 低于这个值判 suspect」，与实现不符——会让人以为分数在参与判定。
# 不擅自接进判定链（那会改变 suspect 的产出口径），只把描述改准。
FAITHFULNESS_THRESHOLD = 0.8


def write_verdict(conn: sqlite3.Connection, uid: str, status: str, note: str,
                  evidence: str = "") -> None:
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

    evidence（p4）：判定时看到的证据构成与指纹。不写它的话，
    「这条是按什么原文判的」事后无从复现——同一段 faith_note 可能是
    旧版「仅正文」判的，也可能含画面文字，结论不可比。
    """
    if evidence:
        _execute_locked(
            conn,
            "update summaries set faith_status=?, faith_note=?, faith_evidence=? where uid=?",
            (status, note, evidence, uid),
        )
    else:
        _execute_locked(
            conn,
            "update summaries set faith_status=?, faith_note=? where uid=?",
            (status, note, uid),
        )
    # 【2026-12-08】suspect ⇒ needs_rewrite=1 不能无条件成立。
    # 重写链路（summarize_batch Q70）用的是**纠错后的口播正文**；口播不足
    # `NO_SPEECH_MIN_CHARS(40)` 有效字的条目没有可重写的来源——重写只会
    # 再从标题/画面推测一遍，于是永远失败、永远排队，成为假待办
    # （实测 10 条挂死：rewrite_attempts=0 却 needs_rewrite=1）。
    # 判据统一到「有没有可重写的口播」，与 summarize_batch 的输入同源；
    # 不再用 note 里有没有「正文无可核验内容」这种字面量——那只能覆盖
    # 规则分支，编造类（note 是 violation 文案）照样会排进队。
    rewritable = False
    try:
        from core.forms import speech_evidence_chars as _spc
        _t = conn.execute(
            "select coalesce(t.text,'') tx, coalesce(t.polished,'') po"
            " from summaries s left join transcripts t"
            " on t.uid = s.uid and t.status='ok' where s.uid=?",
            (uid,)).fetchone()
        if _t is not None:
            rewritable = _spc(_t["tx"], _t["po"]) >= NO_SPEECH_MIN_CHARS
    except Exception:                      # 读不到就按「可重写」处理，宁可多排
        rewritable = True
    # 【R262，2026-12-18】'insufficient'（证据不足）与 'suspect' 走**同一分支**。
    # 这不是偷懒，是行为保持：这些条目改口径前就是 'suspect'，needs_rewrite
    # 的取值口径不能因为换个状态词就变（否则「证据不足」会顺手改掉重写队列）。
    # 区别只在**队列归属**：insufficient 不进人工复核队列。
    if status in ("suspect", "insufficient"):
        _execute_locked(
            conn,
            "update summaries set needs_rewrite=? where uid=?",
            (1 if rewritable else 0, uid),
        )
    else:
        _execute_locked(
            conn,
            "update summaries set needs_rewrite=0, rewrite_attempts=0 where uid=?",
            (uid,),
        )


def check_one(source: str, summary: str, title: str = "") -> tuple[str, str]:
    """兼容入口：只有「一段正文 + 标题」时用它。

    主流程请用 check_pack()——它能带上画面文字与分段小结。
    这里构造一个最小证据包，保证两条路径走的是同一套判定逻辑
    （两套逻辑必然漂移，这是历史上所有误判的来源）。
    """
    pack = EvidencePack(uid="", title=title or "", asr_polished=source or "")
    return check_pack(pack, summary)


# 弹奏类证据不足免检的 note 前缀（守卫 / 审计报告认这一个标记）。
PLAY_FAITH_EXEMPT_NOTE = "弹奏类证据不足免检"


def play_exempt(pack: EvidencePack) -> bool:
    """证据不足时是否按弹奏类拍板免核摘要忠实度。纯函数、词面单源。

    与 decision_policy ⓪ 出口共用 core.performance_demo.PLAY_WORDS，但**不复制**
    它的 video / 非游戏 / 非硬推销三道门：那三道门决定的是归卷层级，这里
    只决定「没有原文时还要不要核摘要」，判据是「有没有原文」而非「是不是视频」。
    """
    return is_performance_demo(f"{pack.title or ''} {pack.hashtags or ''}")


def check_pack(pack: EvidencePack, summary: str) -> tuple[str, str]:
    """返回 (faith_status, note)。status 可能是 unknown（模型无有效输出）。

    **fail-closed（R26 改）**：此前 LLM 无输出/字段缺失一律返回 ok
    （「LLM 无有效输出，默认通过」）。对不可逆投递（ima 无删除接口）这是
    最危险的失败模式——模型一挂，整批静默放行进主卷。现在返回 unknown，
    由调用方决定「不写库、下轮重试」，而不是当成通过。

    p4（2026-12-07）：判定从「一段正文 vs 摘要」改为「多源证据 vs 摘要」，
    并且**先规则后 LLM**：模型报的每条违规都要在**全量证据**（不截断，
    含画面文字）里机械回溯一次，命中的降级为「原文其实有」。这一步专治
    两类误判——LLM 漏看长文、以及 ASR 错字被当成摘要编造（实测
    「释迦个人」原文逐字就有，仍被判编造人名）。

    Q46（2026-12-05）：改用 JSON Schema 约束解码。原来只传
    ``"format": "json"``——模型偶尔会吐出 ``{"faithfulness": false, ...}``
    （字段名拼错）或 problems 写成数组，解析后 ``"faithful" not in result``
    成立 → 走「LLM 无有效输出，默认通过」——**本该判 suspect 的条目被放行**，
    直接进 ima 主卷。schema 约束后字段名与类型由模型侧保证。
    """
    # 2026-12-07：正文没有有效口播时，判不出也不能判 ok。
    # 实测 17 条正文只有一句 ASR 幻觉（「请不吝点赞 订阅 转发 打赏支持明镜
    # 与点点栏目」），摘要全靠标题编——「出了山海关就别回头」那条摘要写
    # 「作者为不二 Double D」，正文里根本没有。此前却判 ok，因为证据包
    # 里有标题，摘要里的词都能在标题里找到。这是「拿错原文判对摘要」的
    # 最后一处漏洞：原文为空时，任何基于标题的复述都能自证。
    #
    # 2026-12-08 修正：判据只看口播是错的。图文条目本来就没有口播，原文在
    # `items.ocr_text` 里。实测 13 条纯图文（吉他谱/文玩排名/店铺清单/调色
    # 参数）全部被这条判成「正文无有效口播 26 字」→ suspect，而它们的画面
    # 文字有效字在 40~1526 之间，完全可核验。改用核心单源判据
    # has_verifiable_body：口播有效字 ≥40 **或** 画面文字有效字 ≥20
    # **或** 画面标签清单 ≥3 个（R70 2026-12-11，弹奏演示类的第三类证据源）。
    speech = pack.effective_speech_chars
    ocr_chars = ocr_evidence_chars(pack.ocr_text)
    label_items = ocr_label_items(pack.ocr_text)
    if not has_verifiable_body(speech, pack.ocr_text):
        # 【2026-12-18 用户拍板】把 12-11「弹奏类直接判进主卷，不人工核实」
        # 补到忠实度这一层。乐器弹奏短视频天然没口播、没画面文字，
        # has_verifiable_body 的 40/20/3 阈值对它必然不达标 → 整类被判
        # suspect → 挤进复核队列（实测 103 条「证据不足」里 80 条是这类）。
        # 词面判定复用 core.performance_demo.PLAY_WORDS 单源，不另写词表；
        # 与 decision_policy ⓪ 出口同词面，但忠实度层不需要游戏门/推销门
        # （那两道门决定的是**归卷层级**，这里只决定**要不要核摘要**）。
        # 返回 ok 而非新状态：write_verdict 会顺手清 needs_rewrite，
        # 且 FAITH_PENDING_WHERE 只捡 faith_status 为空的，不会被反复重判。
        if play_exempt(pack):
            return "ok", (
                f"{PLAY_FAITH_EXEMPT_NOTE}（命中 {performance_demo_reason(pack.title)}；"
                f"口播有效字 {speech} < {NO_SPEECH_MIN_CHARS}，"
                f"画面文字有效字 {ocr_chars} < {MIN_OCR_EVIDENCE}，"
                f"画面标签清单 {len(label_items)} < {MIN_LABEL_ITEMS}）"
                "——弹奏类按 12-11/12-18 拍板免核摘要忠实度"
                f"｜证据={pack.basis()}(fp={pack.fingerprint})"
            )
        return "insufficient", (
            f"正文无可核验内容（口播有效字 {speech} < {NO_SPEECH_MIN_CHARS}，"
            f"画面文字有效字 {ocr_chars} < {MIN_OCR_EVIDENCE}，"
            f"画面标签清单 {len(label_items)} < {MIN_LABEL_ITEMS}），"
            "摘要只能由标题推测，不可核验"
            # 【2026-12-18】规则分支也要留证据指纹。此前只有走 LLM 的分支
            # 带 "证据=...(fp=xxx)"，规则分支没带 → faith_evidence 是空的
            # → core.faith_freshness 无法比对，只能按「无从确认判定依据」
            # 处理，白白多跑一轮重判。补上后指纹机制对全部条目生效。
            #
            # 【R262，2026-12-18 用户拍板】返回 'insufficient'（证据不足）
            # 而非 'suspect'：这两者是性质不同的事——suspect 是「摘要写了
            # 原文没有的话」（内容层出错，值得人判），本分支是「根本没有
            # 可核验的正文」（证据层缺失，人看了也判不了）。实测全库
            # suspect 205 条里 203 条属本类，混在一个状态里就是纯假待办。
            # 不进人工复核队列（REVIEW_PENDING 只认 'suspect'），
            # 但保留完整判定文字与指纹——证据后来到货时由 core.faith_freshness
            # 重新判定（该模块必须覆盖本状态，否则机制失效）。
            f"｜证据={pack.basis()}(fp={pack.fingerprint})"
        )
    evidence = render_for_judge(pack)
    prompt = PROMPT.format(
        evidence=evidence[:SOURCE_LIMIT],
        summary=(summary or "")[:600],
        grounding=_grounding_hint(pack, summary or ""),
    )
    # 上下文按需给：11 条实测，num_ctx 4096 与 16384 的生成速度差 2 倍
    # （76s vs 176s，9B 模型在 12GB 显存上大 ctx 会掉速）。
    # 中文约 1 字 1 token，加 20% 余量；只在长文/长 OCR 时才上 16k。
    need = int(len(prompt) * 1.2) + 800
    num_ctx = 4096 if need <= 3600 else (8192 if need <= 7600 else 16384)
    # timeout 180→100：实测正常一条 2.5~8 秒，100 秒是 12 倍余量。
    # 2026-12-06 实测一次调用挂住，整批 133 条 10 分钟零进展、
    # 进程 CPU 只有 0.28 秒——单条没有上限时，一条挂住就废掉整批。
    # p4：输出只剩两个数组（多数条十几 token 就结束），num_predict 400
    # 足够；此前的 900 会被 problems 长文吃光、JSON 截断成 unknown。
    result = schema_llm.chat_json(
        HOST, "qwen3.5:9b", prompt, schema_llm.FAITHFULNESS_SCHEMA,
        timeout=150, num_predict=400, num_ctx=num_ctx,
        task="faithfulness",     # Q73：成本记账的任务标签
    )
    if not result or "violations" not in result:
        return "unknown", "LLM 无有效输出，未判定（下轮重试）"

    status, note = _merge_verdict(result, pack, summary or "")
    # 证据构成写进 note 末尾：事后能分清这条是「标题+口播」判的，
    # 还是「含画面文字」判的——否则同一个 faith_note 无法复现。
    return status, f"{PROMPT_VERSION}｜{note}｜证据={pack.basis()}(fp={pack.fingerprint})"


def _norm_violations(raw) -> list[dict]:
    """归一模型返回的违规列表：字段名/类型容错，不认识的类型降级。"""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        vtype = str(item.get("type") or "").strip()
        if vtype not in VIOLATION_TYPES:
            vtype = "unsupported_detail"
        out.append({
            "claim": claim[:400],
            "type": vtype,
            "evidence": str(item.get("evidence") or "")[:300],
        })
    return out


def _rule_clear(violations: list[dict], pack: EvidencePack,
                summary: str = "") -> tuple[list[dict], list[str]]:
    """规则层：违规的每条断言先在**全量证据**里机械回溯，命中即放行。

    口径（宁漏放不错放）：一条违规里提取出的候选词**全部**能在证据里
    找到（逐字 / 中文同音 / 拉丁近似）才算放行；有一个找不到就保留。
    数字只做归一化精确匹配（core.near_match 的既有约束）。

    全量证据 = 标题 + 口播纠错稿 + 原始 ASR + 画面文字，不截断——
    模型只看到前 N 字，它说的「原文没有」经常只是「我没看到」。
    """
    if not violations:
        return [], []
    source = full_source(pack)
    summary_norm = _squash(summary)
    survived: list[dict] = []
    cleared: list[str] = []
    for v in violations:
        # distortion / title_conflict 是**语义/确定性**结论，词面命中不能否定它：
        # 「原文提过《香水》」不代表「原文推荐了《香水》」。这两类不参与
        # 词面回溯，直接留人工。实测反例：摘要说「推荐《香水》」、原文说
        # 「不推荐」，规则会因「香水在原文」把「说反了」放行。
        if v["type"] in ("distortion", "title_conflict"):
            survived.append(v)
            continue
        terms = extract_terms(v["claim"])
        # 只核验**摘要里确实写了**的词。模型常在 claim 里夹带自己的猜测：
        # 「《多灵之马》为 ASR 误识，应为《心灵奇旅》」——「心灵奇旅」不在
        # 摘要里，拿它去证据里找当然找不到，于是整条永远放不过。
        # 实测这是「原文有却判编造」的主要残留形态。
        in_summary = [t for t in terms if _squash(t) and _squash(t) in summary_norm]
        if in_summary:
            terms = in_summary
        if not terms:
            survived.append(v)
            continue
        hits = []
        ok = True
        for term in terms:
            hit = resolve_term(source, term, title=pack.title)
            if not hit:
                ok = False
                break
            hits.append(f"{term}：{hit}")
        if ok:
            cleared.append(f"[{v['type']}] {v['claim'][:40]} → " + "；".join(hits[:3]))
        else:
            survived.append(v)
    return survived, cleared


def _title_number_conflicts(pack: EvidencePack, summary: str) -> list[dict]:
    """标题数字 vs 摘要数字的确定性冲突（零 LLM）。

    为什么需要：标题是用户自己写的、比 ASR 可靠。实测一条标题写
    「GitHub 上这 20 个累计 50 万 Star 开源工具」，纠错环节把口播里的
    「二四」改成「2」，摘要照抄成「2 个回应工具」，忠实度判定拿这份
    **已经被污染的正文**去比对，自然判「原文有 2 个」→ 放行。
    唯一的独立证据就是标题。core.title_anchor 已有这个检测（Q31/Q32
    守过：20→2 命中，集数/型号/「75 家厂商」不误报）。

    只取「数字被改写」的冲突（hits 里带箭头的），不用「数量词缺失」：
    标题「十佳」、摘要写「十部推荐作品」是等价表达，按缺失报会误伤。
    """
    try:
        hits = [h for h in title_conflicts(pack.title or "", summary or "") if "→" in h]
    except Exception:  # noqa: BLE001 — 检测层坏了不能挡判定
        return []
    out = []
    for h in hits:
        left, _, right = h.partition("→")
        out.append({
            "claim": f"标题写 {left}，摘要写成 {right}（疑纠错环节把数字改错后扩散进摘要）",
            "type": "title_conflict",
        })
    return out


# ── Q74：版本号/产品名「精确化编造」机械回溯（2026-12-11）────────────────
# 三次实测教训，LLM 质检全部漏报，全靠人工抽查才发现：
#   ① WorkBuddy 8.0：口播只说「WorkBuddy」，摘要精确化出「8.0」
#   ② GLM5 → GLM-4.5：粗略说法被写成证据里不存在的小版本号
#   ③ 达芬奇 FILMSTUDIO / remove.bg：合并两词或造出证据里没有的产品名
# 共同形态：摘要把**模糊说法精确化**成具体版本号或产品名。LLM 对这类
# 「看起来很自然」的细节不敏感；且 _rule_clear 的空格合并包含恰好会把
# 「FILM STUDIO→FILMSTUDIO」这类合并放行。这里用零 LLM 的确定性规则从
# 摘要侧主动抽 token 回查全量证据，查不到才立 fabricated_entity。
# 匹配是**严格归一**（大小写/连字符/下划线/点/千分位逗号/全角数字），
# 不做模糊近似、不删空格：
#   - 近似匹配（near_match 的 ED≤1）会把 GLM5≈GLM-4.5 放行，恰是要抓的
#   - 删空格包含会把 FILM STUDIO≈FILMSTUDIO 放行，同理
# 已知代价（有意接受）：ASR 写「13块5」、摘要写「13.5」这类合法换算会被
# 误标——靠人工复核兜底，2026-12-10 全库实测同类误报 ≤2 条。
_VER_TOKEN = re.compile(r"(?<![\d.])\d+(?:\.\d+)+(?![\d.])")
# 2026-12-18 修：host 原来允许吃数字 → 「PS beta25.0」被切成
# host="beta2" / ver="5.0"，判定于是去查一个证据里根本不存在的「5.0」。
# host 只吃字母，数字全部归版本号。
_HOSTED_VER = re.compile(
    r"(?<![A-Za-z0-9.])([A-Za-z][A-Za-z]{2,19})[ \-]?v?(\d+(?:\.\d+)+)")
_DOTNAME = re.compile(
    r"(?<![A-Za-z0-9.])[A-Za-z][A-Za-z0-9-]{1,20}\.[A-Za-z]{2,8}(?![A-Za-z0-9])")
_CAPSMERGE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{4,}(?![A-Za-z0-9])")
_FW_DIGITS = str.maketrans("０１２３４５６７８９．，", "0123456789.,")


def _norm_evidence(text: str, *, keep_dots: bool) -> str:
    """证据侧归一。keep_dots=True 供版本号边界匹配；False 供产品名包含。

    去的是 -_. 连接符（GLM-4.5≈GLM4.5 这种书写差异），**保留空格**——
    删空格会把「FILM STUDIO」合并成「FILMSTUDIO」，恰好放过编造合并名。"""
    s = text.translate(_FW_DIGITS).casefold()
    s = re.sub(r"(?<=\d),(?=\d{3})", "", s)  # 千分位
    s = s.replace("-", "").replace("_", "")
    if not keep_dots:
        s = s.replace(".", "")
    return s


def _norm_evidence_loose(text: str) -> str:
    """版本号专用的**宽松**归一：保留 - _ . 与空格。

    连字符在版本号里是**分隔符**——「iOS14.4-14.5」是**两个**版本号。
    删掉连字符会粘成「14.414.5」，两个版本号一起毁掉（实测导致 iOS14.4
    与 14.5 各被误判一次「无依据」）。所以版本号匹配要同时看两种归一。
    """
    s = text.translate(_FW_DIGITS).casefold()
    return re.sub(r"(?<=\d),(?=\d{3})", "", s)  # 千分位


# ── R259：ASR 换行切词 → 跨行精确拼接匹配（2026-12-18）────────────────
# 实测（`bilibili:BV1yU4y157zN`）：口播原文是
#     「…控制前面的WS
#       2812的这个灯板显示声音的频谱…」
# 摘要写「控制 WS2812 灯板显示频谱」——**完全有据**，但 ASR 的换行把词
# 切成两行，严格归一（只去 -_. 、保留空格与换行）查不到 → 被立
# fabricated_entity「摘要写名称 WS2812，标题/口播/画面文字中均无依据」。
#
# 为什么不用「删掉所有空白再比对」：那会把「FILM\nStudio」拼成
# 「FILMSTUDIO」→ 恰好放过**真正的编造合并名**（Q74 这条规则当初就是为了
# 抓它，见 _norm_evidence 的 docstring）。所以这里只认**精确拼接**：
# 相邻两行的「行尾 + 行首」拼起来**恰好等于**该 token，且**保留大小写**
# （FILMStudio ≠ FILMSTUDIO，仍会被抓）。
def _tok_norm(text: str) -> str:
    """跨行拼接比对用的归一：去 -_. 连接符、全角数字转半角、**不 casefold**。

    不 casefold 是刻意的：跨行切开时大小写通常原样保留，而真编造合并名
    恰恰靠大小写不同（如 FILM\nStudio → FILMSTUDIO）被区分出来。
    """
    s = text.translate(_FW_DIGITS)
    s = s.replace("\r", "").replace("\n", "")
    s = s.replace("-", "").replace("_", "").replace(".", "")
    return s


def _cross_line_hit(evi: str, token: str) -> bool:
    """证据里 token 被换行切成相邻两段时，算「有据」。

    只认：相邻两行的行尾 k 字符 + 行首 (len-k) 字符，拼接后归一**恰好等于**
    token。方向性偏置与 _ver_in_evidence 一致——宁可漏抓也不误伤。
    """
    if len(token) < 2:
        return False
    tgt = _tok_norm(token)
    # 先按 CRLF/CR/LF 三种切法统一成 \n，再切行——否则 \r\n 切出来的行
    # 末尾会留一个 \r，行尾那半段就拼不上。
    lines = evi.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for a, b in zip(lines, lines[1:]):
        la, lb = len(a), len(b)
        for k in range(1, len(token)):
            m = len(token) - k
            if k > la or m > lb:
                continue
            if _tok_norm(a[-k:] + b[:m]) == tgt:
                return True
    return False


_NUM_SEG = re.compile(r"\d+(?:\.\d+)+")


def _ver_in_evidence(evi_vers: str, ver: str) -> bool:
    """摘要版本号是否被证据覆盖。

    2026-12-18 修：原来用「严格数字边界」匹配，把三类合法写法判成编造——
      ① 连字符被归一化删掉：标题「iOS14.4-14.5」→「ios14.414.5」，
         14.4 / 14.5 前面紧邻数字 → 边界匹配失败；
      ② 版本号前缀省略：证据「v26100.1742」，摘要写「0.1742」；
      ③ 前导数字省略：证据「beta25.0」，摘要写「5.0」。
    改成「尾段对齐」：摘要版本号的**末段**必须与证据某个版本号的末段相同；
    段数相同时允许首段是证据对应段的**尾串**（省前缀 / 省前导位）。

    方向性偏置（有意接受）：这条规则的性质是「缺失即违规」，所以宁可
    漏抓也不能误伤——「摘要写 9.0 / 证据写 19.0」会被放过（实测无此类
    真违规，代价远小于误伤进人工队列）。
    """
    v = ver.split(".")
    for m in _NUM_SEG.finditer(evi_vers):
        seq = m.group(0).split(".")
        if len(seq) < len(v):
            if seq == v:
                return True
            continue
        tail = seq[-len(v):]
        if tail == v:
            return True
        # 首段是证据对应段的尾串：证据 "26100" 覆盖摘要 "0"；
        # 证据 "25" 覆盖摘要 "5"（前导位省略）。
        if tail[1:] == v[1:] and len(tail[0]) >= len(v[0]) and tail[0].endswith(v[0]):
            return True
    return False


def fabricated_tokens(pack: EvidencePack, summary: str) -> list[dict]:
    """从摘要抽版本号/产品名 token，在全量证据里查无依据即立违规。

    只在证据非空时工作；没有证据就无从谈起（那种情况交给
    has_verifiable_body 的 suspect 判据）。每条摘要最多报 6 条，防止
    病态摘要淹没 note。"""
    s = summary or ""
    if len(s) < 10:
        return []
    evi = full_source(pack)
    if not evi.strip():
        return []
    evi_vers = _norm_evidence(evi, keep_dots=True)
    # 版本号匹配同时看两种归一：删连字符版 + 保留连字符版（见 _norm_evidence_loose）
    evi_vers_all = evi_vers + "\n" + _norm_evidence_loose(evi)
    evi_names = _norm_evidence(evi, keep_dots=False)
    out: list[dict] = []

    def add(claim: str) -> None:
        if len(out) < 6:
            out.append({"claim": claim[:200], "type": "fabricated_entity"})

    hosted_pairs = set(_HOSTED_VER.findall(s))
    hosted_vers = {v for _, v in hosted_pairs}
    # 价格换算守卫：口播「九块九」→ 摘要「9.9 元」是合法换算（实测
    # 7207022392818896128、7223620864003083581 两条误报来源）。紧跟货币
    # 单位的裸版本号跳过；其余位置照查。
    _price_like = {
        m.group(1) for m in re.finditer(
            r"(\d+(?:\.\d+)+)\s*(?=元|块钱|块|美元|毛|角|分|折)", s)}

    # 裸版本号（8.0 / 4.5 / 2.1）
    for v in sorted(set(_VER_TOKEN.findall(s)) - hosted_vers):
        if v in _price_like:
            continue
        if not _ver_in_evidence(evi_vers_all, v):
            add(f"摘要写版本号 {v}，标题/口播/画面文字中均无依据（机械回溯）")

    # 宿主 + 版本（WorkBuddy 8.0 / GLM-4.5 / Seedance2.5）
    for host, ver in sorted(hosted_pairs):
        host_in = host.casefold() in evi_names
        ver_in = _ver_in_evidence(evi_vers_all, ver)
        if not host_in and not ver_in:
            add(f"摘要写 {host}{ver}，标题/口播/画面文字中均无依据（机械回溯）")
        elif host_in and not ver_in:
            add(f"摘要写版本号 {ver}（宿主 {host} 有据），证据中无该版本号（机械回溯）")
        elif not host_in:
            add(f"摘要写产品名 {host}，标题/口播/画面文字中均无依据（机械回溯）")

    # 点分产品名（remove.bg）
    for name in sorted(set(_DOTNAME.findall(s))):
        if name.replace("-", "").replace(".", "").casefold() not in evi_names:
            add(f"摘要写产品名 {name}，标题/口播/画面文字中均无依据（机械回溯）")

    # 全大写合并名（FILMSTUDIO 型：证据里只有分开的 FILM / Studio）
    for name in sorted(set(_CAPSMERGE.findall(s))):
        if name.casefold() not in evi_names and len(name) >= 5:
            # R259：ASR 把词切断到两行时（「WS\n2812」），严格匹配查不到 →
            # 再做一次**跨行精确拼接**匹配（保留大小写，FILMStudio ≠
            # FILMSTUDIO，真编造仍被抓）。见 _cross_line_hit 的说明。
            if not _cross_line_hit(evi, name):
                add(f"摘要写名称 {name}，标题/口播/画面文字中均无依据（机械回溯）")

    return out


def _merge_verdict(result: dict, pack: EvidencePack, summary: str = "") -> tuple[str, str]:
    """把模型输出合成 (status, note)。p4 的判定表：

    | 有硬违规（规则回溯救不回） | 结论 |
    | 有                         | suspect |
    | 无                         | ok（遗漏只记录，不判） |

    【2026-12-07 为什么去掉分数】p3 用「分数 ≥0.8 就放行」，实测把一条
    明确的问题摘要放行了：它把「豆包图像创作模型 CGM 4.0」和
    「Seedream 4.0」合成同一实体，模型自己在 problems 里写清了，
    但 5 条断言 4 条有支撑 → 0.80 → 通过。分数是模型的主观汇总，
    与具体违规冲突时必须以具体的为准。现在只要 violations 非空且
    规则回溯救不回，就 suspect。

    【为什么略过 problems 字段】p4 的 schema 不再要它——实测它会
    膨胀到 1300 字、吃光输出预算、JSON 截断成 unknown。结论只由
    violations/omissions 两个结构化字段决定。
    """
    violations = _norm_violations(result.get("violations"))
    omissions = result.get("omissions")
    omissions = ([str(x).strip() for x in omissions if str(x).strip()]
                 if isinstance(omissions, list) else [])

    survived, cleared = _rule_clear(violations, pack, summary)
    # 标题冲突是代码判的，不需要也无法被「原文里有」消解——直接并进违规。
    survived.extend(_title_number_conflicts(pack, summary))
    # Q74 版本号/产品名精确化编造：同为代码判，直接并进违规。
    survived.extend(fabricated_tokens(pack, summary))

    parts: list[str] = []
    if cleared:
        parts.append(f"规则回溯放行 {len(cleared)} 项：" + "；".join(cleared[:3]))
    if omissions:
        # 只记录，不判：摘要本来就该省略（RAGAS 的 faithfulness 不含 coverage）。
        parts.append(f"遗漏 {len(omissions)} 项（不计入忠实度）")
    if survived:
        # p4 按类型分级（2026-12-07 实测定档）：
        #   硬（隔离）  fabricated_entity / distortion / title_conflict
        #   软（提示）  fabricated_number / unsupported_detail
        # 理由：实测「把摘要照抄的错字判成编造」「摘要说七项、原文确实列了
        # 七项但没写数字」这两类全落在软类型上，占误判的多数；而 R23 早已
        # 定「数字漂移不隔离」。名字编造（最容易误导读者）与结论扭曲仍然隔离。
        hard = [v for v in survived if v["type"] in HARD_VIOLATION_TYPES]
        soft = [v for v in survived if v["type"] not in HARD_VIOLATION_TYPES]
        if soft:
            parts.append("⚑ 提示（不隔离）：" + "；".join(
                f"[{v['type']}] {v['claim'][:60]}" for v in soft[:4]))
        if hard:
            parts.append("违规：" + "；".join(
                f"[{v['type']}] {v['claim'][:80]}" for v in hard[:6]))
            return "suspect", "｜".join(parts)
    if not parts:
        parts.append("未发现无依据断言")
    return "ok", "｜".join(parts)


def rejudge_rules(conn: sqlite3.Connection, *, apply: bool, limit: int) -> int:
    """Q62：对存量 suspect 用同音/近音规则重判。零 LLM 开销——依据是
    faith_note 里留存的编造点描述 + 当前校验原文（polished 优先）。
    dry-run 只统计；--apply 才写库。改判的 note 追加规则放行依据留痕。"""
    sql = f"""
        select s.uid, s.faith_note, i.title
        from summaries s
        join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
        join items i on i.uid = s.uid
        where s.status = 'ok' and s.faith_status = 'suspect'
          and {IN_VOLUME_WHERE}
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
        pack = build_pack(conn, row["uid"])
        all_pass, basis = _rule_adjudicate(
            full_source(pack) if pack else "",
            row["faith_note"] or "",
            title=row["title"] or "",
            # p4：遗漏不算不忠实（RAGAS 的 faithfulness 不含 coverage）。
            ignore_omission=True,
        )
        if all_pass:
            resolved += 1
            if apply:
                write_verdict(conn, row["uid"], "ok",
                              f"{basis}｜Q62规则重判 {index}",
                              evidence=f"{PROMPT_VERSION}|{pack.basis() if pack else ''}"
                                       f"(fp={pack.fingerprint if pack else ''})")
        else:
            kept += 1
            if apply:
                # 维持 suspect：也要打 needs_rewrite，否则这条永远等不到重写。
                # 只写标记，不动 faith_status/faith_note（保留原始证据）。
                # R266：SQL 走单一真相源，但保留本脚本的锁重试（_execute_locked）
                # ——faithfulness_check 与守护并发跑，裸 execute 会撞 database locked。
                _execute_locked(
                    conn,
                    store.NEEDS_REWRITE_SQL,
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
                    limit: int = 0, uids: list[str] | None = None) -> int:
    """Q52：用 RAGAS 分数口径重判存量 suspect。

    为什么要重判：两态判定（「忠实/不忠实」）太粗——
    「1/5 条断言编造」和「5/5 条都编造」被判成同一个结果，
    前者其实还能用。RAGAS 的 faithfulness 分数能分开。

    只重判 suspect（已判 ok 的不重判——它们已经是「没检出问题」的，
    重判要花 LLM 调用且大概率结论不变）。

    【uids 2026-12-07】显式指定条目时**不过滤「已按本口径判过」**。
    两个理由：
    ① 判定规则本身改了（title_conflict 从「首位相同」收紧为「前缀截断」），
       旧结论是错规则的产物，必须用新规则重算——「已判过」不能当作免检；
    ② note 前缀过滤是为了防止分批重跑时原地打转，而显式给 uid 不存在
       打转问题。
    """
    # 2026-12-08：原来 `join transcripts` 要求必须有转录，纯图文条目（原文在
    # items.ocr_text）永远选不到——与 pending_count / pick 是同一处口径分叉，
    # 已在两处改过 left join，这里是第三处。改成同样的「转录有效 **或** 画面
    # 文字 ≥20 字」。
    sql = f"""
        select s.uid, s.summary, s.faith_note, i.title
        from summaries s
        join items i on i.uid = s.uid
        left join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
        where s.status = 'ok' and s.faith_status = 'suspect'
          and {IN_VOLUME_WHERE}
          and (coalesce(t.chars, 0) > 0
               or length(coalesce(i.ocr_text, '')) >= 20)
    """
    params: list = []
    if uids:
        marks = ",".join("?" for _ in uids)
        sql += f" and s.uid in ({marks})"
        params.extend(uids)
    else:
        # 排除「已用本口径判过」的条目：判完仍 suspect 的会继续留在集合里，
        # 加 --limit 分批时每一批都会重判同一批前 N 条（实测第一批原地打转）。
        sql += " and coalesce(s.faith_note, '') not like ? || '%'"
        params.append(PROMPT_VERSION)
    if limit > 0:
        sql += " limit ?"
        params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    print(f"待重判 suspect {len(rows)} 条（口径 {PROMPT_VERSION}，RAGAS 分数）",
          flush=True)

    ok = suspect = unknown = 0
    for index, row in enumerate(rows, 1):
        t0 = time.monotonic()
        try:
            pack = build_pack(conn, row["uid"])
            if pack is None:
                status, note = "unknown", "证据包缺失（items 行不存在）"
            else:
                status, note = check_pack(pack, row["summary"] or "")
        except Exception as exc:  # noqa: BLE001
            # R26 fail-closed：异常不再默认通过（那会让模型故障变成静默放行）
            status, note = "unknown", f"判定异常未通过：{type(exc).__name__}"
        cost = time.monotonic() - t0
        if status == "ok":
            ok += 1
        elif status == "suspect":
            suspect += 1
        else:
            unknown += 1
        if apply and status in ("ok", "suspect"):
            # Q55：等写锁重试。守护的审查子进程会持写锁（事务横跨多次
            # LLM 调用），这里撞上就等它 commit 完再写。
            # 之前直接写 → 「database is locked」→ 整轮重判白跑。
            # write_verdict 顺带维护 needs_rewrite（Q70 闭环）。
            write_verdict(conn, row["uid"], status, note,
                          evidence=(f"{PROMPT_VERSION}|{note.split('证据=', 1)[-1]}"
                                    if "证据=" in note else f"{PROMPT_VERSION}|"))
            # **每条都 commit**：原来每 10 条才提交，长事务持有写锁 →
            # 下一条 LLM 返回时的成本记账（独立连接写 llm_calls）撞锁，
            # 等 10 分钟。实测整批 133 条因此零进展。
            conn.commit()
        # 逐条打印耗时：只按 %5 打印时，某条挂住看不出是哪条、
        # 也看不出「在跑」还是「卡死」。
        if index % 5 == 0 or index == len(rows) or cost > 60:
            print(f"  [{index}/{len(rows)}] {cost:.0f}s "
                  f"放回 {ok} / 维持 suspect {suspect} / 未判定 {unknown}", flush=True)
    if apply:
        conn.commit()
    print(f"完成：放回主卷 {ok}，维持 suspect {suspect}，未判定 {unknown}"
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
        f"""
        select s.uid from summaries s join items i on i.uid = s.uid
        where s.faith_status = 'suspect'
          and coalesce(s.status, '') = 'no_body'
          and {IN_VOLUME_WHERE}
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
    parser.add_argument("--rescore", "--rejudge", dest="rescore", action="store_true",
                        help="用当前口径（p4）重判存量 suspect。每条一次 LLM 调用，"
                             "--limit 0 为全量；配合 --apply 才写库。"
                             "（旧名 --rescore 保留兼容）")
    parser.add_argument("--fix-no-body", action="store_true",
                        help="清理「无正文」条目上的 suspect 残留（零 LLM）")
    parser.add_argument("--uids", default="",
                        help="只重判指定条目（逗号分隔 uid）。与 --rescore 连用时"
                             "不过滤「已按本口径判过」——规则改过就必须用新规则重算")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)

    if args.fix_no_body:
        cleanup_no_body_suspect(conn, apply=args.apply)
        conn.close()
        return 0

    if args.rescore:
        only = [x.strip() for x in (args.uids or "").split(",") if x.strip()]
        rc = rescore_suspect(conn, apply=args.apply, limit=args.limit,
                             uids=only or None)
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

    suspect = unknown = 0
    # 连续多少条拿不到有效输出就判定「判定模型不可用」并中止本轮。
    # R26：单条偶发失败只跳过该条（不写库、下轮重试），连续失败说明
    # 模型挂了——继续跑只会把整批逐条静默放行或反复空转。
    MAX_CONSECUTIVE_UNKNOWN = 5
    streak = 0
    for index, row in enumerate(rows, 1):
        try:
            pack = build_pack(conn, row["uid"])
            if pack is None:
                status, note = "unknown", "证据包缺失（items 行不存在）"
            else:
                status, note = check_pack(pack, row["summary"] or "")
        except Exception as exc:  # noqa: BLE001
            # R26 fail-closed：异常不再默认通过（见 check_pack 文档串）
            status, note = "unknown", f"判定异常未通过：{type(exc).__name__}"
        if status == "unknown":
            unknown += 1
            streak += 1
            print(f"  ? [{index}/{len(rows)}] uid={row['uid']} {note[:60]}", flush=True)
            if streak >= MAX_CONSECUTIVE_UNKNOWN:
                conn.commit()
                print(f"\n中止：连续 {streak} 条无有效判定，"
                      f"判定模型疑似不可用（本轮未写入任何结论，下轮重试）", flush=True)
                conn.close()
                return 2
            continue
        streak = 0
        if status == "suspect":
            suspect += 1
        # 统一走 write_verdict：它同时写 faith_status/faith_note 与
        # needs_rewrite（Q70 闭环）。三条路径共用一个写入口，
        # 避免以后再出现「某条路径忘了打重写标记」。
        write_verdict(conn, row["uid"], status, note,
                      evidence=(f"{PROMPT_VERSION}|{note.split('证据=', 1)[-1]}"
                                if "证据=" in note else f"{PROMPT_VERSION}|"))
        conn.commit()
        mark = "✗" if status == "suspect" else "✓"
        print(f"  {mark} [{index}/{len(rows)}] uid={row['uid']}  {note[:70]}", flush=True)

    print(f"\n完成：ok {len(rows) - suspect - unknown}，suspect {suspect}，"
          f"未判定 {unknown}（suspect 由 build_kb 挪入待复核卷）", flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
