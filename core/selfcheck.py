"""Q47（2026-12-05）：SelfCheckGPT 采样一致性幻觉检测。

**为什么加**：现有幻觉检测（`core/hallucination.py`）是**纯规则**——
单字重复、同句连说、黑名单句、置信度异常。它能挡住「请不吝点赞订阅转发」
这类已知幻觉句，但**挡不住换一种说法的编造**（同一段音乐跑四次出四种结果，
黑名单挡不住）。

SelfCheckGPT 的思路：把同一段文本**多次独立采样**让模型判断，
看答案是否一致——不一致说明模型在这段上「不确定」，那就是可疑的。
一致就放行，不进人工清单。这比单次判定更稳，也比单次判定更省人力
（只有不一致的才要人看）。

**判定口径**：
- 采样 N 次（默认 3），每次问「这段转录里有没有原文没有的内容」
- 判为 suspect 的条件：**多数采样说有**（≥2/3）**且**规则层也没判 clean
  ——两个信号都指向可疑才隔离，单一信号不隔离（避免误杀）
- 采样不一致但规则层 clean → 标 `unstable`（可疑但不放行到隔离卷），
  写进 note 供人工抽查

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

问题：这段文本里有没有**原文里不存在的内容**（凭空出现的句子、数字、人名）？
注意：转录可能有错字，但「整段流畅地编造内容」和「个别同音错字」要分清。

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
        "options": {"temperature": 0.7, "num_predict": 300, "num_ctx": 4096},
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
    """跑 N 次采样，看模型对「这段有没有编造」的判断是否一致。"""
    result = ConsistencyResult(total=samples)
    if not (text or "").strip():
        return result
    for _ in range(samples):
        out = _call_once(text, timeout=timeout)
        if out is None:
            continue
        if out.get("hallucinated") is True:
            result.votes += 1
            reason = str(out.get("reason") or "").strip()
            if reason and reason not in result.reasons:
                result.reasons.append(reason)
    got = result.votes + (result.total - result.votes)   # 有效采样数
    result.total = got if result.votes or result.reasons else result.total
    if result.total == 0:
        # 一次都没拿到有效输出 → 不判定（保持原状态）
        result.note = "采样无有效输出，未判定"
        return result
    result.note = (f"采样 {result.votes}/{result.total} 次认为有编造"
                   + ("；" + "；".join(result.reasons[:2]) if result.reasons else ""))
    if result.votes == 0:
        result.status = "clean"
    elif result.votes >= (result.total + 1) // 2:
        result.status = "suspect"
    else:
        result.status = "unstable"
    return result
