"""Q46（2026-12-05）：JSON Schema 约束解码。

此前三处 LLM 调用都只传 ``"format": "json"``——那只保证「输出是 JSON」，
不保证**字段名对、类型对、取值在枚举里**。于是：
- 质检的 ``type`` 偶尔吐出 ``"knowlege"``（拼错）→ 落到 unknown 桶
- ``score`` 偶尔是字符串 ``"8"`` → ``int()`` 抛异常 → 整条判成「LLM 无输出」
  → 默认 keep（本该 drop 的低价值条目被放行）
- 忠实度的 ``problems`` 数组偶尔写成对象 → 解析失败 → 判定失效

Ollama 0.40 的 ``/api/chat`` 支持把 JSON Schema 直接传给 ``format``，
由模型侧做约束解码——输出必然满足 schema。本模块提供三处共用的 schema
与调用封装，避免各写各的。

注意：**必须同时传 ``think: false``**。qwen3.5 是 thinking 模型，
思考会吃光 ``num_predict`` 预算，导致 content 为空（实测 num_predict=120
时 content 是空串，done_reason=length）。这是比 JSON 解析更隐蔽的坑。
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

# 质检：价值过滤的判定
QUALITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": ["knowledge", "shopping", "entertainment", "low"],
        },
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
        "reason": {"type": "string"},
    },
    "required": ["type", "score", "reason"],
}

# 忠实度：摘要里有没有原文支撑不了的说法
# 【Q52 2026-12-05】加 claims：RAGAS 风格的断言分解。
# 分数 = 被蕴含的断言数 / 断言总数（faithfulness 口径）。
FAITHFULNESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "faithful": {"type": "boolean"},
        "problems": {"type": "string"},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "entailed": {"type": "boolean"},
                    "evidence": {"type": "string"},
                },
                "required": ["claim", "entailed"],
            },
        },
    },
    "required": ["faithful", "problems"],
}


def chat_json(
    host: str,
    model: str,
    prompt: str,
    schema: dict[str, Any],
    *,
    timeout: int = 300,
    num_predict: int = 800,
    num_ctx: int = 8192,
    temperature: float = 0.1,
    system: str = "",
) -> dict[str, Any] | None:
    """带 schema 约束地调用 ollama，返回解析后的 dict。失败返回 None。

    失败一律返回 None 而不是抛异常——调用方的既有约定是「LLM 异常时
    默认保留」，改抛异常会让一批条目因为模型抖动被误处理。
    """
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        # thinking 模型必须显式关：否则思考吃光 num_predict，content 为空。
        "think": False,
        # Q46：传 schema 而非 "json"，字段与取值由模型侧约束。
        "format": schema,
        "options": {
            "temperature": temperature,
            "num_predict": num_predict,
            "num_ctx": num_ctx,
        },
    }
    request = urllib.request.Request(
        f"{host}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:      # noqa: BLE001  网络/模型异常一律按「无输出」处理
        return None
    content = (data.get("message") or {}).get("content", "") or ""
    if not content.strip():
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
