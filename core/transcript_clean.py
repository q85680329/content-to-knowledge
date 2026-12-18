"""转录正文净化：术语校准 + 重复词清理 + 繁简统一。

为什么需要（2026-12-05 用户实测反馈）
--------------------------------------
1. 重复词乱码：whisper 在「密集罗列英文术语」的场景下会陷进去圈。
   实测样本：
     - MIDI、CPU、CPU、CPU、CPU、CPU、CPU…（连续 30 次）
     - ChatGPT、GPT-4o、Claude、Gremini、DeepSeek、Grok、Teenage、Grok、
       Teenage、Grok、Teenage…（两个词交替循环）
   特征：同一个（或两个）英文词连续重复 ≥3 次，中间没有实质内容。
   这些不是「内容」，是 ASR 的解码退化。

2. 术语需要对照表校准：用户原话「识别的时候很容易出错，但是你搞得
   比它准的话就可以拿来对照」。所以这里维护一张术语表：把容易听错的
   写法映射到正确写法。表是「已知正确形式」，不是「猜测」——
   只在「ASR 写法与正确形式高度相似」时才替换，避免把真实内容改坏。

3. 繁简统一：whisper 输出偶发繁体（實/們/這/麼…）。用户要求
   「转录的原文要是简体中文的」。繁体字在大陆语境下属于识别错误。

安全约束（重要）
----------------
- 本模块只做「有把握」的改动：
  * 繁简转换：用字表逐字映射，只映射有确定简体对应字的；
  * 术语替换：必须命中「ASR 常见错写形态」白名单，不是任意模糊匹配；
  * 重复清理：连续重复 ≥N 次且重复段内无其他实质内容时才删。
- 任何改动都不改变「意思」，只修「识别错误」。
- 全部函数是纯函数，便于单测与 dry-run 预览。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# --------------------------------------------------------------- 繁简统一

# 只收「确定有简体对应字」的常用繁体字。逐字一对一映射，不做词组转换，
# 避免「乾淨/干燥」这类一简对多繁的歧义。
# 繁简对照表放在独立文件里：数据来自 OpenCC 官方字表（3151 条一对一映射），
# 手写大表容易出错（重复键、错字），这里用权威数据源生成。
from core._trad_map import TRAD_TO_SIMP  # noqa: F401


def to_simplified(text: str) -> tuple[str, int]:
    """繁体转简体。返回 (新文本, 替换字数)。

    只做逐字一对一映射——「一简对多繁」（乾/幹）这类无法靠字表唯一决定，
    不纳入表内，避免误改。
    """
    if not text:
        return text, 0
    out: list[str] = []
    count = 0
    for ch in text:
        simp = TRAD_TO_SIMP.get(ch)
        if simp is not None and simp != ch:
            out.append(simp)
            count += 1
        else:
            out.append(ch)
    return "".join(out), count


# --------------------------------------------------------------- 术语校准

# 术语表的两个部分（分开是为了避免自相矛盾）：
#
# 1) TERM_WRONG：ASR 确实会听错的形态 → 正确写法。
#    只收「正确形式唯一明确」的条目。用户实测出来的错写：
#    Gremini（→Gemini）、Teenage（→Grok）、Chadcat（→ChatCat）、
#    Half-Frams/HyperFrams（→Half-Frames）、Remotion10（→Remotion）、
#    汤爆（→夯爆）。
#
# 2) TERM_CANONICAL：规范写法的大小写/形态变体 → 规范写法本身。
#    作用是统一大小写（chatgpt → ChatGPT）与连字符形态
#    （anti-gravity → Antigravity）。
#
# 「原文本来就对」时不要动它——见 scripts/polish_transcript.py 的
# apply_term_fixes 双重条件判断。
TERM_WRONG: dict[str, str] = {
    # AI 模型 / 工具的音近错写
    "gremini": "Gemini",
    "germini": "Gemini",
    "teenage": "Grok",
    "chadcat": "ChatCat",
    "half frams": "Half-Frames",
    "half frames": "Half-Frames",
    "hyper frams": "Half-Frames",
    "remotion10": "Remotion",
    "claud code": "Claude Code",
    # 中文口语的音近错写
    "汤爆": "夯爆",
}

# 规范写法的大小写/形态变体 → 规范写法
TERM_CANONICAL: dict[str, str] = {
    "chatgpt": "ChatGPT",
    "chat gpt": "ChatGPT",
    "gpt4o": "GPT-4o",
    "gpt 4o": "GPT-4o",
    "gpt4": "GPT-4",
    "claude code": "Claude Code",
    "deepseek": "DeepSeek",
    "deep seek": "DeepSeek",
    "gemini": "Gemini",
    "grok": "Grok",
    "antigravity": "Antigravity",
    "anti gravity": "Antigravity",
    "anti-gravity": "Antigravity",
    "remotion": "Remotion",
    "chatcat": "ChatCat",
    "half-frames": "Half-Frames",
}

# 全部参与替换的条目（规范变体 + 错写形态）
ALL_TERMS: dict[str, str] = {**TERM_CANONICAL, **TERM_WRONG}


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=术语归一旧入口；真相源 fix_terms()
def normalize_for_term(text: str) -> str:
    """术语匹配用的规范化：小写 + 去空格 + 连字符归一。"""
    t = text.lower()
    t = re.sub(r"[\s\-_]+", "", t)
    return t


@dataclass
class TermFix:
    """一次术语替换的记录。"""
    wrong: str
    right: str
    count: int


def fix_terms(text: str) -> tuple[str, list[TermFix]]:
    """把已知的 ASR 错写还原成正确写法。

    匹配规则：
    - 大小写不敏感（ASR 会把 ChatGPT 写成 CHATGPT/chatgpt）；
    - 英文术语要求「词边界」，但边界的一侧允许是汉字——
      中文正文里术语紧贴汉字很常见（"用了ChatGPT和Claude"），
      若用严格 \\b 会因为 \\w 在 Python 里含汉字而失效。
    - 中文术语（如「汤爆」）直接字面匹配，不加边界。
    """
    if not text:
        return text, []
    fixes: list[TermFix] = []
    result = text
    # 长词优先（"gpt 4o" 先于 "gpt4"）
    for wrong in sorted(ALL_TERMS, key=len, reverse=True):
        right = ALL_TERMS[wrong]
        if re.search(r"[a-zA-Z]", wrong):
            # 按词段切分，段间允许 0~N 个空格/连字符/下划线：
            #   "anti gravity" → anti[\s\-_]*gravity
            # 这样 Antigravity / Anti Gravity / Anti-Gravity 都命中同一个键。
            # 左右不允许紧跟字母数字（避免把 xxxchatgpt 这种粘连词切开），
            # 汉字不算。
            parts = [p for p in re.split(r"[\s\-_]+", wrong) if p]
            inner = r"[\s\-_]*".join(re.escape(p) for p in parts)
            pattern = r"(?<![A-Za-z0-9])" + inner + r"(?![A-Za-z0-9])"
        else:
            pattern = re.escape(wrong)
        new_text, n = re.subn(pattern, right, result, flags=re.IGNORECASE)
        if n:
            fixes.append(TermFix(wrong=wrong, right=right, count=n))
            result = new_text
    return result, fixes


# --------------------------------------------------------------- 重复清理

# 连续重复的判定阈值
REPEAT_MIN_COUNT = 3      # 同一片段连续出现几次算退化
REPEAT_MIN_LEN = 2        # 片段至少几个字符（1 个字符的重复由幻觉检测负责）

# 英文词/中英混合词序列
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]*|[^\sA-Za-z0-9]")

# 分隔符 token：这些只是词与词之间的连接，不算「内容」。
# ASR 的重复退化形态是「词、分隔符、词、分隔符…」，
# 所以判断重复时必须跳过分隔符（见 find_repeat_runs）。
_SEP_TOKENS = set("、，,。.；;：:！!？?、/／|｜　 \t\n")


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def _token_spans(text: str, toks: list[str]) -> list[tuple[int, int]]:
    """算每个 token 在原文中的字符区间。"""
    spans: list[tuple[int, int]] = []
    pos = 0
    for tok in toks:
        idx = text.find(tok, pos)
        if idx < 0:
            idx = pos
        spans.append((idx, idx + len(tok)))
        pos = idx + len(tok)
    return spans


def find_repeat_runs(text: str, min_count: int = REPEAT_MIN_COUNT) -> list[tuple[int, int, str]]:
    """找出「同一词连续重复 ≥min_count」的区间。

    返回 (起始下标, 结束下标, 重复的内容) 列表，下标是字符级别。

    判定要点：
    1. 分隔符不参与「相同性」判断。ASR 的退化形态是
       「MIDI、CPU、CPU、CPU…」——词相同、分隔符相同，但 token 序列
       是 [CPU, 、, CPU, 、, CPU]，直接比相邻 token 永远匹配不上。
       正确做法是「跳过分隔符后再看词的序列」。
    2. 重复段内除了这个词不能有别的实词。像 "MIDI、CPU、CPU…" 里的
       CPU 前有 MIDI，属于「罗列」而非「卡住」，此时若 CPU 重复 ≥3 次
       仍可清理（保留第一个 CPU），但不能把 MIDI 一起删掉。
    """
    runs: list[tuple[int, int, str]] = []
    toks = _tokens(text)
    if not toks:
        return runs
    spans = _token_spans(text, toks)
    n = len(toks)

    i = 0
    while i < n:
        # 跳过前导分隔符
        if toks[i] in _SEP_TOKENS:
            i += 1
            continue
        word = toks[i]
        if len(word) < REPEAT_MIN_LEN:
            i += 1
            continue
        # 从 i 开始，收集「被分隔符隔开的同一个词」的连续出现
        j = i + 1
        count = 1
        last_word_idx = i
        while j < n:
            if toks[j] in _SEP_TOKENS:
                j += 1
                continue
            if toks[j].lower() == word.lower():
                count += 1
                last_word_idx = j
                j += 1
                continue
            break
        if count >= min_count:
            # 保留第一个词，删除到最后一个重复词为止
            runs.append((spans[i][0], spans[last_word_idx][1], word))
            i = last_word_idx + 1
        else:
            i += 1
    return runs


def collapse_repeats(text: str, min_count: int = REPEAT_MIN_COUNT) -> tuple[str, int]:
    """把「同一词连续重复」压成一个。返回 (新文本, 清理次数)。

    交替循环（Teenage、Grok、Teenage、Grok…）不在「同一词连续」范围内，
    由 collapse_alternating 处理。
    """
    if not text:
        return text, 0
    runs = find_repeat_runs(text, min_count)
    if not runs:
        return text, 0
    out: list[str] = []
    prev_end = 0
    for start, end, tok in runs:
        out.append(text[prev_end:start])
        out.append(tok)
        prev_end = end
    out.append(text[prev_end:])
    return "".join(out), len(runs)


def collapse_alternating(text: str, min_cycles: int = 4) -> tuple[str, int]:
    """清理「多个词循环重复」的退化。

    实测样本：
      - 2 词周期：Teenage、Grok、Teenage、Grok…
      - 3 词周期：MIDI、FUNK、GENU、MIDI、FUNK、GENU…

    识别方式：词序列以 P 为周期重复（P ≥ 2），周期内的词互不相同，
    且至少重复 min_cycles 轮。与 collapse_repeats 一样，分隔符不参与判断。

    安全约束：
    - 周期内必须有 ≥2 个互不相同的词（否则那是 collapse_repeats 的活）；
    - 周期长度上限 8，避免把正常的长列表误判成循环；
    - 至少 min_cycles 轮，避免误伤「恰好重复两三次」的自然表述。
    """
    if not text:
        return text, 0

    def _words_with_spans(t: str):
        toks = _tokens(t)
        spans = _token_spans(t, toks)
        # 只保留「实词」，并记录它们在原文中的区间
        out = []
        for tok, sp in zip(toks, spans):
            if tok not in _SEP_TOKENS:
                out.append((tok, sp))
        return out

    items = _words_with_spans(text)
    n = len(items)
    if n < 4:
        return text, 0

    total_removed = 0
    current = text
    # 最多迭代若干轮（每轮清理一处循环），避免病态输入导致长时间循环
    for _ in range(50):
        items = _words_with_spans(current)
        n = len(items)
        if n < 4:
            break
        found = None
        i = 0
        while i < n - 2 and not found:
            for period in (2, 3, 4, 5, 6, 7, 8):
                if i + period * 2 > n:
                    continue
                cycle = [items[i + k][0].lower() for k in range(period)]
                # 周期内必须有 ≥2 个互不相同的词
                if len(set(cycle)) < 2:
                    continue
                if any(len(w) < REPEAT_MIN_LEN for w in cycle):
                    continue
                # 数有几轮完整匹配
                cycles = 1
                j = i + period
                while j + period <= n:
                    block = [items[j + k][0].lower() for k in range(period)]
                    if block != cycle:
                        break
                    cycles += 1
                    j += period
                if cycles >= min_cycles:
                    # 保留第一轮周期词，删掉后面 cycles-1 轮。
                    # 用「原文切片」重建，而不是按词下标算删除区间——
                    # 避免分隔符边界算错、留下重复的顿号。
                    keep_end = items[i + period - 1][1][1]
                    if j + period > n:
                        # 循环延伸到文本末尾
                        tail_start = items[n - 1][1][1]
                    else:
                        tail_start = items[j - 1][1][1]
                    new_text = current[:keep_end] + current[tail_start:]
                    # 清理残留的重复分隔符（「、、」「，，」）
                    new_text = re.sub(r"([、，,。；;\s])\1{1,}", r"\1", new_text)
                    if new_text != current:
                        found = (new_text, cycles - 1)
                    break
            if not found:
                i += 1
        if not found:
            break
        current, removed = found
        total_removed += removed
    return current, total_removed


# --------------------------------------------------------------- 总入口

@dataclass
class CleanResult:
    """净化结果。"""
    text: str
    trad_fixed: int = 0
    term_fixes: list[TermFix] = field(default_factory=list)
    repeats_collapsed: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.trad_fixed or self.term_fixes or self.repeats_collapsed)

    def summary(self) -> str:
        parts = []
        if self.trad_fixed:
            parts.append(f"繁体转简体 {self.trad_fixed} 字")
        if self.term_fixes:
            parts.append("术语校准 " + "、".join(
                f"{f.wrong}→{f.right}×{f.count}" for f in self.term_fixes))
        if self.repeats_collapsed:
            parts.append(f"重复词清理 {self.repeats_collapsed} 处")
        return "；".join(parts) if parts else "无改动"


def clean_transcript(text: str) -> CleanResult:
    """转录正文净化总入口：繁简统一 → 术语校准 → 重复清理。"""
    if not text:
        return CleanResult(text=text)

    simplified, trad_n = to_simplified(text)
    fixed, term_fixes = fix_terms(simplified)

    # 先清理「连续重复」，再清理「交替循环」——交替清理依赖 token 序列
    collapsed, n1 = collapse_repeats(fixed)
    collapsed, n2 = collapse_alternating(collapsed)

    return CleanResult(
        text=collapsed,
        trad_fixed=trad_n,
        term_fixes=term_fixes,
        repeats_collapsed=n1 + n2,
    )
