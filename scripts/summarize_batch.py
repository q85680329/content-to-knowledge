#!/usr/bin/env python
"""用本地模型给已转录的条目写索引卡片（L0 摘要）。

这是「智能总结」的第一层：把一段无标点、有错字的口播转录，压成
一句话概括 + 要点 + 适读人群 + 主题词。全程本地推理，零成本。

刻意不做的三件事：
- 不碰 douyin-kb/*.md（还是那条哈希纪律）
- 不发明内容（prompt 里明确要求只依据转录）
- 不覆盖已有摘要（除非 --force）

用法
----
  python scripts/summarize_batch.py --stats
  python scripts/summarize_batch.py --limit 5 --dump
  python scripts/summarize_batch.py --limit 100 --max-minutes 20
  python scripts/summarize_batch.py --force --uids uids.txt --limit 100  # 文件每行一个 uid
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402
from core.llm_json import parse_llm_json  # noqa: E402
from core.grounding import mask_sensitive, unmask_json  # noqa: E402
from core.schema_llm import _log_call  # noqa: E402  Q73 成本记账
from core.loop_fold import fold_loops  # noqa: E402  R32 卡带折叠
from core.hallucination import strip_boilerplate  # noqa: E402  ASR 幻觉句剔除
from core.hallucination import effective_chars  # noqa: E402  口播有效字（判证据）
from core.evidence import (  # noqa: E402  生成层证据口径
    MIN_OCR_INPUT, MIN_SPEECH_CHARS, clean_ocr_input, ocr_evidence_chars,
)
from core.textutil import strip_junk_tail  # noqa: E402  标题平台尾巴（与卷面同源）

DB = ROOT / "config" / "state" / "catalog.sqlite3"
DUMP_DIR = ROOT / "pilot30"
OUT_DIR = ROOT / "ima-export"
# 占位符保真：默认关闭。
#
# 实测（2026-12-04）：同一段 970 字正文，纠错任务（/api/generate）与
# 摘要任务（/api/chat）都把 12 个占位符丢光了（保留 0 个）。
# 模型在「整理/提取」时不会照抄 ⟦E1⟧ 这类符号，掩码只起反作用。
#
# 数字保真改由三层保障：
#   1. 上游纠错已把正文数字修对，摘要照抄原文即可
#   2. scripts/grounding_check.py 做确定性数字校验（数字/年份/引号逐字）
#   3. core.grounding 的 MISSING 检测（将来若重新开掩码，占位符丢失会报错）
#
# --mask 保留为可选项，供换用更听话的模型时对比。
USE_MASK = False

# 失败重试上限（2026-12-04）：超过就转人工，不再自动重试。
# 起因是一条 JSON 截断的坏数据永远重试失败，守护每轮看到「无进展」，
# 3 轮后把整条流水线判成登录态失效并退出。坏数据不该拖停整条管道。
MAX_ATTEMPTS = store.SUMMARY_MAX_ATTEMPTS  # 唯一来源：core/store.py（R21）
_PROMPT_HASH = ''   # Q80：当前 prompt 指纹

# E6（2026-12-17）：单轮累计原文量预算。pick_rows 只选元数据后，正文由
# process_row 逐条加载，内存已不受批量影响；这个预算只控制「一轮 submit
# 多少任务」，避免 40 分钟窗口被 400 条巨件占满、一轮下来零产出。
# 1 亿字 ≈ 20 条 WPS 巨型报表；超时由 --max-minutes 兜底 cancel。
ROUND_CHAR_BUDGET = 100_000_000

# R212（12-15）：静默降级守卫。借鉴 FrankyPaipai 问答 V1 的教训——输入
# 塞不下时 LLM 会「悄悄砍要点」（长文要点 30→5，无人察觉）；本项目
# bk.plan 误降级小领域是同类坑的第二次印证。口径：源文本足够长而派生
# 输出（摘要+要点+适合谁+自测问题）占源比例异常低 → 疑似截断/降级。
DEG_MIN_SOURCE = 1500     # 源文本低于此长度不判（短文本输出短是正常的）
DEG_MIN_RATIO = 0.08      # 派生输出 < 源 8% 视为疑似收缩

# 【P5 12-17 用户拍板】R212 对表格类误判的修复。
# 实测：WPS 报表 643 条被标 suspect，主因全是「源 20057 字 → 输出 392 字（2%）」，
# 但抽查摘要质量完全正常（覆盖了各办事处销量排名、空铺货项等核心结论）。
# 根因：**表格的合理输出本来就短**——一张 5000 字的统计表，摘要写 400 字
# 已经把结论讲完，用「字符比例」衡量表格等于用错了尺子。
# 修复：表格类源文本改按「**要点条数**」衡量——不看字符比例，也不看行数比例。
#
# 【二次修正记录】第一版按「表格行数」比例（要点行/表格行 < 8%）也不对：
# 要点数有天然上限（points[:5]，合并后中位 12 条），而表格行数中位 202 行，
# 12/202 = 6% —— 比例永远达不到阈值，等于把规则从「误判」变成「全判」。
# 最终口径：**表格按「要点是否被砍」判**——
#   - 表格行数 < DEG_TABLE_MIN_ROWS（20）：表太小，不判；
#   - 表格行数 >= DEG_TABLE_BIG_ROWS（60，够大才该覆盖多个维度）却只产出
#     < DEG_TABLE_MIN_POINTS（3）条要点 → 疑似被砍要点，仍判 suspect；
#   - 其余（要点数正常，或表格不大）→ 不判。
# 口播类保持原字符比例口径不变。
DEG_TABLE_MIN_ROWS = 20       # 表格行数低于此不判（行少时输出短是正常的）
DEG_TABLE_BIG_ROWS = 60       # 表格行数达到此值才算「大表」（够大才该多要点）
DEG_TABLE_MIN_POINTS = 3      # 大表只产出少于此要点数 → 疑似被砍
DEG_TABLE_RATIO_MIN = 0.15    # 竖线占比低于此不算表格（普通口播里也有 | 分隔）


def _is_table_text(text: str) -> bool:
    """源文本是否是「表格型」——按竖线分隔的行占比判定。

    表格行形如 `| a | b | c |`，正文段落不会有连续竖线。
    纯函数，pytest 覆盖。
    """
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    piped = sum(1 for ln in lines if ln.count("|") >= 3)
    return piped / len(lines) >= DEG_TABLE_RATIO_MIN


def _table_row_count(text: str) -> int:
    """表格行数（形如 `| ... |` 的行）。纯函数。"""
    return sum(1 for ln in (text or "").splitlines()
               if ln.strip() and ln.count("|") >= 3)


def _out_units(parsed: dict | None) -> tuple[int, int]:
    """派生输出的两个口径：(字符数, 要点行数)。

    口播用字符数，表格用要点行数——表格的合理输出本来就短。
    """
    if not parsed:
        return 0
    points = parsed.get("points") or []
    if not isinstance(points, (list, tuple)):
        points = [points]
    n_points = sum(1 for p in points if str(p).strip())
    chars = (
        len(str(parsed.get("summary") or ""))
        + sum(len(str(p)) for p in points)
        + len(str(parsed.get("value") or ""))
        + sum(len(str(q)) for q in (parsed.get("questions") or []))
    )
    return chars, n_points


def degradation_check(source_len: int, parsed: dict | None,
                       text: str = "") -> str:
    """返回告警文案（空串=正常）。纯函数，pytest 覆盖。

    口径分两种（P5）：
      - 表格型源文本 → 按**要点条数是否被砍**判（大表却只有 1-2 条要点
        才算异常，口播那套字符比例对表格无意义）；
      - 口播型源文本 → 按**字符比例**判（原口径，8%）。
    text 为空串时按口播口径判（兼容旧的调用方式与测试）。
    """
    if not parsed:
        return ""
    chars, n_points = _out_units(parsed)
    # 表格与口播用各自的尺度：表格看行数（字符数门槛对它无意义——一张
    # 60 行的表字符数可以很少，但行数已经是「内容规模」的正确度量）。
    if text and _is_table_text(text):
        rows = _table_row_count(text)
        if rows < DEG_TABLE_MIN_ROWS:
            return ""
        if rows >= DEG_TABLE_BIG_ROWS and n_points < DEG_TABLE_MIN_POINTS:
            return (f"R212 静默降级疑似：表格源 {source_len} 字 / {rows} 行，"
                    f"派生要点仅 {n_points} 条"
                    f"（< {DEG_TABLE_MIN_POINTS} 条），疑似要点被砍")
        return ""
    if source_len < DEG_MIN_SOURCE:
        return ""
    if chars >= DEG_MIN_RATIO * source_len:
        return ""
    return (f"R212 静默降级疑似：源 {source_len} 字，派生输出仅 {chars} 字"
            f"（{chars / source_len:.0%} < {DEG_MIN_RATIO:.0%}），"
            "疑似截断或要点被收缩")

SYSTEM = "你是知识库编辑，负责给用户收藏的短视频写索引卡片。只输出 JSON，不要任何解释或代码块标记。"

TEMPLATE_SPEC = """请严格依据上面的转录内容输出 JSON，不要添加转录里没有的信息。若发现明显的同音错字（如把「起止时间」识别成「旗帜时间」），按上下文纠正后再理解。

