"""Q47（2026-12-05）：SelfCheckGPT 采样一致性幻觉检测。

**为什么加**：现有幻觉检测（`core/hallucination.py`）是**纯规则**——
单字重复、同句连说、黑名单句、置信度异常。它能挡住「请不吝点赞订阅转发」
这类已知幻觉句，但**挡不住换一种说法的编造**（同一段音乐跑四次出四种结果，
黑名单挡不住）。

SelfCheckGPT 的思路：把同一段文本**多次独立采样**让模型判断，
看答案是否一致——不一致说明模型在这段上「不确定」，那就是可疑的。
一致就放行，不进人工清单。这比单次判定更稳，也比单次判定更省人力
（只有不一致的才要人看）。

**判定口径**（R23 改）：
- 采样 N 次（默认 3），每次问「这段转录里有没有原文没有的内容」
- 按**多数决**：认为有编造的票数**过半** → suspect；不过半（含 1/2 平局）→ clean
- 采样无有效输出（超时/空返回）时记 unknown，**不判定**、保持原状态
- 提示词明确约束「不能用外部知识核实真伪」——不认识的新产品/版本号/人名
  不算编造，否则 AI 工具类内容会被系统性误判（实测：Opus 5.5、Hermes Agent
  都被判成「虚构」）

**成本控制**：只对**规则层已经标了 flags** 的条目跑 LLM 采样
（规则层 clean 的绝大多数是真内容，让 LLM 逐条采样 3 次会多花几十倍的钱）。
这样 LLM 只看「已经有可疑迹象」的那批，量很小。
"""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field

HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"

# 采样次数。SelfCheckGPT 原文用 3~5 次；3 次是性价比拐点
# （5 次的准确率提升很小，本是 3 倍）。
SAMPLES = 3

PROMPT = """下面是一段语音转录的文本（可能有同音错字，也可能整段是模型编的）。

文本：
{text}

问题：这段文本**自身**有没有编造痕迹？

【重要前提】你没有联网能力，也没有外部资料，**无法核实**某个产品或版本是否
真实存在。你的知识有截止时间，遇到你不认识的**新产品名、版本号、人名、工具名、
网站名**（例如某某 5.5、某某 Agent、某某插件），一律**不算编造**——那是你认识
不足，不是文本凭空生造。**不得**以「我记忆中不存在」作为判 true 的理由。

只在文本自身出现下列情况时才判 true：
1. 同一句/同一段几乎逐字反复出现（模型卡带式重复）
2. 明显乱码、无意义字符堆叠、语句中途断掉接不上
3. 前后自相矛盾（同一件事先说 A 又说非 A）
4. 与全文主题完全无关的整段插入

下列情况**不算**编造（判 false）：
- 同音错字、错别字、术语写错（如「非法 23」实为「FIFA23」）
- 数字写法不同（「456」写成「4 5 6」、「百分之二十」写成「20%」）
- 人名/品牌译名不统一、拼写有多种写法

只回答 JSON：{{"hallucinated": true 或 false, "reason": "一句话"}}"""

# 采样结果的解析容错
_JSON_RE = re.compile(r"\{[^{}]*\}", re.S)


@dataclass
class ConsistencyResult:
    """采样一致性判定结果。"""

    status: str = "clean"          # clean / suspect / unstable
    votes: int = 0                 # 认为「有编造」的采样数
    total: int = 0                 # 采样总数
    reasons: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def ratio(self) -> float:
        return self.votes / self.total if self.total else 0.0


def _call_once(text: str, timeout: int = 120) -> dict | None:
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT.format(text=text[:1500])}],
        "stream": False,
        # thinking 模型必须显式关：否则思考吃光 num_predict，content 为空
        "think": False,
        "format": "json",
        # num_predict 200：只需要一个 JSON + 一句话理由（实测 300 会写成长段
        # 分析，单次生成 20 秒、12 条/分钟，125 条要跑两个小时）。200 够用。
        "options": {"temperature": 0.7, "num_predict": 200, "num_ctx": 4096},
    }
    req = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:      # noqa: BLE001  模型异常一律当「无输出」
        from .schema_llm import _log_call
        _log_call(MODEL, "selfcheck", 0, 0, 0, ok=False)
        return None
    from .schema_llm import _log_call
    _log_call(MODEL, "selfcheck",
              int(data.get("prompt_eval_count") or 0),
              int(data.get("eval_count") or 0),
              int(data.get("total_duration") or 0) // 1_000_000)
    content = (data.get("message") or {}).get("content", "") or ""
    if not content.strip():
        return None
    m = _JSON_RE.search(content)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def check_consistency(text: str, samples: int = SAMPLES,
                      timeout: int = 120) -> ConsistencyResult:
    """跑 N 次采样，按**多数决**判定（R23 改）。

    此前只有「全票无编造」才判 clean，1/3 一律记 unstable 且**不放行**——
    等于 2 票说「没有编造」被 1 票否决，那批条目永远卡在待复核卷里
    （实测 12 条：两次判无编造、一次判有编造）。现按 SelfCheckGPT 通行做法
    取多数：赞成票不过半即 clean，过半才 suspect，正好打平才 unstable。
    """
    result = ConsistencyResult(total=samples)
    if not (text or "").strip():
        return result
    valid = 0          # 有效采样数（模型无输出/超时的不算票）
    for _ in range(samples):
        out = _call_once(text, timeout=timeout)
        if out is None:
            continue
        valid += 1
        if out.get("hallucinated") is True:
            result.votes += 1
            reason = str(out.get("reason") or "").strip()
            if reason and reason not in result.reasons:
                result.reasons.append(reason)
    result.total = valid
    if result.total == 0:
        # 一次都没拿到有效输出 → **不判定**（保持原状态）。
        # 必须用 unknown 而不是默认的 clean：模型不可用/超时时若返回 clean，
        # 调用方会把所有 suspect 当成「误判」批量放回主卷。
        result.status = "unknown"
        result.note = "采样无有效输出，未判定"
        return result
    result.note = (f"采样 {result.votes}/{result.total} 次认为有编造"
                   + ("；" + "；".join(result.reasons[:2]) if result.reasons else ""))
    if result.votes * 2 > result.total:
        result.status = "suspect"
    else:
        # 不过半（含 1/2 平局）→ 放行。依据用户既定的「keep 优先」原则：
        # 误隔离的代价是整条内容进不了知识库，而放行的代价只是读者可能
        # 看到一段可疑问句——后者靠卷内 ⚑ 提示就能兜住。
        result.status = "clean"
    return result
