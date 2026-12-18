"""数字归一化：让「同一个数的不同写法」能被认出来。

背景
----
转录纠错（polish）会把阿拉伯数字改写成中文数字，或反过来：
    「13 个案例」→「三个案例」、「500 级」→「五百级」、
    「4 万多」→「四万多」、「20 步」→「两步」。
这些是**同一个数**，不是内容丢失。

而 core/hallucination.numeric_drift 早期只比对阿拉伯数字，
于是把上面这些全判成「纠错丢失数字 N/M」——大量误报，
真正的数字篡改（如 13 个案例被写成 3 个案例）反而被淹没。

本模块提供统一口径：
    normalize_numeric_tokens(text) -> Counter[str]
把一段文本里的数字全部折算成「十进制整数字符串」的多重集合，
用于比较「原文」与「纠错后」的数字是否一致。

口径约定（刻意保守，宁可漏报也不误报）：
1. 阿拉伯数字：支持小数（12.5）与单位换算（万/千/亿/w/k）。
2. 中文数字：长度 ≥2 的一律折算（七十六 → 76、三千五百 → 3500）；
   单字数字（一/二/两/三…）只在后面紧跟数量量词时才计入
   （「三个」→ 3，但「一起」「一定」不算）。
3. 「多」这类约数修饰不参与计算，两侧写法一致时自然抵消。

只读、纯函数，不改任何状态。
"""
from __future__ import annotations

import re
from collections import Counter

# ---------------------------------------------------------------- 阿拉伯数字

_AR_NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")

