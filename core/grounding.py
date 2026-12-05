"""生成保真：高风险 token 占位符 + 回填 + 确定性来源校验。

为什么需要
----------
摘要/纠错模型有两个高发错误：
1. 把原文里的专名「纠正」成预训练里更常见的名字（Gitabee → GitHub）；
2. 改动或新增数字（1945 → 1944、纠错时凭空多出 14 个数字）。

提示词说「不许编」压不住这两类错误。这里的做法是：
- 送模型之前把数字和英文/混血专名换成占位符，模型没有原料去写错；
- 输出后由代码把占位符原样回填，模型改写占位符则判 failed；
- 事后用确定性规则校验数字、年份、引号跨度、英文专名是否能在原文找到。

设计约束
--------
- 纯标准库，不依赖 NER / 新模型；中文专名（如「凯乐石」）目前查不到，
  只能靠数字/英文/引文三类信号兜底，这是已知边界。
- 掩码可逆：mask + unmask 对正常输出必须逐字还原原文。
- 只用于生成前/生成后的文本变换与只读校验，不碰任何数据库状态。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# 高频通用词不掩码：掩码它们只会让摘要读不通，且它们不是「被纠正」的高危对象。
EN_WHITELIST = {
    "ai", "llm", "llms", "gpu", "cpu", "api", "app", "apps", "ui", "ux",
    "usb", "ios", "os", "pc", "vr", "ar", "3d", "fps", "rpg", "pdf", "ppt",
    "ps", "pr", "ae", "xgp", "dlsr", "html", "http", "https", "www", "com",
    "ip", "id", "max", "pro", "plus", "mini", "air", "one", "two", "free",
}

_EN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._+-]{2,}")
# 前后都不能紧挨字母/数字/点，避免切进 E1 占位符或 B660M 这类混血词内部。
_NUM_RE = re.compile(r"(?<![A-Za-z\d.])\d+(?:\.\d+)?(?![A-Za-z\d.])")
_NUM_OUT = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])")
# 中文数字只认「二十/七十六/三千」这类带单位的串，避免把「一一说明」误当数字。
_CN_NUM_RE = re.compile(r"[零〇一二两三四五六七八九十百千万]{2,8}")
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("《", "》"), ("“", "”"), ('"', '"'), ("'", "'"))


@dataclass
class MaskResult:
    text: str
    mapping: dict[str, str] = field(default_factory=dict)
    left: str = "⟦"
    right: str = "⟧"


def _pick_delim(text: str) -> tuple[str, str]:
    for left, right in (("⟦", "⟧"), ("⟪", "⟫"), ("〖", "〗")):
        if left not in text and right not in text:
            return left, right
    return "⟦", "⟧"


def mask_sensitive(text: str, *, key_prefix: str = "") -> MaskResult:
    """把英文/混血专名与两位以上数字换成占位符。返回可回填的结果。

    key_prefix：占位符编号前缀。多段文本分别掩码时必须传不同前缀，
    否则各段的 ⟦E1⟧ 互相冲突，回填会张冠李戴（曾导致英文专名丢失、
    闸门误判「英文词只剩 2/6」）。
    """
    if not text:
        return MaskResult(text or "")
    left, right = _pick_delim(text)
    result = MaskResult(text=text, left=left, right=right)
    out = text
    tag = f"{key_prefix}" if key_prefix else ""

    def en_sub(match: re.Match) -> str:
        token = match.group(0)
        if token.lower() in EN_WHITELIST:
            return token
        key = f"{left}E{tag}{len(result.mapping) + 1}{right}"
        result.mapping[key] = token
        return key

    out = _EN_RE.sub(en_sub, out)

    def num_sub(match: re.Match) -> str:
        token = match.group(0)
        if len(token) < 2 and "." not in token:
            return token
        key = f"{left}N{tag}{len(result.mapping) + 1}{right}"
        result.mapping[key] = token
        return key

    out = _NUM_RE.sub(num_sub, out)
    result.text = out
    return result


def _restore(text: str, masked: MaskResult) -> tuple[str, list[str]]:
    """回填。容忍模型把括号写成 [E1]；返回 (正文, 问题列表)。

    问题列表包含两类：
      · unknown：模型凭空造出来的占位符（不在映射表里）
      · missing：映射表里有、但输出中没出现的占位符——模型把该处内容
        删掉或改写成了别的东西。

    missing 这一类此前完全没被检测，导致模型重写正文时丢掉的数字/专名
    被静默删除（数字漂移的真凶之一），既不报错也不重试。
    """
    if not masked.mapping:
        return text, []
    out = text
    restored_keys: set[str] = set()
    for key, original in sorted(masked.mapping.items(), key=lambda kv: len(kv[0]), reverse=True):
        inner = key[len(masked.left):-len(masked.right)]
        hit = False
        for left, right in (
            (masked.left, masked.right), ("[", "]"), (masked.left, "]"), ("[", masked.right)
        ):
            candidate = f"{left}{inner}{right}"
            if candidate in out:
                out = out.replace(candidate, original)
                hit = True
        if hit:
            restored_keys.add(key)

    problems: list[str] = []
    leftover = re.findall(
        re.escape(masked.left) + r"[EN]\d+" + re.escape(masked.right), out
    ) + re.findall(r"\[[EN]\d+\]", out)
    problems.extend(leftover)

    missing = [k for k in masked.mapping if k not in restored_keys]
    if missing:
        problems.extend(f"MISSING:{k}" for k in missing)
    return out, problems


def unmask(text: str, masked: MaskResult) -> tuple[str, list[str]]:
    return _restore(text or "", masked)


def unmask_json(obj, masked: MaskResult) -> tuple[object, list[str]]:
    """递归回填 JSON 里的所有字符串值（不动 key）。"""
    unknown: list[str] = []

    def walk(value):
        if isinstance(value, str):
            restored, bad = _restore(value, masked)
            unknown.extend(bad)
            return restored
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    return walk(obj), unknown


# ---------------------------------------------------------------- 硬校验


@dataclass
class GroundReport:
    ok: bool
    failures: list[str] = field(default_factory=list)
    checked: dict[str, int] = field(default_factory=dict)


def _nfkc(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "")


def _key(value: str) -> str:
    return "".join(ch for ch in _nfkc(value).lower() if ch.isalnum())


def _norm_num(token: str) -> str:
    token = token.replace(",", "")
    if "." in token:
        head, tail = token.split(".", 1)
        head = head.lstrip("0") or "0"
        tail = tail.rstrip("0")
        return f"{head}.{tail}" if tail else head
    return token.lstrip("0") or "0"


def _risky(token: str) -> bool:
    return "." in token or len(token) >= 2


def _cn_to_int(token: str) -> int | None:
    """七十六 → 76。失败返回 None；只用于补齐数字证据，不参与生成。"""
    if not token or any(
        ch not in _CN_DIGITS and ch not in _CN_UNITS and ch != "万" for ch in token
    ):
        return None
    total = section = number = 0
    for ch in token:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            section += (number or 1) * _CN_UNITS[ch]
            number = 0
        else:  # 万
            section += number
            total += section * 10000
            section = number = 0
    value = total + section + number
    return value if value > 0 else None


def _cn_two(token: str) -> int | None:
    """二三年 → 23（口语年份用 20xx 补齐）。"""
    if len(token) != 2 or any(ch not in _CN_DIGITS for ch in token):
        return None
    return _CN_DIGITS[token[0]] * 10 + _CN_DIGITS[token[1]]


# 只把带单位或有序数词的中文数字当数字证据：
# 「七十六中」「三十二元」算；人名里的「谟西二十二」不算。
_CN_CTX_RE = re.compile(
    r"(?:第|约|共|超过|将近)([零〇一二两三四五六七八九十百千万]{2,8})"
    r"|([零〇一二两三四五六七八九十百千万]{2,8})(?:年|元|个|次|位|款|岁|人|天|分钟|小时|%)"
)


def _cn_numbers(text: str) -> set[str]:
    out: set[str] = set()
    for match in _CN_CTX_RE.finditer(text):
        token = match.group(1) or match.group(2)
        value = _cn_to_int(token)
        if value is not None and value >= 10:
            out.add(str(value))
    # 「二三年」这类两位口语年份单独补齐为 2023
    for match in re.finditer(r"([零〇一二两三四五六七八九]{2})年", text):
        value = _cn_two(match.group(1))
        if value is not None:
            out.add(str(2000 + value))
    return out


def _numbers(text: str) -> set[str]:
    """阿拉伯数字 + 有上下文的中文数字统一成归一化字符串集合。"""
    out = {
        _norm_num(tok) for tok in _NUM_OUT.findall(_nfkc(text)) if _risky(tok)
    }
    out.update(_cn_numbers(text))
    return out


def check_grounding(summary: str, source: str) -> GroundReport:
    """确定性校验：摘要里的数字/年份/引文/英文专名是否都能在原文找到。

    只输出证据缺口，不改任何状态。放行条件是 failures 为空；中文专名不在
    当前能力范围，因此「通过」不等于「绝对正确」，只表示没有可机械检出的硬伤。
    """
    failures: list[str] = []
    summary = summary or ""
    source = source or ""
    src_key = _key(source)
    counts = {"numbers": 0, "quotes": 0, "english": 0}

    src_nums = _numbers(source)
    for token in _NUM_OUT.findall(_nfkc(summary)):
        if not _risky(token):
            continue
        counts["numbers"] += 1
        if _norm_num(token) not in src_nums:
            failures.append(f"数字未在原文出现：{token}")
    for token in sorted(_cn_numbers(summary)):
        counts["numbers"] += 1
        if token not in src_nums:
            failures.append(f"中文数字未在原文出现：{token}")

    for left, right in _QUOTE_PAIRS:
        for match in re.finditer(re.escape(left) + r"([^" + re.escape(left + right) + r"]{2,40})" + re.escape(right), summary):
            quote = match.group(1)
            counts["quotes"] += 1
            if _key(quote) not in src_key:
                failures.append(f"引文非原文逐字：{quote[:24]}")

    for token in _EN_RE.findall(summary):
        if token.lower() in EN_WHITELIST:
            continue
        counts["english"] += 1
        if _key(token) not in src_key:
            failures.append(f"英文/专名未在原文出现：{token}")

    # 去重保序，防止同一断言刷屏
    failures = list(dict.fromkeys(failures))
    return GroundReport(ok=not failures, failures=failures, checked=counts)