关于 tools 字段（重要）：
- 只收视频里真实提到、能被读者直接去找来用的具体名字：软件、App、网站、模型、插件、硬件、书籍。
- 品牌名不算工具，除非视频讲了怎么用它。「抖音」「微信」这种只是载体的一律不收。
- 泛称不收：AI、大模型、提示词、编程、剪辑软件、声卡。
- 同一个工具在一条里只说一次；名字保持视频里的原样，不要翻译、不要补全版本号。
- 视频没提任何具体工具时，给空数组 []，不要为了填满而编。

关于 questions 字段（重要）：
- 写 3 个「用户可能会怎样提问」的自然问题，用来对齐检索时的提问措辞。
- 必须是有人真的会这么问的口吻，例如「怎么把 Gemini 接入 WPS？」「Few-shot 和 CoT 有什么区别？」，
  不要写成标题、命令或关键词堆砌，也不要照抄要点。
- 每个问题必须能由这条内容回答；答案在转录里找不到的不要编。

关于 concepts 字段（重要）：
- 只收这条里**解释了是什么/怎么用**的术语，每个给一句不超过 40 字的大白话解释。
- 例如 {{"term":"RAG","def":"先检索资料再把结果交给大模型生成答案，解决资料过期和乱编。"}}
- 只是顺口提到、没解释的名词不收；最多 5 个，没有给 []。

输出格式：
{{"summary":"一到两句话说明这条内容具体讲了什么，不超过80字","points":["要点1","要点2","要点3"],"value":"一句话说明它适合谁、能解决什么问题","tags":["主题词","主题词","主题词"],"tools":[{{"name":"工具名","use":"这条视频里用它做了什么"}}],"questions":["用户可能会怎么问1","用户可能会怎么问2","用户可能会怎么问3"],"concepts":[{{"term":"术语","def":"大白话解释"}}]}}"""


# 普通摘要的头部。字段说明（TEMPLATE_SPEC）只写一份，重写模板复用——
# 两处各抄一份必然漂移，而漂移后又看不出哪份才是口径。
TEMPLATE_HEAD = """下面是一条视频的口播转录，来自语音识别，可能没有标点、有同音错字。

标题：{title}
作者：{author}
分类：{bucket}

转录正文：
{text}

"""

# Q70 重写专用头部：把**质检给出的具体问题**交给模型。
# 这里曾经只是用同一个 TEMPLATE 再跑一遍 —— 同样的原文、同样的要求，
# 输出自然几乎逐字相同（实测重写前后只差一个「DIY」），
# 两次重写全耗在重复劳动上，最后照样转人工。重写必须带上判据。
REWRITE_HEAD = """下面是一条视频的口播转录，来自语音识别，可能没有标点、有同音错字。

**这是一次重写**：上一版摘要已被判定「含原文查不到的内容」，必须按质检意见修正。

质检指出的具体问题：
{faith_note}

上一版摘要（它含原文支持不了的内容，不要照抄，也不要换个说法保留）：
{prev_summary}

修正要求：
- 质检指出「原文没有」的内容，直接删掉，不要改成别的说法继续保留；
- 不要为了让摘要显得完整而补充推断；
- 宁可只写一两句原文能直接支持的事实，也不要凑满 80 字；
- points 只保留原文能逐条对上的；对不上的删掉，宁少不编。

标题：{title}
作者：{author}
分类：{bucket}

转录正文：
{text}

"""

TEMPLATE = TEMPLATE_HEAD + TEMPLATE_SPEC
REWRITE_TEMPLATE = REWRITE_HEAD + TEMPLATE_SPEC

# 图文/画面文字专用 head（2026-12-08）。不能复用口播 head：把 OCR 文字说成
# 「口播转录」会让模型按口语去补语气、人称、说话人，产出原文没有的东西。
# 知识在画面里（谱面/参数表/步骤图/界面截图），OCR 只是标签与说明。
OCR_HEAD = """下面是一条图文内容的画面文字（OCR 识别，可能有识别误差、可能有排版错乱）。
注意：这条内容的知识可能主要在原图里（谱面、参数表、步骤图、界面截图），画面文字只是其中的标签与说明。
只能依据下面的画面文字写摘要，不要编造原文没有的信息；若画面文字过于零碎、无法还原完整内容，
就在 summary 里如实说明「这是图文，核心信息在原图」，不要硬编。

标题：{title}
作者：{author}
分类：{bucket}

画面文字（OCR）：
{text}