# 单位换算：阿拉伯数字紧跟单位
_AR_UNIT = re.compile(r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(亿|万|千|[wWkK])")
_UNIT_SCALE = {
    "亿": 100_000_000,
    "万": 10_000,
    "千": 1_000,
    "w": 10_000,
    "W": 10_000,
    "k": 1_000,
    "K": 1_000,
}

# ---------------------------------------------------------------- 中文数字

# 繁体原文转简体后，「一個」里的「個」会变成「个」，量词才匹配得上。
# 不引入 opencc 依赖，只做数字与量词相关的最小映射。
_TRAD_MAP = str.maketrans({
    "個": "个", "們": "们", "這": "这", "個": "个", "時": "时", "說": "说",
    "對": "对", "開": "开", "關": "关", "題": "题", "種": "种", "類": "类",
    "樣": "样", "點": "点", "錢": "钱", "萬": "万", "億": "亿", "圓": "圆",
    "裡": "里", "後": "后", "從": "从", "來": "来", "個": "个", "為": "为",
    "與": "与", "會": "会", "學": "学", "習": "习", "實": "实", "戰": "战",
    "發": "发", "現": "现", "經": "经", "過": "过", "還": "还", "讓": "让",
    "給": "给", "邊": "边", "動": "动", "態": "态", "數": "数", "據": "据",
    "圖": "图", "標": "标", "題": "题", "將": "将", "進": "进", "級": "级",
    "網": "网", "頁": "页", "線": "线", "應": "应", "該": "该", "麼": "么",
})


def to_simplified(text: str) -> str:
    """最小繁简归一：只影响数字/量词判定，不改正文。"""
    if not text:
        return ""
    return text.translate(_TRAD_MAP)


_CN_CHARS = "零〇一二两三四五六七八九十百千万亿"
_CN_NUM = re.compile(f"[{_CN_CHARS}]{{1,8}}")
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_SMALL_UNITS = {"十": 10, "百": 100, "千": 1_000}
_CN_BIG_UNITS = {"万": 10_000, "亿": 100_000_000}

# 数量量词：单字中文数字后面跟这些，才算「数量」。
#
# 「分」的处理是本表最容易出错的地方（2026-12-04 修复）：
#   - 「十分满意」「百分之五」里的「分」是副词/分母，不是量词 → 不计；
#   - 「十分钟」「三分钟」里的「分钟」是真正的时长量词 → 必须计。
# 原实现只看量词的首字（tail=='分' 就跳过），导致「十分钟/两分钟」整条漏判，
# 数字漂移检测因此把「十分钟→10分钟」误报成「纠错丢失数字」。
# 现在捕获完整量词，按「分钟」与「分」分别处理。
_QUANTIFIER = (
    "个|只|条|张|次|回|步|款|件|年|月|日|天|秒|分钟|小时|人|位|名|种|类|项|"
    "倍|成|块|元|级|岁|米|厘米|斤|杯|瓶|台|辆|架|套|页|章|集|期|轮|场|局|班|门|课|"
    "题|字|排|层|栋|座|根|支|片|粒|颗|棵|株|头|匹|艘|组|面|份|档|季|版|口|针|"
    "招|篇|首|册|道|味|服|分"
)
_CN_SINGLE_QUANT = re.compile(f"([{_CN_CHARS}])(?=(?:{_QUANTIFIER}))")


def cn_to_value(token: str) -> int | None:
    """中文数字 → 整数。无法解析返回 None。支持 亿/万/千/百/十。

    「三千五百」→ 3500；「两万」→ 20000；「二三年」→ None（口语年份不算数量）。
    """
    if not token:
        return None
    if any(ch not in _CN_DIGITS and ch not in _CN_SMALL_UNITS and ch not in _CN_BIG_UNITS
           for ch in token):
        return None
    total = 0          # 已结算的「亿/万」大段
    section = 0        # 当前小段（百/十/个位）
    number = 0         # 待用数字
    has_digit = False
    for ch in token:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            has_digit = True
        elif ch in _CN_SMALL_UNITS:
            if number == 0 and ch == "十":
                number = 1          # 「十三」的前导十
            section += number * _CN_SMALL_UNITS[ch]
            number = 0
        else:  # 万 / 亿
            section += number
            total = (total + section) * _CN_BIG_UNITS[ch]
            section = number = 0
    value = total + section + number
    if not has_digit:
        return None
    return value


def _fmt_num(value: float) -> str:
    """统一成整数字符串；小数保留一位有效数字（12.5 → '12.5'）。"""
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return repr(round(float(value), 6))


def normalize_numeric_tokens(text: str) -> Counter:
    """把文本里的数字折算成归一化多重集合。

    >>> normalize_numeric_tokens("一共三个案例")["3"]
    1
    >>> normalize_numeric_tokens("一共13个案例")["13"]
    1
    """
    out: Counter = Counter()
    if not text:
        return out
    text = to_simplified(text)

    # 1) 带单位的阿拉伯数字：4万 → 40000，20 步无关
    #
    # 【R260 修】千分位必须先去逗号再转 float：_AR_UNIT 的第一个分支
    # `\d{1,3}(?:,\d{3})+` 会匹配到「5,000」，而 float("5,000") 直接抛
    # ValueError（不能转成 float）。实测 wechatfav:4868d3898fe48be9 的
    # 口播里有「5,000亿」→ numeric_drift 抛异常 → detect_hallucination.py
    # 的漂移补扫整段崩掉（该行之后的 24 条本轮不再补扫）。
    # 同文件 _AR_NUM 路径本来就有 .replace(",", "")，此处两处口径不一致，
    # 现在统一。
    rest = _AR_UNIT.sub(
        lambda m: " " + _fmt_num(float(m.group(1).replace(",", ""))
                                 * _UNIT_SCALE[m.group(2)]) + " ",
        text,
    )
    for token in _AR_NUM.findall(rest):
        out[_fmt_num(float(token.replace(",", "")))] += 1

    # 2) 中文数字（长度 ≥2）：七十六 → 76
    #    先把带单位的（万/亿/千）整体折算，再处理纯小节
    def cn_repl(match: re.Match) -> str:
        token = match.group(0)
        if len(token) == 1:
            # 单字中文数字交给第 3 步按量词判定（「一起」不是数量）
            return token
        value = cn_to_value(token)
        if value is None:
            return token
        out[_fmt_num(value)] += 1
        return " "          # 已消费，避免后面重复统计

    cn_text = _CN_NUM.sub(cn_repl, text)

    # 3) 单字中文数字 + 数量量词：三个 → 3、十个 → 10
    #    「十」既是小单位（十三=13 的十）又能单独表数量（十个=10），
    #    单字且后接量词时按 10 计；「一起」「一定」没有量词，不计。
    for match in _CN_SINGLE_QUANT.finditer(cn_text):
        ch = match.group(1)
        # 判定量词时要看完整量词，不能只看首字：「分钟」是时长量词要计，
        # 单独的「分」是副词/分母不计（「十分满意」「百分之五」）。
        tail = cn_text[match.end():]
        quant = ""
        for candidate in ("分钟", "小时", "厘米"):
            if tail.startswith(candidate):
                quant = candidate
                break
        if not quant:
            quant = tail[0] if tail else ""
        if quant == "分":
            # 「十分满意」「百分之五」：分不是量词
            continue
        if ch == "十":
            value = 10
        elif ch in _CN_DIGITS:
            value = _CN_DIGITS[ch]
        else:
            continue
        if value == 0:
            continue
        out[_fmt_num(value)] += 1

    return out


_BOTH_NUM = re.compile(
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)|([" + _CN_CHARS + r"]{1,8})"
)


