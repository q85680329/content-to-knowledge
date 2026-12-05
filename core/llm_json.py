"""LLM JSON 输出解析：剥围栏 → 提取大括号 → 失败则修复截断。

背景：摘要/审阅脚本让 Ollama 输出 JSON，模型偶发在 num_predict 上限处被
截断（字符串断在半截、括号没闭合、末尾挂逗号）。原来 parse_json 直接
返回 None，整条报废重跑；本模块先把能修的修回来，实在修不好才认输。

repair 思路（按代价递增）：
1. 尾逗号清理 `,"}` → `"}`
2. 按栈补齐未闭合的字符串/括号（处理截断的主场景）
3. 悬空的 `"key":` 补 null；悬空 `"key": val` 由补引号自然闭合
4. 仍失败 → 从尾部按逗号逐级裁剪重试（最多 6 次），保住已完整的前缀字段
"""
from __future__ import annotations

import json
import re
from typing import Any


def _strip_fence(text: str) -> str:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    return text


def _extract_json_span(text: str) -> str | None:
    """截出最外层 JSON 片段。

    原实现用 rfind("}") 找结尾，遇到嵌套括号会取到「最内层之后的那个右括号」，
    把 span 撑大一个字符。实测一个完全合法的输出：

        ..."concepts": []}   ← 模型自己多写了一个 }
        }

    rfind("}") 取到最后的 }，span 就多吞了一个右括号；随后 _balance 补栈时
    发现多出的 } 无法配对，于是补出 '"}]}' 这种垃圾，最终 json.loads 失败——
    一条本来完全合法的输出被误判为「无法解析」。

    现在改成：从第一个左括号开始做括号配对扫描，找到与它真正配对的那个
    右括号。配不上（真截断）时退回 rfind 的老行为。
    """
    start = text.find("{")
    if start == -1:
        start = text.find("[")
    if start == -1:
        return None
    opener = text[start]
    closer = "}" if opener == "{" else "]"

    # 括号配对扫描（跳过字符串内部的括号）
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]

    # 没配平 = 真截断：退回「到最后一个右括号为止」，交给 _balance 补齐
    end = text.rfind(closer)
    if end <= start:
        return text[start:]
    return text[start : end + 1]


def _balance(text: str) -> str:
    """按栈补齐未闭合的字符串与括号；顺手清尾逗号。"""
    # 清尾逗号
    text = re.sub(r",\s*([}\]])", r"\1", text)
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append(ch)
            elif ch in "}]":
                if stack and ((ch == "}" and stack[-1] == "{") or (ch == "]" and stack[-1] == "[")):
                    stack.pop()
    if in_str:
        # 去掉尾部残缺的转义序列（\u0、\ 等会让闭合后的字符串仍非法）
        m = re.search(r"\\u[0-9a-fA-F]{0,3}$", text)
        if m:
            text = text[: m.start()]
        while text.endswith("\\"):
            text = text[:-1]
        text += '"'
    # 截断可能停在悬空的键上：`"points":` / `"points"`（键名刚写完）
    text = re.sub(r'"\s*:\s*$', ": null", text)
    text = re.sub(r'"\s*,\s*$', '",', text)
    # 悬空键 + 值被截成半个 token（如 `"n": 12` 合法；`"n": tru` 非法）→ 删掉这个键值对
    if re.search(r":\s*(tru|fals|nul)$", text):
        text = re.sub(r",?\s*\"[^\"]*\"\s*:\s*(tru|fals|nul)$", "", text)
    for ch in reversed(stack):
        text += "}" if ch == "{" else "]"
    return re.sub(r",\s*([}\]])", r"\1", text)


def _trim_to_last_comma(text: str) -> str | None:
    """裁掉最后一个未完成的元素，保住前缀。"""
    idx = max(text.rfind(","), text.rfind("{"), text.rfind("["))
    if idx <= 0:
        return None
    return text[:idx]


def _fix_cn_quotes_by_position(text: str, max_fix: int = 12) -> Any | None:
    """按 json 报出的错误位置，逐个把「字符串内容里的裸引号」换成中文引号。

    这是本地模型输出 JSON 的高频缺陷：模型在字符串值里写引号时，
    中文左引号 “ 会被输出成 ASCII "（或把右引号 ” 输出成 "），
    于是 JSON 字符串被提前闭合，后面全是语法错误。

    实测一条 314 字的转录：模型输出【完全合法】（结尾有 }），
    却报 "Expecting ',' delimiter"。根因是值里的一句
    「买“一水哥”和"45 场”的突破材料」——中文左引号是 ASCII ，
    把 JSON 字符串截断了。

    为什么不用「扫描时把所有字符串内的引号都替换」的做法：
    那样会把完全合法的 JSON 也搞坏——扫描无法区分「结构引号」和
    「内容引号」，而 JSON 语法要求字符串的结束引号后面只能是
    , } ] 或空白，据此可以精确判断哪个引号是多余的。

    所以这里用解析器给的错误位置定位：报在哪，就说明哪个引号提前闭合了
    字符串，把它换成中文引号再试。最多改 max_fix 次。
    """
    cur = text
    for _ in range(max_fix):
        try:
            return json.loads(cur)
        except json.JSONDecodeError as exc:
            pos = exc.pos
            # 错误位置往前找最近的引号——它就是提前闭合字符串的那个
            idx = cur.rfind('"', 0, pos + 1)
            if idx < 0:
                return None
            prev = cur[idx - 1] if idx > 0 else ""
            # 前面是内容字符 → 它是「右引号」；否则是「左引号」
            if prev and prev not in ":,{" and not prev.isspace() and prev != "[":
                repl = "”"
            else:
                repl = "“"
            cur = cur[:idx] + repl + cur[idx + 1:]
    return None


def parse_llm_json(raw: str) -> Any | None:
    """解析 LLM 输出里的 JSON，截断时自动修复。失败返回 None。"""
    if not raw or not raw.strip():
        return None
    text = _strip_fence(raw)
    span = _extract_json_span(text)
    if not span:
        return None

    # 原样先试（绝大多数输出本来就合法）
    try:
        return json.loads(span)
    except ValueError:
        pass

    # 内容里的中文引号修复（模型高频缺陷）：按错误位置逐个替换
    fixed = _fix_cn_quotes_by_position(span)
    if fixed is not None:
        return fixed

    repaired = _balance(span)
    try:
        return json.loads(repaired)
    except ValueError:
        pass

    # 补齐括号之后，再试一次引号修复（两者叠加的场景）
    fixed2 = _fix_cn_quotes_by_position(repaired)
    if fixed2 is not None:
        return fixed2

    # 逐级裁剪兜底：丢掉残缺的尾部元素，尽量保住前面的完整字段
    cur = repaired
    for _ in range(6):
        trimmed = _trim_to_last_comma(cur)
        if trimmed is None:
            return None
        cur = _balance(trimmed)
        try:
            return json.loads(cur)
        except ValueError:
            continue
    return None