"""
OCR_TEMPLATE = OCR_HEAD + TEMPLATE_SPEC


def prompt_hash() -> str:
    """Q80：当前摘要 prompt 的指纹（sha256 前 16 位）。

    用来判断「这次重跑是不是换了 prompt」：
    - 同一个 prompt 重跑 → 不升版本（幂等）
    - prompt 改了 → 版本递增，旧版本归档到 summary_versions
    """
    import hashlib
    material = TEMPLATE + MERGE_TEMPLATE + CHUNK_TEMPLATE
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def log(msg: str) -> None:
    print(msg, flush=True)


def call_ollama(host: str, model: str, prompt: str, timeout: int = 300,
                num_predict: int = 1600, task: str = "summarize") -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "think": False,
        # num_predict 1600：1100 曾是 JSON 截断的主要源头（工具列表一多就断尾）。
        # 但 1600 仍不够：实测一条 314 字的转录输出到 points 数组中间被截断，
        # 修完 JSON 能用，却已经浪费了一次模型调用。给到 3000 留足余量。
        "options": {"temperature": 0.2, "num_predict": num_predict, "num_ctx": 8192},
    }
    request = urllib.request.Request(
        f"{host}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    # 【2026-12-06】Q73 成本记账：摘要链路是**调用量最大**的一条路径
    # （每条一次，3000+ 条），此前它不记账 → 成本报告里只看得到质检与
    # 忠实度两条小路径的用量，摘要这条大头是黑的。口径统一走
    # core.schema_llm._log_call（写失败不影响主流程）。
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:      # noqa: BLE001  记账失败不影响主流程
        _log_call(model, task, 0, 0, int((time.time() - started) * 1000),
                  ok=False)
        raise
    _log_call(model, task,
              int(data.get("prompt_eval_count") or 0),
              int(data.get("eval_count") or 0),
              int((time.time() - started) * 1000))
    return (data.get("message") or {}).get("content", "") or ""


def parse_json(raw: str) -> dict | None:
    """模型偶尔会套 ```json 围栏或前后加话，这里逐层剥；截断则自动修复。

    重要：core.llm_json.parse_llm_json 已经能修复被 num_predict 截断的 JSON
    （补齐未闭合的字符串/括号、裁掉残缺尾部），它返回 None 只在彻底修不好时。
    原实现把它的异常吞成 None，等于白扔了修复能力——实测一条 314 字的转录
    被截断在 points 数组中间，修复后能完整取出 summary 和 points，
    却因为这里抛异常被判 failed。

    连锁后果比这条本身严重得多：待摘要队列只剩这一条时，它失败 → 守护认为
    「本轮无进展」→ 连续 3 轮 → 判定登录态失效 → 整个流水线退出。
    """
    if not raw or not raw.strip():
        return None
    try:
        result = parse_llm_json(raw)
    except Exception as exc:  # noqa: BLE001
        log(f"      JSON 解析异常：{type(exc).__name__}: {exc}")
        return None
    return result if isinstance(result, dict) else None


PLATFORMS = store.PLATFORM_NAMES


def normalize_tools(raw) -> list[dict[str, str]]:
    """模型偶尔给字符串数组，或 name 里带括号注释，这里统一成 [{"name","use"}]。

    顺带挡掉平台名：聊「用小红书找灵感」时模型爱把小红书当工具收进来，
    但它不是你能「打开使用的工具」，混进清单只会稀释排序。
    """
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            name, use = item.strip(), ""
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            use = str(item.get("use") or "").strip()
        else:
            continue
        name = name.strip("《》\"' ")
        if not name or len(name) > 40:
            continue
        if name.lower().replace(" ", "") in PLATFORMS:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "use": use[:60]})
        if len(out) >= 8:
            break
    return out


def _key(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def verify_tools(tools: list[dict[str, str]], source: str) -> tuple[list[dict[str, str]], int]:
    """工具名必须在转录里真实出现，否则视为模型脑补，直接丢弃。

    语音识别会把英文读成碎片（Gemini 被识别成 Jamina），模型会顺势编出
    「Jamina 4 Nihang」这种听起来很像的产品名。这里用原文反查兜底：
    整名对不上就逐词截短（Synthesizer V Studio → Synthesizer V），
    截到单词还找不到就判定为编造。
    """
    text_key = _key(source)
    kept: list[dict[str, str]] = []
    seen: set[str] = set()
    dropped = 0
    for tool in tools:
        words = tool["name"].split()
        matched = ""
        for cut in range(len(words), 0, -1):
            candidate = " ".join(words[:cut])
            key = _key(candidate)
            if len(key) >= 2 and key in text_key:
                matched = candidate
                break
        if not matched:
            dropped += 1
            continue
        key = _key(matched)
        if key in seen:
            continue
        seen.add(key)
        kept.append({"name": matched, "use": tool.get("use", "")})
    return kept, dropped


def normalize_concepts(raw) -> list[dict[str, str]]:
    """概念卡统一成 [{"term","def"}]，术语必须在原文里出现过，挡掉脑补。"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            term, definition = item.strip(), ""
        elif isinstance(item, dict):
            term = str(item.get("term") or item.get("name") or "").strip()
            definition = str(item.get("def") or item.get("meaning") or "").strip()
        else:
            continue
        if not term or term in seen or len(term) > 40:
            continue
        seen.add(term)
        out.append({"term": term, "def": definition[:120]})
        if len(out) >= 5:
            break
    return out


def verify_concepts(concepts: list[dict[str, str]], source: str) -> tuple[list[dict[str, str]], int]:
    """术语在原文里查不到就丢——和工具同理，防模型凭空造概念。"""
    text_key = _key(source)
    kept: list[dict[str, str]] = []
    dropped = 0
    for concept in concepts:
        key = _key(concept["term"])
        if len(key) >= 2 and key in text_key:
            kept.append(concept)
        else:
            dropped += 1
    return kept, dropped


CHUNK_TEMPLATE = """下面是一篇长转录的第 {idx}/{total} 段（按顺序），来自语音识别，可能有错字。

标题：{title}

本段内容：
{chunk}

只依据本段内容输出 JSON，不要添加没有的信息：
{{"summary":"这一段讲了什么，不超过50字","points":["要点1","要点2"],"tags":["主题词"],"tools":[{{"name":"工具名","use":"用来做什么"}}],"questions":["用户可能会怎么问"],"concepts":[{{"term":"术语","def":"大白话解释"}}]}}
- points 最多 8 条，优先保留别人没有的独特判断
- tools 规则同前：只收具体名字，泛称和平台名不收，没有给 []
- questions/concepts 规则同前：问句是用户真实口吻，概念必须有解释，没有给 []"""

MERGE_TEMPLATE = """一篇长转录已经按段读完了，下面是各段的小结和要点。请把它们合并成一张总索引卡片。

标题：{title}
共 {n} 段。

各段小结：
{chunk_summaries}

各段要点：
{chunk_points}

各段的用户问题：
{chunk_questions}

只依据上面的材料输出 JSON：
{{"summary":"整篇讲了什么，不超过80字","points":["要点1","要点2"],"value":"适合谁、解决什么问题","tags":["主题词"],"questions":["用户可能会怎么问1","用户可能会怎么问2","用户可能会怎么问3"],"concepts":[{{"term":"术语","def":"大白话解释"}}]}}
- points 最多 12 条：合并重复、去掉各段都一样的泛泛之谈，优先保留独特的判断
- value 从各段小结里推断，不要编造
- tags 合并各段的，最多 6 个
- questions 合并去重后最多 5 个，保留最像真实提问的；concepts 合并去重最多 5 个"""

SENTENCE_SPLIT = re.compile(r"(?<=[。！？；!?;\n])")

# 【P0 12-16】超长句兜底硬切：WPS 表格行是 6.5 万字无句号单句（一句里
# 几十万个空格分隔的数字），SENTENCE_SPLIT 切不开 → 整句塞给 ollama →
# num_ctx=8192 装不下 65908 token → HTTP 400 → 守护连续 3 条失败退出 →
# 1056 条报表摘要全线卡死。硬切优先在表格单元格边界（空格/竖线/制表符）
# 断，避免把一个数字劈成两半；找不到边界才按字符硬切。
MAX_CHUNK_CHARS = 7000  # 安全余量：实测 8000 字块 OK，65538 必 400；7000 留足 system+模板

# 【P10 12-17 用户拍板】块间重叠字符数（约块的 10%）。
# 跨块句子被拦腰截断会让 map 阶段丢实体——块尾的半句在下一块能接上。
CHUNK_OVERLAP_CHARS = 700
# 病态超长文档（2400 万字表格）切出 6000+ 块，逐块跑要几小时、守护超时仍卡死。
# 块数超过此上限时均匀采样（保留首尾），只对异常长文档生效；正常口播 ≤40 块零影响。
MAX_SUMMARY_CHUNKS = 40


def _limit_chunks(chunks: list[str], cap: int = MAX_SUMMARY_CHUNKS) -> list[str]:
    """块数过多时均匀采样到 cap 块（保留首尾），避免单条几千次模型调用。"""
    n = len(chunks)
    if n <= cap:
        return chunks
    idxs = sorted(set(round(i * (n - 1) / (cap - 1)) for i in range(cap)))
    return [chunks[i] for i in idxs]


def _hard_split(sentence: str, size: int,
                overlap: int = CHUNK_OVERLAP_CHARS) -> list[str]:
    """把超长单句切成 ≤size 的块，优先在单元格边界（空格/竖线/tab）断。

    【P10 12-17 用户拍板】块间保留 overlap：跨块句子被拦腰截断会让 map
    阶段丢实体（联网借鉴 LangChain / flow-like / llm4s 的长文分块结论）。
    overlap 只在**字符级硬切**时生效（表格行被切开的地方），句级切分
    本来就在句子边界断，不需要重叠。
    """
    out: list[str] = []
    while len(sentence) > size:
        window = sentence[:size]
        # 从窗口末尾往前找最近的单元格边界，避免切断数字
        cut = max(window.rfind(" "), window.rfind("|"), window.rfind("\t"))
        if cut < size // 2:  # 边界太靠前会让块过短，退化为按字符切
            cut = size - 1
        chunk = sentence[:cut + 1]
        out.append(chunk)
        # 下一块从本块末尾往回退 overlap 字符，保留被切断句子的上下文。
        # 回退量最多为本块的一半——否则 overlap 接近块长时每轮只推进
        # 1 个字符，块数会暴涨（实测 size=100/overlap=700 时 240 字能切出
        # 140 块）。clamp 后每轮至少推进半块。
        back = min(overlap, max(0, (cut + 1) // 2))
        sentence = sentence[cut + 1 - back:]
    if sentence:
        out.append(sentence)
    return out


def split_chunks(text: str, size: int) -> list[str]:
    """按句子边界切段，尽量均匀。硬切会把一个论点劈成两半。

    【P0 12-16】单句超过 size 时（WPS 表格行）调用 _hard_split 兜底，
    保证每块 ≤ size，杜绝整句塞进模型触发 400。
    """
    cap = min(size, MAX_CHUNK_CHARS)
    sentences = [s for s in SENTENCE_SPLIT.split(text) if s]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if len(sentence) > cap:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(sentence, cap))
            continue
        if current and len(current) + len(sentence) > cap:
            chunks.append(current)
            current = ""
        current += sentence
    if current:
        chunks.append(current)
    return chunks


def summarize_long(
    row: dict, text: str, args: argparse.Namespace, conn: sqlite3.Connection
) -> dict:
    """超长转录：分段抽要点 → 段结果落库 → 合并。

    段结果每次都先查库：改了合并规则或上次中断，已有段落不用重跑模型。
    """
    # 【P0 12-16】先切块再封顶：病态超长文档（WPS 2400 万字表格）采样到
    # 40 块，把单条调用从 6000+ 次压到 40 次，避免守护超时反复空转。
    chunks = _limit_chunks(split_chunks(text, args.chunk_chars))
    cached = {c["idx"]: c for c in store.load_summary_chunks(conn, row["uid"])}

    for idx, chunk in enumerate(chunks, 1):
        if idx in cached and not args.redo_chunks:
            continue
        # 占位符编号必须带块号前缀：各块若都从 E1 计数，回填会张冠李戴，
        # 段 1 的 ⟦E1⟧ 会被填成段 2 的专名。
        masked = mask_sensitive(chunk, key_prefix=f"{idx}_") if USE_MASK else None
        prompt = CHUNK_TEMPLATE.format(
            idx=idx, total=len(chunks), title=row["title"],
            chunk=masked.text if masked else chunk,
        )
        raw = call_ollama(args.host, args.model, prompt, timeout=420,
                          task="summarize_chunk")
        parsed = parse_json(raw)
        if not parsed:
            raise ValueError(f"第 {idx}/{len(chunks)} 段无法解析: {raw[:120]}")
        if masked:
            parsed, problems = unmask_json(parsed, masked)
            if problems:
                # 占位符被改写或丢失：前者会填错专名，后者会静默丢掉数字。
                # 摘要层的代价只是丢掉这一段的专名/数字，比填错更可接受，
                # 所以这里只记日志不重试，但把问题显式落库便于排查。
                log(f"      段 {idx} 有 {len(problems)} 个占位符异常：{problems[:3]}")
        store.save_summary_chunk(
            conn, uid=row["uid"], idx=idx, source_len=len(chunk),
            summary=str(parsed.get("summary") or ""),
            points=[str(p) for p in (parsed.get("points") or [])][:8],
            tags=[str(t) for t in (parsed.get("tags") or [])][:6],
            tools=normalize_tools(parsed.get("tools")),
            questions=[str(q) for q in (parsed.get("questions") or [])][:5],
            concepts=normalize_concepts(parsed.get("concepts")),
            model=args.model,
        )
        conn.commit()
        log(f"      段 {idx}/{len(chunks)} 完成（{len(chunk)} 字）")

    stored = store.load_summary_chunks(conn, row["uid"])
    if len(stored) != len(chunks):
        # 段数对不上（切法变了等），旧结果作废重来
        conn.execute("delete from summary_chunks where uid=?", (row["uid"],))
        return summarize_long(row, text, args, conn)

    # ---- 合并：段小结 + 段要点喂给模型出总卡片 ----
    chunk_summaries = "\n".join(
        f"第{i + 1}段：{c['summary']}" for i, c in enumerate(stored)
    )
    chunk_points = "\n".join(
        f"第{i + 1}段：{'；'.join(c['points'])}" for i, c in enumerate(stored) if c["points"]
    )
    chunk_questions = "\n".join(
        f"第{i + 1}段：{'；'.join(c['questions'])}" for i, c in enumerate(stored) if c["questions"]
    )
    prompt = MERGE_TEMPLATE.format(
        title=row["title"], n=len(stored),
        chunk_summaries=chunk_summaries, chunk_points=chunk_points,
        chunk_questions=chunk_questions or "（各段未提取问题）",
    )
    if row.get("is_rewrite") and (row.get("faith_note") or "").strip():
        # 超长条目的重写：合并这一步最容易再脑补（段小结已经压缩过一轮），
        # 所以在最前面把质检意见和目标再钉一遍。
        prompt = (
            "【重写要求】上一版摘要被判含原文没有的内容。质检意见：\n"
            f"{row['faith_note']}\n"
            "本次合并只保留各段要点里原文能直接支持的内容，对不上的一律不写。\n\n"
            + prompt
        )
    try:
        raw = call_ollama(args.host, args.model, prompt, timeout=420,
                          task="summarize_merge")
        parsed = parse_json(raw)
        if not parsed or not parsed.get("summary"):
            raise ValueError(raw[:120])
    except (urllib.error.URLError, ValueError, TimeoutError):
        # 合并失败不整体失败：程序化兜底
        parsed = {
            "summary": "；".join(c["summary"] for c in stored if c["summary"])[:80],
            "points": [p for c in stored for p in c["points"]][:12],
            "value": "",
            "tags": [t for c in stored for t in c["tags"]][:6],
            "questions": [q for c in stored for q in c["questions"]][:5],
            "concepts": [k for c in stored for k in c["concepts"]][:5],
        }
        log("      合并模型调用失败，已程序化兜底")

    # 工具合并程序化做：全段去重，再对全文反查防脑补
    raw_tools: list[dict] = []
    for c in stored:
        raw_tools.extend(c["tools"])
    merged_tools: list[dict] = []
    seen: set[str] = set()
    for tool in raw_tools:
        key = tool["name"].lower()
        if key not in seen:
            seen.add(key)
            merged_tools.append(tool)
    tools, dropped = verify_tools(merged_tools, text)
    if dropped:
        log(f"      丢弃 {dropped} 个原文查不到的工具名")

    questions = [str(q) for q in (parsed.get("questions") or [])][:5]
    concepts = normalize_concepts(parsed.get("concepts"))
    concepts, dropped_c = verify_concepts(concepts, text)
    if dropped_c:
        log(f"      丢弃 {dropped_c} 个原文查不到的概念（疑似脑补）")
    return {
        "summary": str(parsed["summary"]),
        "points": [str(p) for p in (parsed.get("points") or [])][:12],
        "value": str(parsed.get("value") or ""),
        "tags": [str(t) for t in (parsed.get("tags") or [])][:6],
        "tools": tools,
        "questions": questions,
        "concepts": concepts,
    }


def pick_rows(conn: sqlite3.Connection, limit: int, force: bool,
              uids: list[str] | None = None) -> list[dict]:
    """选待摘要行（E6 起**只返回轻量元数据**，正文由 process_row 逐条加载）。

    E6（2026-12-17）：旧实现在 SQL 里把 text/polished/ocr_text 全列
    fetchall——WPS 报表入库后 1059 条待摘要平均 486.9 万字，单轮 400 条
    ≈19.5 亿字一次性进内存，反复把整机拖进内存/磁盘风暴直至死机
    （12-17 13:40 系统强制重启实锤）。现在这里只查 uid+长度元数据；
    正文在 process_row 里按 uid 单条加载、处理完随 row 释放，
    同一时刻内存里只有 workers 条正文（workers 默认 2）。

    排序从 chars desc 改为 asc（**小条先摘**）：desc 时轮首第一条就是
    2498 万字巨件，--max-minutes 40 内连一条都摘不完，待摘要队列
    永久卡死（实测 12-15~12-17 待摘要 1059 纹丝不动）。小条先摘保证
    每轮必有落库产出；巨件自然排到轮末。单轮按 ROUND_CHAR_BUDGET
    控制累计量；队列全是巨件时至少保 1 条，不空转。

    ``uids`` 是定向重做清单（配合 ``--force``）：只在 ``where 1=1`` 后追加
    ``i.uid in (...)``，不改 --force 的全库语义、不动 SUMMARY_PENDING_WHERE
    （R25：与守护/看护计数同一字符串，动 where 就是口径漂移）。
    ``scripts/selfcheck.py`` G15 只消费 is_rewrite 与行数，兼容。
    """
    sql = """
        select i.uid, i.native_id, i.title, i.author, i.bucket,
               i.platform, coalesce(t.chars, 0) chars,
               length(coalesce(i.ocr_text, '')) ocr_len
        from items i
        left join transcripts t on t.uid = i.uid and t.status = 'ok'
        where 1=1
    """
    params: list = []
    if uids:
        marks = ",".join("?" for _ in uids)
        sql += f" and i.uid in ({marks})"
        params.extend(uids)
    if not force:
        # R25：候选条件复用 core.store.SUMMARY_PENDING_WHERE ——
        # 与守护/看护的计数是同一个字符串，不可能再出现「计数 0、挑选非空」。
        sql += f" and {store.SUMMARY_PENDING_WHERE}"
    # E6：asc = 小条先摘、巨条排轮末（原 desc 是 12-15 卡死队列的帮凶之一）
    sql += (" order by coalesce(t.chars, 0) asc,"
            " length(coalesce(i.ocr_text, '')) asc limit ?")
    rows = []
    if not force:
        params.append(MAX_ATTEMPTS)
    params.append(limit)
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        # est：本轮输入的保守字数估计（输入 = 口播(polished/text) 或画面文字，
        # 两者取大）。只用于日志与预算，不物化正文。
        item["est"] = max(int(item["chars"]), int(item["ocr_len"]))
        rows.append(item)
    if not force and not uids:
        # E6 单轮预算：超预算截断（至少保 1 条，全是巨件时不空转）。
        budget_rows: list[dict] = []
        total = 0
        for item in rows:
            if total and total + item["est"] > ROUND_CHAR_BUDGET:
                break
            budget_rows.append(item)
            total += item["est"]
        rows = budget_rows

    # ---- Q70：优先重写被判 suspect 的摘要 ----
    # 质检判 suspect 说明摘要写错了（编造了原文没有的东西）。
    # 此前这类条目只是被隔离，**摘要本身不会重写**——模型用同样的输入
    # 再跑一遍还是同样的错摘要，无限循环。
    # 现在把它们提到最前面重写（输入用纠错后正文），重写后仍 suspect
    # 才转人工（rewrite_attempts 有上限，不会无限重试）。
    #
    # 【2026-12-06 修】原来这里写的是
    #     picked = [r for r in rows if r["uid"] in want]
    # 而上面的候选集 `rows` 明确排除了「已有 ok 摘要」的条目
    # （not exists ... s.status='ok'）。**重写候选恰恰都是已有 ok 摘要的
    # 条目**——交集恒为空，所以 Q70 这条路径从上线起就没生效过：
    # 实测 `summarize_batch --limit 3` 输出「Q70 优先重写 0 条」。
    # 改成：单独按 uid 取重写条目的完整行（字段与主候选集一致）。
    if not force:
        try:
            rewrites = store.claim_rewrites(conn, limit=min(limit, 20))
        except sqlite3.OperationalError:
            rewrites = []
        if rewrites:
            want = {r["uid"] for r in rewrites}
            picked = _load_rows_by_uid(conn, want)
            # 主候选集里不可能有重写条目（互斥条件），但保险起见去重
            rest = [r for r in rows if r["uid"] not in want]
            # 补足到 limit（重写条目不够时仍取新的）
            need = limit - len(picked)
            rows = picked + rest[:need] if need > 0 else picked
            for r in rows:
                r["is_rewrite"] = r["uid"] in want
            log(f"Q70 优先重写 {len(picked)} 条被判 suspect 的摘要")
    return rows


def _load_rows_by_uid(conn: sqlite3.Connection, uids: set[str]) -> list[dict]:
    """按 uid 取待重写条目的**轻量行**（E6：正文由 process_row 逐条加载）。

    重写路径专用：这些条目已有 ok 摘要，不能走 pick_rows 的
    「排除已有摘要」过滤，只能按 uid 直接取。
    faith_note/prev_summary 是质检意见/旧摘要（短文本），随行带上；
    chars 只作 est 估计用。
    """
    if not uids:
        return []
    rows = []
    marks = ",".join("?" for _ in uids)
    sql = f"""
        select t.uid, t.native_id, i.title, i.author, i.bucket, i.platform,
               coalesce(t.chars, 0) chars,
               s.faith_note as faith_note, s.summary as prev_summary
        from transcripts t join items i on i.uid = t.uid
        left join summaries s on s.uid = t.uid
        where t.uid in ({marks})
          and t.status = 'ok' and t.chars > 0
          -- 【A17 切生产，2026-12-07】与 store._REWRITE_WHERE 同口径：
          -- 进卷的（core/keep + review/hold）都要取到。原来这里还留着
          -- 旧口径（keep_status 非 drop），claim_rewrites 认领到 1 条后又被过滤成 0，
          -- 自检 G15 实测「选出 0 条重写候选」——Q70 闭环静默断开。
          and ((i.decision_layer = 'core' and i.decision_status = 'keep')
               or (i.decision_layer = 'review' and i.decision_status = 'hold'))
    """
    for row in conn.execute(sql, tuple(uids)).fetchall():
        item = dict(row)
        item["est"] = int(item["chars"])
        rows.append(item)
    return rows


def _hydrate_row(conn: sqlite3.Connection, row: dict,
                 preserve_speech: bool = False) -> dict:
    """E6：按 uid 单条加载正文并生成摘要输入，处理完随 row 释放。

    判定逻辑从 pick_rows 旧行内逻辑原样搬来（口径不变）：
    polished 优先——原始 ASR 错字会污染摘要，纠错是总结的前置条件；
    口播有效字不足 MIN_SPEECH_CHARS 且画面证据 ≥100 字时改用画面文字。
    OCR 进 clean_ocr_input、标题进 strip_junk_tail。

    ``preserve_speech``：Q70 重写条目沿用旧行为——直接用纠错后口播
    （polished or text），不做画面文字回退。faithfulness_check 的判据
    与这条链路同源，混入 OCR 会造成「重写输入 ≠ 质检输入」的口径分叉。
    """
    r = conn.execute(
        "select coalesce(t.text, '') text, coalesce(t.polished, '') polished,"
        " coalesce(i.ocr_text, '') ocr_text"
        " from items i"
        " left join transcripts t on t.uid = i.uid and t.status = 'ok'"
        " where i.uid = ?", (row["uid"],),
    ).fetchone()
    if r is None:
        row["text"] = ""
        return row
    speech = (r["polished"] or "").strip() or r["text"] or ""
    # E6：polished 全文不能放回 row（会把巨件又留在内存），只留布尔标志
    # 给 evidence 判定用（「口播转录（已纠错）」vs「（原始）」）。
    row["has_polished"] = bool((r["polished"] or "").strip())
    # 生成口径：只剔处理故障留痕（[关键帧失败] …），保留关键帧画面描述。
    # 见 core.evidence.clean_ocr_input 的注释——判定层砍画面描述，生成层不砍。
    ocr = clean_ocr_input(r["ocr_text"] or "")
    # 标题先去平台垃圾尾巴再进 prompt：卷面早已剥（core.textutil），
    # 摘要输入此前没剥，实测 4 条把「版本过低，升级后可展示」写成视频观点。
    row["title"] = strip_junk_tail(row.get("title") or "")
    if preserve_speech:
        row["ocr_only"] = False
        row["text"] = speech
        return row
    # 口播证据是否足以支撑摘要。原来只判「有没有口播」，于是「今天教你」
    # 「好听」「本歌曲来自…」这种十几字开场白也算有正文，几百字的画面
    # 干货（谱面/参数表/步骤图）被整段丢掉，摘要只能写「转录仅包含…」。
    # 现按有效字判：口播不足 MIN_SPEECH_CHARS 且画面证据 ≥100 字时，
    # 改用画面文字。只影响此后新摘要——存量由定向重跑处理。
    speech_eff = effective_chars(speech)
    ocr_strong = ocr_evidence_chars(r["ocr_text"] or "") >= 100
    if speech and not (speech_eff < MIN_SPEECH_CHARS and ocr_strong):
        row["ocr_only"] = False
        row["text"] = speech
    else:
        row["ocr_only"] = len(ocr) >= MIN_OCR_INPUT
        row["text"] = ocr
    return row


def run(args: argparse.Namespace) -> int:
    global USE_MASK, _PROMPT_HASH
    if getattr(args, "no_mask", False):
        USE_MASK = False
    # Q80：算一次当前 prompt 指纹，重跑时据此决定要不要升版本
    _PROMPT_HASH = prompt_hash()
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    store.migrate(conn)

    if args.stats:
        progress = store.summary_stats(conn)
        with_tools = conn.execute(
            "select count(*) as c from summaries where status='ok' and tools not in ('','[]')"
        ).fetchone()["c"]
        log(f"已摘要 {progress['summarized']} 条，失败 {progress['failed']} 条，待摘要 {progress['pending']} 条")
        log(f"其中带工具记录 {with_tools} 条")
        conn.close()
        return 0

    if args.tool_index:
        write_tool_index(conn, args.tool_limit)
        conn.close()
        return 0

    uids = None
    if getattr(args, "uids", ""):
        uids = [x.strip() for x in Path(args.uids).read_text(
            encoding="utf-8").splitlines()
                if x.strip() and not x.startswith("#")]
        log(f"定向重做清单 {len(uids)} 条：{args.uids}")
    rows = pick_rows(conn, args.limit, args.force, uids)
    if not rows:
        log("没有待摘要的条目")
        conn.close()
        return 0

    log(f"选中 {len(rows)} 条（平均 {sum(r.get('est', 0) for r in rows) / len(rows):.0f} 字原文，"
        f"预算内累计 {sum(r.get('est', 0) for r in rows)} 字）")
    if args.dry_run:
        for row in rows:
            log(f"  [{row['bucket']}] {row['title'][:40]}")
        if args.dump:
            dump_markdown(conn)
        conn.close()
        return 0

    started = time.time()
    done = failed = skipped = 0
    consecutive_failures = 0

    def process_row(row: dict, args: argparse.Namespace) -> tuple:
        """单条处理：用自己的连接，多线程并发时不互相踩锁。"""
        thread_conn = sqlite3.connect(DB, timeout=30)
        thread_conn.row_factory = sqlite3.Row
        thread_conn.execute("pragma busy_timeout=30000")
        tick = time.time()
        # E6：正文在这里才逐条加载（pick_rows 只选元数据）——同一时刻
        # 内存里只有 workers 条巨型正文，处理完随 row 释放，
        # 不再是旧实现一次 fetchall 的 19.5 亿字。
        row = _hydrate_row(thread_conn, row,
                           preserve_speech=bool(row.get("is_rewrite")))
        text = row["text"]
        # 无口播、画面文字清洗后也为空（关键帧抽取失败、整条无字）。
        # 此时模型没有任何可依据的原文，只能拿标题猜——实测产出「画面文字仅
        # 显示部署时遇到关键帧抽取失败的报错信息」这种把系统故障当内容的摘要。
        # 正确处置是落 no_body（纯目录条目），不调模型。
        if not text.strip():
            store.save_summary(
                thread_conn,
                uid=row["uid"],
                native_id=row["native_id"],
                summary="", points=[], value="", tags=[], tools=[],
                questions=[], concepts=[], evidence="",
                model=args.model, source_len=0,
                status="no_body",
                error="无口播且画面文字为空（关键帧故障或无文字），摘要不适用",
                platform=row.get("platform") or "douyin",
            )
            # no_body 的语义是「没有可核验正文」，faith 必须一起清掉：
            # 留着旧摘要的 suspect，faithfulness_check 下一轮还会把它当候选择，
            # 用一份已经清空的摘要去判忠实度，结果只会是新一轮无意义结论。
            thread_conn.execute(
                "update summaries set faith_status='', faith_note='', needs_rewrite=0 "
                "where uid=?", (row["uid"],))
            thread_conn.commit()
            thread_conn.close()
            return ("skip", row, "", [], time.time() - tick, "")
        # R32：卡带先折叠再进模型。理由有两条：
        # ① 几百次「每天每夜」纯占 token（实测一条 10489 字的稿子，卡带占 2000+）；
        # ② 重复串会让模型跟着复读，把摘要写成同一句话。
        # 折叠只替换连续重复段，正常内容一字不改（core/loop_fold）。
        if text:
            text, loop_notes = fold_loops(text, row.get("platform"))
            if loop_notes:
                log(f"      折叠 {len(loop_notes)} 处卡带"
                    f"（{len(row['text'])}→{len(text)} 字）")
            # 2026-12-07：幻觉句剔除。不剔的话摘要会照抄这句，写出
            # 「并引导观众点赞订阅支持栏目」——那是 ASR 编的，不是视频内容。
            text, bp_hits = strip_boilerplate(text)
            if bp_hits:
                log(f"      剔除 {bp_hits} 处 ASR 幻觉句（{len(text)} 字）")
        try:
            # 超长走分段（段结果落库、合并可单独重跑）；不再静默截断——
            # 154 分钟播客只读前 27 分钟的教训就是这条 truncation。
            if len(text) > args.max_chars:
                result = summarize_long(row, text, args, thread_conn)
                summary = result["summary"]
                points = result["points"]
                value = result["value"]
                tags = result["tags"]
                tools = result["tools"]
                questions = result["questions"]
                concepts = result["concepts"]
                evidence = "口播转录（分段合并）"
                # 【P0 12-17】长文分支必须给 parsed 赋值：后面 R212 的
                # degradation_check(len(text), parsed) 是长短两条路径共用的，
                # 这里漏赋值会让长条目一返回就抛 NameError（不在外层
                # except 捕获列表里）→ fut.result() 炸掉主循环 → 分段
                # 继续算但全部条目不落库、--max-minutes 失效。
                # 合并结果就是最终摘要，降级检查的语义对象正是它。
                parsed = result
            else:
                masked = mask_sensitive(text) if USE_MASK else None
                # Q70 重写：必须把质检给出的问题喂进去。用普通 TEMPLATE 再跑
                # 一遍等于同一道题重做一次，输出逐字级相同（实测只差一个「DIY」）。
                if row.get("is_rewrite"):
                    prompt = REWRITE_TEMPLATE.format(
                        title=row["title"], author=row["author"], bucket=row["bucket"],
                        text=masked.text if masked else text,
                        faith_note=(row.get("faith_note") or "").strip()
                        or "（质检未给出具体问题：只写原文能直接支持的内容）",
                        prev_summary=(row.get("prev_summary") or "").strip() or "（无）",
                    )
                else:
                    # ocr_only：纯图文/只有画面文字 → 用 OCR head
                    tpl = OCR_TEMPLATE if row.get("ocr_only") else TEMPLATE
                    prompt = tpl.format(
                        title=row["title"], author=row["author"], bucket=row["bucket"],
                        text=masked.text if masked else text,
                    )
                raw = call_ollama(args.host, args.model, prompt,
                                  task="summarize")
                parsed = parse_json(raw)
                # 截断重试：JSON 明显没写完（模型输出以数组/对象中间态结束），
                # 用更大的 num_predict 再试一次。只重试一次，避免无限循环。
                if parsed is None or not parsed.get("summary"):
                    raw2 = call_ollama(args.host, args.model, prompt,
                                       num_predict=3000, task="summarize_retry")
                    parsed2 = parse_json(raw2)
                    if parsed2 and parsed2.get("summary"):
                        raw, parsed = raw2, parsed2
                if not parsed or not parsed.get("summary"):
                    raise ValueError(f"无法解析模型输出: {raw[:120]}")
                if masked:
                    parsed, unknown = unmask_json(parsed, masked)
                    if unknown:
                        log(f"      摘要有 {len(unknown)} 个占位符被改写：{unknown[:3]}")
                points = [str(p) for p in (parsed.get("points") or [])][:5]
                tags = [str(t) for t in (parsed.get("tags") or [])][:6]
                tools = normalize_tools(parsed.get("tools"))
                tools, dropped = verify_tools(tools, text)
                if dropped:
                    log(f"      丢弃 {dropped} 个原文中查不到的工具名（疑似脑补）")
                summary = str(parsed["summary"])
                value = str(parsed.get("value") or "")
                questions = [str(q) for q in (parsed.get("questions") or [])][:5]
                concepts = normalize_concepts(parsed.get("concepts"))
                concepts, dropped_c = verify_concepts(concepts, text)
                if dropped_c:
                    log(f"      丢弃 {dropped_c} 个原文中查不到的概念（疑似脑补）")
                if row.get("ocr_only"):
                    evidence = "画面文字 OCR（图文）"
                elif (row.get("platform") or "douyin") == "douyin":
                    evidence = "口播转录（已纠错）" if row.get("has_polished") else "口播转录（原始）"
                else:
                    evidence = "通用入口原文"

            # R212：静默降级检测——告警；新摘要标 suspect（重写路径除外，
            # suspect 会挡住忠实度重判，交给 faithfulness_check 决定去留）
            deg = degradation_check(len(text), parsed, text)
            if deg:
                log(f"      ⚠ {deg}")

            store.save_summary(
                thread_conn,
                uid=row["uid"],
                native_id=row["native_id"],
                summary=summary,
                points=points,
                value=value,
                tags=tags,
                tools=tools,
                questions=questions,
                concepts=concepts,
                evidence=evidence,
                model=args.model,
                source_len=len(text),
                platform=row.get("platform") or "douyin",
                # Q80：版本化依据。重写用的是另一套 prompt（带质检意见），
                # 单独打标 —— 否则同 hash 会被当「同 prompt 幂等重跑」，
                # 直接覆盖旧版、不留历史，也看不出这次是修正版。
                prompt_hash=(_PROMPT_HASH + "-rw") if row.get("is_rewrite") else _PROMPT_HASH,
            )
            # Q70：这是重写 → 记一次尝试次数；重写后的摘要由忠实度检查
            # 重新判定（ok 就清掉 needs_rewrite，仍 suspect 就等下一轮，
            # 超过上限就不再自动重写）。
            #
            # 【2026-12-06 修】重写后必须把 faith_status 重置为 ''，
            # 否则质检环节永远不会再看它一眼：faithfulness_check.pick()
            # 只挑 faith_status 为空的条目，而重写前的旧判定是 'suspect'。
            # 结果 = 重写完的摘要是新的，但质检结论还挂着**旧摘要**的
            # suspect，needs_rewrite 也永远清不掉 → 这条会被反复重写，
            # 直到撞上 MAX_REWRITE 转人工，而它其实早就修好了。
            # 重置为 '' = 「新摘要待检」，质检下一轮会重新判定它。
            if row.get("is_rewrite"):
                attempts = store.bump_rewrite_attempts(thread_conn, row["uid"])
                # 【2026-12-07 补】needs_rewrite 必须一起清零。它原来只在
                # faithfulness_check 判 ok 时才清，而重写成功后信状态被重置成
                # ''（待重判）——判定还没来得及跑，needs_rewrite 就一直是 1。
                # 后果：`select count(*) where needs_rewrite=1` 虚高（实测 6 条
                # 全是这种情况），而 `count_rewrites` 因 attempts 到顶又认领
                # 不到，两套计数各说各话。清成 0 后由重判决定要不要再置 1。
                thread_conn.execute(
                    "update summaries set faith_status='', faith_note='', "
                    "needs_rewrite=0 where uid=?", (row["uid"],))
                if attempts >= store.MAX_REWRITE:
                    log(f"  重写 {attempts} 次仍 suspect，转人工："
                        f"{row['title'][:30]}")
            # R212：新摘要疑似降级 → 直接标 suspect 入库，不进正常流
            # （faithfulness_check 只重判 faith_status=''，suspect 会被保住）
            elif deg:
                thread_conn.execute(
                    "update summaries set faith_status='suspect', "
                    "faith_note=? where uid=?", (deg, row["uid"]))
            # 成功后清零重试计数（之前失败过、这次成了）
            thread_conn.execute(
                "update summaries set attempts=0 where uid=?", (row["uid"],)
            )
            thread_conn.commit()
            thread_conn.close()
            return ("ok", row, summary, tools, time.time() - tick, "")
        except (urllib.error.URLError, ValueError, KeyError, TimeoutError, OSError) as exc:
            # 失败：累加重试计数。超上限后落 'gave_up' 终态，转人工，
            # 不再自动重试——否则这条会永远占着待摘要队列，
            # 让守护每轮都判「无进展」，最终把整条流水线拖停。
            err = f"{type(exc).__name__}: {exc}"
            try:
                if row.get("is_rewrite"):
                    # R25：重写失败**不能**走下面那条「清空摘要」的路径。
                    # 原实现会 save_summary(summary="", status='failed')：
                    #   ① 旧摘要被空空内容覆盖（version 归档里虽有，但不自动恢复）；
                    #   ② needs_rewrite 仍为 1、rewrite_attempts 仍是 0 →
                    #      下一轮又被 claim 去重写，同一份输入反复烧模型；
                    #   ③ 同时它还算「待摘要」（status=failed）→ 摘要队列也来抢，
                    #      一条坏数据被两套触发器同时反复重跑。
                    # 正确语义：旧摘要原样保留（它只是可疑，不是不可用），
                    # 记一次重写尝试把配额用掉（MAX_REWRITE=1 → 直接转人工）。
                    attempts = store.bump_rewrite_attempts(thread_conn, row["uid"])
                    log(f"  重写失败（第 {attempts} 次，上限 {store.MAX_REWRITE}），"
                        f"保留旧摘要转人工：{row['title'][:30]}")
                else:
                    thread_conn.execute(
                        "update summaries set attempts = coalesce(attempts, 0) + 1 where uid=?",
                        (row["uid"],),
                    )
                    thread_conn.commit()
                    attempts = int(thread_conn.execute(
                        "select attempts from summaries where uid=?", (row["uid"],)
                    ).fetchone()[0])
                    final_status = "gave_up" if attempts >= MAX_ATTEMPTS else "failed"
                    store.save_summary(
                        thread_conn,
                        uid=row["uid"],
                        native_id=row["native_id"],
                        summary="", points=[], value="", tags=[], tools=[],
                        questions=[], concepts=[], evidence="",
                        model=args.model, source_len=len(text),
                        status=final_status, error=err,
                        platform=row.get("platform") or "douyin",
                    )
                thread_conn.commit()
            except Exception as exc:
                # R297：写摘要失败必须留痕。原来直接 pass，调用方只看到模型
                # 返回的 err，误以为是模型没产出，实际是结果根本没落库。
                log(f"⚠ 写摘要失败 uid={row['uid']}: {type(exc).__name__}: {exc}")
            thread_conn.close()
            return ("failed", row, "", [], time.time() - tick, err)

    workers = max(1, args.workers)
    stopped_early = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(process_row, row, args): row for row in rows}
        for fut in as_completed(futures):
            if (args.max_minutes and (time.time() - started) / 60 > args.max_minutes
                    and not stopped_early):
                left = sum(1 for f in futures if not f.done())
                log(f"  达到时间上限，停止（剩约 {left} 条下次继续）")
                stopped_early = True
                pool.shutdown(wait=False, cancel_futures=True)
                break
            status, row, summary, tools, took, err = fut.result()
            if status == "ok":
                done += 1
                consecutive_failures = 0
                extra = "｜工具：" + "、".join(t["name"] for t in tools) if tools else ""
                log(f"  [{done + failed + skipped}/{len(rows)}] {took:.0f}s {summary[:50]}{extra}")
            elif status == "skip":
                # 无正文，已落 no_body（见 process_row）。不算失败，也不算完成。
                skipped += 1
                consecutive_failures = 0
                log(f"  [{done + failed + skipped}/{len(rows)}] 无正文→no_body "
                    f"{row['title'][:40]}")
            else:
                failed += 1
                consecutive_failures += 1
                log(f"  [{done + failed + skipped}/{len(rows)}] 失败 {err[:80]}")
                if consecutive_failures >= 3 and done == 0:
                    log("  连续失败且无成功，检查 ollama 是否在运行（ollama serve）")
                    stopped_early = True
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
        conn.commit()

    progress = store.summary_stats(conn)
    if args.dump:
        dump_markdown(conn)
    conn.close()

    if not args.dry_run:
        log(f"\n本批完成 {done} 条，无正文转目录 {skipped} 条，失败 {failed} 条，"
            f"用时 {(time.time() - started) / 60:.1f} 分钟")
        # Q72（2026-12-05）：批次事件。此前「这周摘要了多少条」只能翻日志。
        try:
            with store.connect(DB) as ec:
                store.log_event(
                    ec, "summarize_batch", "",
                    f"done={done};skipped={skipped};failed={failed}", ok=failed == 0,
                )
        except Exception as exc:  # noqa: BLE001  事件记录失败不该影响主流程
            log(f"  ! 事件记录失败：{exc}")
    log(f"累计：已摘要 {progress['summarized']} 条 / 待摘要 {progress['pending']} 条")
    return 0


def _lexicon() -> set[str]:
    path = ROOT / "config" / "hotwords.txt"
    if not path.exists():
        return set()
    return {
        _key(line.strip())
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def write_tool_index(conn: sqlite3.Connection, limit: int) -> Path:
    """把「收藏里被反复提到的工具」渲染成一份清单，可上传 ima 当成卷 08。"""
    tools = store.tool_index(conn, limit)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "08-工具清单.md"

    if not tools:
        path.write_text("# 工具清单\n\n暂无可统计的工具记录。\n", encoding="utf-8")
        log(f"工具清单为空，已写入 {path}")
        return path

    total = conn.execute("select count(*) as c from summaries where status='ok'").fetchone()["c"]
    with_tools = conn.execute(
        "select count(*) as c from summaries where status='ok' and tools not in ('','[]')"
    ).fetchone()["c"]

    lines = [
        "# 我收藏里提到的工具清单",
        "",
        f"统计口径：已生成摘要的 {total} 条中，{with_tools} 条明确提到了具体工具；"
        f"下表按「被多少条视频提到」排序，同名不同写法已归并。",
        "",
        "| 工具 | 提及条数 | 主要出现在 | 视频里用来做什么 |",
        "| --- | --- | --- | --- |",
    ]
    lexicon = _lexicon()

    def known(name: str) -> bool:
        # 只认精确命中：组合出来的名字（Anti Gravity Chinese Localization）要能被标出来
        return _key(name) in lexicon

    for tool in tools:
        bucket = max(tool["buckets"].items(), key=lambda kv: kv[1])[0] if tool["buckets"] else ""
        use = "；".join(tool["uses"][:2]) or "—"
        name = tool["name"]
        # 热词表里查不到的英文名，多半是语音识别听错的碎片，标出来别当准数用
        if any(ch.isascii() and ch.isalpha() for ch in name) and not known(name):
            name += "（名称待确认）"
        lines.append(f"| {name} | {tool['count']} | {bucket} | {use} |")

    lines += [
        "",
        "## 怎么读这份清单",
        "",
        "- 只在一条视频里出现过的工具，说明你还没形成系统性使用，别急着当成结论。",
        "- 标「名称待确认」的，是语音识别可能听错的英文名，去视频里核对一下再采用。",
        "- 同一个工具在一条视频里说多次只算一次，排的是「覆盖了多少条收藏」，不是提及频次。",
        "",
    ]

    path.write_text("\n".join(lines), encoding="utf-8")
    log(f"工具清单已写入 {path}（{len(tools)} 个工具，{with_tools} 条有工具记录）")
    return path


def dump_markdown(conn: sqlite3.Connection) -> None:
    """把库里所有摘要渲染成一份可读小样，便于人工抽查质量。"""
    rows = conn.execute(
        """
        select s.summary, s.points, s.value, s.tags, s.tools, i.title, i.author, i.bucket
        from summaries s join items i on i.uid = s.uid
        where s.status = 'ok'
        order by i.bucket, i.title
        """
    ).fetchall()
    if not rows:
        return
    chunks = [
        "# 单条摘要小样（本地 qwen3.5:9b 生成）\n",
        f"共 {len(rows)} 条，全部由转录正文压缩而来，未添加原文之外的信息。\n",
    ]
    for row in rows:
        chunks.append(f"### {row['title'][:52]}\n")
        chunks.append(f"- 作者：{row['author']}　分类：{row['bucket']}")
        chunks.append(f"- 概括：{row['summary']}")
        if row["points"]:
            chunks.append("- 要点：" + "；".join(row["points"].split("|")))
        if row["value"]:
            chunks.append(f"- 价值：{row['value']}")
        if row["tags"]:
            chunks.append("- 标签：" + "、".join(row["tags"].split("|")))
        tools = json.loads(row["tools"]) if row["tools"] else []
        if isinstance(tools, list) and tools:
            names = [
                t["name"] if isinstance(t, dict) else str(t)
                for t in tools
            ]
            chunks.append("- 工具：" + "、".join(n for n in names if n))
        chunks.append("")
    DUMP_DIR.mkdir(parents=True, exist_ok=True)
    path = DUMP_DIR / "摘要小样.md"
    path.write_text("\n".join(chunks), encoding="utf-8")
    log(f"小样已写入 {path}（{len(rows)} 条）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地模型批量生成单条摘要")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--host", default="http://localhost:11434")
    parser.add_argument("--max-chars", type=int, default=6000, help="超过则走分段摘要")
    parser.add_argument("--chunk-chars", type=int, default=4500, help="分段模式下每段的目标长度")
    parser.add_argument("--redo-chunks", action="store_true", help="忽略已存的段结果，全部重跑")
    parser.add_argument("--max-minutes", type=float, default=0)
    parser.add_argument("--workers", type=int, default=2,
                        help="并发数，需要 ollama 的 OLLAMA_NUM_PARALLEL 不小于此值")
    parser.add_argument("--force", action="store_true", help="重做已有摘要")
    parser.add_argument("--uids", default="",
                        help="定向重做：文件路径，每行一个 uid；配合 --force 只重做这些条目")
    parser.add_argument("--no-mask", action="store_true", help="关闭数字/专名占位符（仅调试 A/B 用）")
    parser.add_argument("--dump", action="store_true", help="把结果写成 markdown 小样")
    parser.add_argument("--tool-index", action="store_true", help="生成 08-工具清单.md")
    parser.add_argument("--tool-limit", type=int, default=120)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--stats", action="store_true")
    return parser


if __name__ == "__main__":
    raise SystemExit(run(build_parser().parse_args()))