def numeric_stream(text: str) -> str:
    """按出现顺序把数字拼成一条字符流（R23 新增）。

    用途：识别「同一个数被写成不同切分」这种**写法差异**，而非数值改变。
    实测（2026-12-06 吉他教学内容被误隔离）纠错会把口语数字标准化并加分隔符：

        「456」→「4 5 6」「4321弦」→「4、3、2、1 弦」
        「五六弦」→「5、6 弦」「五一」→「5、1」

    多重集合比对会把这种当成「丢失 N 个 + 新增 M 个」，比例 100%，
    于是被标「数字漂移」进隔离卷——数字其实一个没改。

    这里把**单字中文数字**（一~九/两/零）也折成 ASCII 后拼起来，于是
    上面四种写法两侧都是 `456` / `4321` / `56` / `51`，可判为同一串。
    带单位的中文数字（十/百/千/万/亿，如「七十六」「三千五百」）**不进**
    字符流——它们由 normalize_numeric_tokens 的按值归一处理，混进字符流
    反而会把「七十六」和「76」拆成不同签名。

    真正的改数（456→457、13 个→3 个）字符流不同，仍然能检出。
    """
    if not text:
        return ""
    text = to_simplified(text)
    rest = _AR_UNIT.sub(
        lambda m: " " + _fmt_num(float(m.group(1).replace(",", ""))
                                 * _UNIT_SCALE[m.group(2)]) + " ",
        text,
    )
    parts: list[str] = []
    for m in _BOTH_NUM.finditer(rest):
        ar, cn = m.group(1), m.group(2)
        if ar:
            parts.append(_fmt_num(float(ar.replace(",", ""))))
            continue
        if any(ch in _CN_SMALL_UNITS or ch in _CN_BIG_UNITS for ch in cn):
            continue        # 带单位：交给按值归一，不进字符流
        parts.append("".join(str(_CN_DIGITS[ch]) for ch in cn if ch in _CN_DIGITS))
    return "".join(parts)


def numeric_diff(raw: str, out: str) -> tuple[int, int, int]:
    """返回 (丢失数, 新增数, 原文数字总数)。

    丢失 = 原文有而纠错后没有；新增 = 纠错后有而原文没有。

    R23：先比「数字字符流」。若两侧拼起来完全一致，只是被空格/顿号隔开的
    位置不同（「456」↔「4 5 6」），判定为**没有漂移**，直接返回 0 增量。
    否则再按归一化多重集合比对。

    注意：原转录里的 Whisper 幻觉重复会塞进大量数字，纠错又会顺手清理
    这些重复，因此本检测仍会把「清理幻觉重复」报成「丢失数字」。
    这类条目交人工在面板上对照原文/纠错后文本裁决（面板已支持左右对照），
    不用启发式规则去猜——误判代价高于漏判。
    """
    src = normalize_numeric_tokens(raw)
    dst = normalize_numeric_tokens(out)
    total = sum(src.values())
    raw_stream = numeric_stream(raw)
    if raw_stream and raw_stream == numeric_stream(out):
        # 数字一个没变，只是切分/分隔符不同
        return 0, 0, total
    lost = sum((src - dst).values())
    added = sum((dst - src).values())
    return lost, added, total


if __name__ == "__main__":  # 手工自检
    samples = [
        ("500 级", {"500": 1}),
        ("五百级", {"500": 1}),
        ("13 个案例", {"13": 1}),
        ("三个案例", {"3": 1}),
        ("四万多", {"40000": 1}),
        ("4 万多", {"40000": 1}),
        ("20 步", {"20": 1}),
        ("两步", {"2": 1}),
        ("一起走", {}),
        ("七十六中", {"76": 1}),
        ("2x 加速", {"2": 1}),
        # 时长量词：「分钟」要计，「分」作副词/分母不计（2026-12-04 修复）
        ("十分钟", {"10": 1}),
        ("三分钟", {"3": 1}),
        ("1分钟", {"1": 1}),
        ("十分满意", {}),
        ("百分之五", {}),
        ("十分之一", {}),
        ("一分半", {}),      # 保守不计：1.5 分的写法不统一，两侧同样不计即抵消
    ]
    for text, expect in samples:
        got = {k: v for k, v in normalize_numeric_tokens(text).items() if v}
        flag = "OK " if got == expect else "FAIL"
        print(f"{flag} {text!r} -> {got} (期望 {expect})")

    print("\n--- numeric_diff：连写数字被拆开不算漂移（R23）---")
    diffs = [
        ("弹 456 弦", "弹 4 5 6 弦", (0, 0, 1)),      # 拆分不算
        ("1234 和 5678", "1 2 3 4 和 5 6 7 8", (0, 0, 2)),
        ("共 13 个案例", "共 3 个案例", (1, 1, 1)),     # 真改数要检出
        ("速度 120", "速度 120", (0, 0, 1)),
    ]
    for raw, out, expect in diffs:
        got = numeric_diff(raw, out)
        flag = "OK " if got == expect else "FAIL"
        print(f"{flag} {raw!r} -> {out!r} = {got} (期望 {expect})")
