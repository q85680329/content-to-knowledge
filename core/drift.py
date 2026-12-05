"""致幻漂移检测：纠错层最危险的两类错误，用确定性规则抓，不靠提示词。

为什么单独成模块
----------------
`core/numeric.py` 只回答「数字总数对不对」，`core/grounding.py` 只校验
摘要侧的数字/引文/专名。但纠错层（ASR 原文 → polished）有它独有的两种
病，都直接毁掉「转录原文准确率」这个第一目标：

1. **凭空编造**：原文只有「业务业务业务…」这类 ASR 退化，模型却输出
   一整段通顺教程。长度比闸门拦不住（等长替换），必须看「字从哪来」。
2. **数字改写**：原文「一共13个案例」被改成「一共三个案例」，13→3
   语义反转。按比例判丢失（13 在 200 个数字里只占 0.5%）会被稀释，
   旧实现因此把它洗白成「写法变化」。必须按位置对齐看「这一处的值变了没」。

两条判据都是纯函数、可解释、可写断言，不依赖模型判断。

判据一：字符集覆盖率（char_coverage）
------------------------------------
正常纠错只替换少量字，输出里 95%+ 的字仍来自原文。
凭空编造会引入大量原文根本没有的字 → 覆盖率断崖式下跌。
用**多重集**而非集合：原文「业务」55 个，输出若只有 6 个不白给分。

判据二：数字改写（numeric_rewrites）
------------------------------------
1. 从两边按出现顺序抽出归一化数字序列；
2. 用 difflib 对齐这两条序列（不对齐字符，避免标点噪音）；
3. 只报 `replace` 块且拼接后不等的 —— 那才是「同一位置的值被换掉」；
   - 排除型号数字（B6600/N95/H264 紧邻字母的数字）
   - 排除切分差异（456 vs 4,5,6 → 拼接相等即放过）

口径边界（刻意保守）
--------------------
- insert/delete 单独的数字不算：ASR 粘连、标点合并、删语气词都会造成，
  不是「把 13 改成 3」这种语义反转。宁可漏报也不误报。
- 中文数字/阿拉伯数字/单位换算的等价性由 core.numeric 统一处理，
  「500级 → 五百级」不会命中。
"""
from __future__ import annotations

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field

from core.numeric import normalize_numeric_tokens
from core.transcript_clean import to_simplified

# ---------------------------------------------------------------- 归一化

_KEEP = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]")


def _norm(text: str) -> str:
    """繁转简 + 去标点 + 小写。纠错层会做繁转简，不归一化会全量误报。"""
    simp, _ = to_simplified(text or "")
    return _KEEP.sub("", simp.lower())


# ---------------------------------------------------------------- 判据一：覆盖率

FABRICATE_COVERAGE = 0.72   # 低于此值且缺失字够多 → 判编造
FABRICATE_MISSING = 15      # 缺失字符总量下限（短文本防噪）


def char_coverage(raw: str, out: str) -> tuple[float, Counter]:
    """输出文本里有多少字能在原文的多重集中找到。

    返回 (覆盖率, 缺失字符计数)。覆盖率越低越像编造。
    """
    a, b = _norm(raw), _norm(out)
    if not b:
        return 1.0, Counter()
    pool = Counter(a)
    miss: Counter = Counter()
    for ch in b:
        if pool[ch] > 0:
            pool[ch] -= 1
        else:
            miss[ch] += 1
    covered = len(b) - sum(miss.values())
    return covered / len(b), miss


def fabricated(raw: str, out: str, *,
               threshold: float = FABRICATE_COVERAGE,
               min_missing: int = FABRICATE_MISSING) -> str:
    """返回编造判据文案，空串 = 未命中。"""
    cov, miss = char_coverage(raw, out)
    if cov >= threshold:
        return ""
    total = sum(miss.values())
    if total < min_missing:
        return ""
    sample = "".join(list(miss)[:12])
    return (f"疑似编造：输出仅 {cov * 100:.0f}% 的字来自原文，"
            f"另有 {total} 字原文没有（如「{sample}」）")


# ---------------------------------------------------------------- 判据二：数字改写

_CJK_NUM = "零〇一二两三四五六七八九十百千万亿"
_QUANT = (
    "个|只|条|张|次|回|步|款|件|年|月|日|天|秒|分钟|小时|人|位|名|种|类|项|"
    "倍|成|块|元|级|岁|米|厘米|斤|杯|瓶|台|辆|架|套|页|章|集|期|轮|场|局|班|门|课|"
    "题|字|排|层|栋|座|根|支|片|粒|颗|棵|株|头|匹|艘|组|面|份|档|季|版|口|针|"
    "招|篇|首|册|道|味|服"
)
_NUM_SPAN = re.compile(
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?\s*(?:亿|万|千|[wWkK])?"
    r"|\d+(?:\.\d+)?\s*(?:亿|万|千|[wWkK])?"
    rf"|[{_CJK_NUM}]{{2,8}}"
    rf"|[{_CJK_NUM}](?={_QUANT})"
)
# 紧邻字母/下划线 → 型号的一部分（B6600、N95、H264、V100），不是数量
_MODEL_L = re.compile(r"[A-Za-z_\-]$")
_MODEL_R = re.compile(r"^[A-Za-z_\-]")


# 单字中文数字 + 量词才是数量，但下面这些是**副词性固定搭配**，
# 量词只是巧合（「进一步」的「步」、"统一"的"一"），不是数量。
# 不排除的话「进一步」会被当成数值 1，纠错删掉它就误报成「数字被改写」
# （实测 639 条里 372 条是这一处误报）。
_NON_NUMERAL = {
    "进一步", "一步步", "统一", "同一", "唯一", "专一",
    "单一", "万一", "不一", "逐一", "一一", "一切", "一起", "一直", "一定",
    "一般", "一些", "一样", "一边", "一面", "一旦", "一同", "一向", "一度",
    "一番", "一阵", "一时", "一并", "一概", "一律", "一线", "一头", "一味",
    "二话", "两者", "两边", "两旁", "两侧",
}


def numeric_sequence(text: str, *, skip_model: bool = True) -> list[tuple[str, int]]:
    """按出现顺序返回 (归一化数字, 起始下标)。

    单字中文数字（三/十/两）必须连它后面的量词一起归一化：
    孤立的「三」不是数量（「一起」），「三个」「十分钟」才是。
    所以匹配到单字后，把紧随的量词并入片段再交给 core.numeric 判值。
    """
    seq: list[tuple[str, int]] = []
    src = text or ""
    for m in _NUM_SPAN.finditer(src):
        if skip_model:
            left = src[max(0, m.start() - 1):m.start()]
            # 型号后缀必须**紧邻无空格**：B6600M / H264 / 1920x1080 是型号或
            # 尺寸写法，而「1920 x 1080」中间有空格，那是两个独立的量。
            # _NUM_SPAN 会把尾随空格一起匹配进来，于是 m.end() 落在空格之后，
            # 紧接着的 'x' 就被误当成型号后缀，整条 1920 被丢弃——
            # 实测「分辨率 1920 x 1080」只抽到 1080，进而把 1920 判成
            # 「原文数值在纠错稿中消失」。所以右侧必须先去掉尾随空白再判。
            tail_right = src[m.start() + len(m.group(0).rstrip()):
                             m.start() + len(m.group(0).rstrip()) + 1]
            if _MODEL_L.search(left) or _MODEL_R.search(tail_right):
                continue
        span = m.group(0)
        # 单字中文数字：补上量词，否则 core.numeric 会因「无量词」判成非数量
        if len(span) == 1 and span in _CJK_NUM:
            # 副词性固定搭配不算数量（「进一步」的「一步」不是 1 步）
            window = src[max(0, m.start() - 1):m.end() + 2]
            if any(word in window for word in _NON_NUMERAL):
                continue
            tail = src[m.end():m.end() + 2]
            for quant in ("分钟", "小时", "厘米"):
                if tail.startswith(quant):
                    span += quant
                    break
            else:
                if tail and re.match(_QUANT, tail[0]):
                    span += tail[0]
        vals = list(normalize_numeric_tokens(span))
        if vals:
            seq.append((vals[0], m.start()))
    return seq


# 只有「小块」里的数字变化才算位置改写。
#
# 理由：块越小，原文与输出的对应越接近 1:1，块内的数字才真的是「同一个
# 位置的数被换掉」。块一大（几百字），里面几十个数字根本不是一一对应，
# 对比两份数字列表得出的「值变了」没有位置意义——实测 231 个命中块里
# 有 80 个超过 300 字，全是这种伪对应（一个块里 40 个数字，任何一个不同
# 就报「被改写」）。超过这个长度只记进 advisory 供复核，不拒绝。
REWRITE_MAX_SPAN = 60


@dataclass
class NumberRewrite:
    """一处数字改写：原文值 → 纠错值，附原文上下文。"""

    before: list[str]
    after: list[str]
    context: str
    span: int = 0            # 变更块长度（字），越小越可信

    def describe(self) -> str:
        return f"{'/'.join(self.before) or '无'}→{'/'.join(self.after) or '无'}"


# 单次字符级 difflib 的长度上限。
#
# difflib 最坏复杂度是 O(n·m)。实测 12000 字的高度重复文本（ASR 退化条目
# 的典型形态，同一句话重复几百遍）要 32 秒——守护每轮要检查上百条，
# 这会直接把流水线拖死。开启 autojunk 能变快但会把大量重复字判成垃圾，
# 对「重复内容到底改没改」丧失判断力（实测 opcodes 从 601 掉到 2）。
#
# 折中方案：超过阈值就先按**句子**对齐（句子数远小于字符数），
# 再在配对的句子块内做字符级对齐。精度基本不变，复杂度降两个量级。
MAX_DIRECT_CHARS = 6000

# 连续插入块的长度门槛（归一化字数，只算汉字/字母/数字）。
#
# 正常纠错不会凭空插进这么长的连续内容：改错字是一对一替换，
# 拆句是加标点（归一化后被滤掉），补主语是两三个字。
# 20 个字已经是完整的一个短句，只有模型"自由发挥"才会出现。
INJECT_MIN_CHARS = 20

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")


def _cmp(text: str) -> str:
    """对齐专用的比较文本：**只做繁转简**，长度与原文严格相同。

    必须在对齐前转简，否则整条判据都是错的：原文是繁体、纠错稿是简体时，
    difflib 逐字都对不上，会把整段对齐成「删除 + 插入」。实测 2184 条里
    因此冒出 300～722 字的假插入块，数字改写也会被切得七零八落
    （2026-12-05 定位）。

    这里不做去标点/小写，是因为要把下标原样用于回切原文；
    长度不变是前提，已用 800 段真实文本验证过。
    """
    return to_simplified(text or "")[0]


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按句末标点切分，返回每句在原文中的 [start, end) 区间。"""
    spans: list[tuple[int, int]] = []
    pos = 0
    for part in _SENT_SPLIT.split(text):
        if part:
            spans.append((pos, pos + len(part)))
            pos += len(part)
    if not spans and text:
        spans.append((0, len(text)))
    return spans


def _aligned_blocks(raw: str, out: str) -> list[tuple[int, int, int, int]]:
    """返回变更块（已合并相邻块），长文本走「句子对齐 + 块内字符对齐」。

    返回值语义：(raw_start, raw_end, out_start, out_end)
    """
    a, b = _cmp(raw), _cmp(out)
    if max(len(a), len(b)) <= MAX_DIRECT_CHARS:
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        return _merge_blocks(sm.get_opcodes(), 0, 0)

    raw_spans = _sentence_spans(a)
    out_spans = _sentence_spans(b)
    sm = difflib.SequenceMatcher(
        None,
        [a[s:e] for s, e in raw_spans],
        [b[s:e] for s, e in out_spans],
        autojunk=False,
    )
    blocks: list[tuple[int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        rs = raw_spans[i1][0] if i1 < len(raw_spans) else len(raw)
        re_ = raw_spans[i2 - 1][1] if i2 > i1 else rs
        os_ = out_spans[j1][0] if j1 < len(out_spans) else len(out)
        oe = out_spans[j2 - 1][1] if j2 > j1 else os_
        blocks.append((rs, re_, os_, oe))
    return blocks


def _merge_blocks(opcodes, r_off: int, o_off: int) -> list[tuple[int, int, int, int]]:
    """把中间没有 equal 隔开的变更块合并成单个。

    difflib 对「13 → 三」这类一对一替换，常拆成
    `delete('13') + insert('三')`。分开看会漏掉最典型的数字漂移，
    所以先合并再判。
    """
    merged: list[tuple[int, int, int, int]] = []
    buf: tuple[int, int, int, int] | None = None
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            if buf:
                merged.append(buf)
                buf = None
            continue
        if buf is None:
            buf = (i1 + r_off, i2 + r_off, j1 + o_off, j2 + o_off)
        else:
            buf = (buf[0], i2 + r_off, buf[2], j2 + o_off)
    if buf:
        merged.append(buf)
    return merged


# 判定「同一次插入」时允许跨越的最长 equal 间隔。
# difflib 会把一次 150 字的插入切成几段：中间偶尔有一两个字和原文巧合
# 相同，就被切出 equal。间隔超过这个长度就认为是两次独立插入。
INSERT_GAP = 8


def commented(out: str) -> str:
    """模型把自己的判断当"编者按"写进了正文。返回判据文案，空串 = 干净。

    这是最脏的一种污染：正文里冒出「（注：应为背侧中缝）」这种话，
    读者根本分不清哪句是说话人说的、哪句是模型的旁白。
    它不是"改错字改坏了"，而是**模型没在转写、改在写批注**。

    实测 3356 条里 20 条命中（0.6%），逐条核对全是真泄漏，
    精确度 100% —— 这些词在真实口播里几乎不会出现，
    所以可以直接当阻断判据用（不像插入判据那样有歧义）。
    """
    m = _COMMENTARY.search(out or "")
    if not m:
        return ""
    start = max(0, m.start() - 24)
    snippet = (out or "")[start:m.start() + 32].replace("\n", " ")
    return f"正文混入模型批注（「{m.group(0)}」…{snippet}…）"


# 这批词在真实口播里几乎不会出现，一出现就是模型的旁白。
# 刻意不收「当作」「说明」「可能」「记为」这类正常词——
# 实测「当作」在 16 条正常正文里出现（"把 AI 当作辅助"），纯噪音。
_COMMENTARY = re.compile(
    r"[（(]\s*注[：:]"            # （注：…）
    r"|原文此处|此处应为|此处保留|此处存疑|此处暂按"
    r"|疑似\s*ASR|ASR\s*误识|被听错|听成了?[\"“]"     # 听成"…"
    r"|故修正为|据语境应为|结合上下文语境|按硬性要求"
)


def _insert_spans(raw: str, out: str) -> list[tuple[int, int]]:
    """返回 out 里「原文完全没有对应」的连续区间（out 的字符下标）。

    只认 difflib 的纯 `insert` 操作码——这是「插入」最本体的定义：
    左右都是原文里的内容，中间凭空多出一段。
    整篇改写会被对齐成 `replace`，不会混进来。

    （注意与 `_merge_blocks` 的方向相反：那边为了抓 13→三 要把
    delete+insert 合并，这边为了抓插入必须保持 insert 的纯粹。）
    """
    spans: list[tuple[int, int]] = []

    def push(j1: int, j2: int) -> None:
        if spans and j1 - spans[-1][1] <= INSERT_GAP:
            spans[-1] = (spans[-1][0], j2)
        else:
            spans.append((j1, j2))

    if max(len(raw), len(out)) <= MAX_DIRECT_CHARS:
        sm = difflib.SequenceMatcher(None, _cmp(raw), _cmp(out), autojunk=False)
        for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
            if tag == "insert":
                push(j1, j2)
        return spans

    a, b = _cmp(raw), _cmp(out)
    raw_spans = _sentence_spans(a)
    out_spans = _sentence_spans(b)
    sm = difflib.SequenceMatcher(
        None,
        [a[s:e] for s, e in raw_spans],
        [b[s:e] for s, e in out_spans],
        autojunk=False,
    )
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag != "insert" or j2 <= j1:
            continue
        start = out_spans[j1][0]
        end = out_spans[j2 - 1][1]
        push(start, end)
    return spans


def injected_runs(raw: str, out: str, *,
                  min_chars: int = INJECT_MIN_CHARS) -> list[tuple[str, str]]:
    """返回「凭空的连续插入块」：原文这里没有对应，输出却塞进一整句。

    为什么还要第三条判据
    --------------------
    覆盖率和长度比都是**比例**判据，长文本会把它们稀释到失效：
    往 11500 字的转录里注入 150 字（整整一句编造），覆盖率仍有 98.7%、
    长度比 1.013，前两道闸门全部放过（2026-12-05 实测复现）。

    这里改用**绝对长度**，比例判据稀释不了它：
    正常纠错是在原地改字，从不凭空插进 20 个连续汉字；
    会这么干的只有模型的自由发挥（补一段"更完整"的说明、加一句总结）。

    与既有判据的分工
    ----------------
    · 覆盖率：管「整篇被换掉」（大段编造）
    · 数字改写：管「局部值被换」（13→3）
    · 本判据：管「局部整句被塞进来」（长文本里的编造）

    判定走 `_insert_spans` 的纯 insert 区间，配合「该段在原文里整段
    不存在」的过滤：字是从原文搬来的（重复、挪位）不算编造。

    返回 [(插入内容(已归一化), 上下文)]，空列表 = 未命中。
    """
    hits: list[tuple[str, str]] = []
    raw_n = _norm(raw or "")
    text = out or ""
    for j1, j2 in _insert_spans(raw or "", text):
        inserted = _norm(text[j1:j2])
        if len(inserted) < min_chars:
            continue
        if inserted in raw_n:
            continue
        context = text[max(0, j1 - 12):j2 + 12].replace("\n", " ")
        hits.append((inserted, re.sub(r"\s+", " ", context)))
    return hits


# 汉字：判断「两个数字 token 之间是不是纯格式分隔」用（见 _concat_of_out）。
CJK = re.compile(r"[\u4e00-\u9fff]")


def _expand_numeric_boundary(text: str, start: int, end: int) -> tuple[int, int]:
    """把区间扩到完整数字 token 的边界，不让块切在数字中间。

    为什么必须扩（2026-12-05 实锤）
    ------------------------------
    difflib 的对齐点可以落在数字内部。实测 douyin:7603428185996315944：

        原文块 = '0'（前一个字符是 '2'，后一个是 '年'）
        纠错块 = '4 '（前一个字符是 '2'，后一个是 '年'）

    真实改动是「2020年 → 2024年」（年份被换），但块里只剩碎片 '0'→'4'，
    于是数字判据报出「0→4」这种谁都看不懂的原因；更糟的是碎片组合
    随机，同一处改动可能被判定成任意一对数字。

    扩到整 token 之后，取值变成 2020→2024，原因可读、结论可信。
    只扩 ASCII 数字：中文数字（一/二/三）在正文里到处都是，左扩会把
    「第一个」这类也吞进来，反而制造新噪音。小数点算数字内部字符——
    否则 12.5 会被切成 '5' 与 '50'，12.5 与 12.50 的等价性直接丢掉。
    """
    def inside(pos: int) -> bool:
        """pos 处是否是数字内部字符（含小数点）。"""
        if not (0 <= pos < len(text)):
            return False
        ch = text[pos]
        if ch.isdigit():
            return True
        return (ch == "." and 0 < pos < len(text) - 1
                and text[pos - 1].isdigit() and text[pos + 1].isdigit())

    while inside(start - 1):
        start -= 1
    while inside(end):
        end += 1
    return start, end


def numeric_rewrites(raw: str, out: str, *, ctx: int = 16,
                     skip_model: bool = True) -> list[NumberRewrite]:
    """只报「同一位置的数字值被换掉」，不含写法变化与切分差异。

    实现要点（2026-12-05 三次迭代后的最终方案）
    ------------------------------------------
    1. **先在字符层对齐**，再合并相邻变更块（中间无 equal 隔开）。
       不能独立对齐数字序列：序列对错位极敏感——原文多一个「1」会让
       后续全部错位，凭空造出大量 replace（实测 391 条误报）。
       超长文本改走「句子对齐 + 块内字符对齐」，见 _aligned_blocks。
    2. **只认「变更块本身含数字」**。纯标点变更（,→，）不参与，
       否则它上下文里的数字会被误算成"被改写"。
    3. 块内数字（带少量尾随上下文补量词）归一化后不等 → 命中。
    4. 排除型号数字（B6600/N95/H264 紧邻字母）。
    """
    src_text, out_text = raw or "", out or ""
    hits: list[NumberRewrite] = []
    for i1, i2, j1, j2 in _aligned_blocks(src_text, out_text):
        src_seg = src_text[i1:i2]
        dst_seg = out_text[j1:j2]
        # 变更块本身必须含数字（阿拉伯或中文），否则是纯标点/错字变更
        if not _NUM_SPAN.search(src_seg) and not _NUM_SPAN.search(dst_seg):
            continue
        # 带上紧随其后的量词，让「三」→「三个」这类整体参与归一化；
        # 再把区间扩到完整数字 token，避免块切在数字中间只留下碎片
        s_start, s_end = _expand_numeric_boundary(
            src_text, i1, min(len(src_text), i2 + 2))
        d_start, d_end = _expand_numeric_boundary(
            out_text, j1, min(len(out_text), j2 + 2))
        a = _block_numbers(src_text[s_start:s_end], skip_model)
        b = _block_numbers(out_text[d_start:d_end], skip_model)
        if _same_numbers(a, b):
            continue
        # 逐值核对，而不是整块比对列表：
        # 块长不等时，按列表整体比较会把「新增的东西」误当成「被换掉的值」。
        # 实测 douyin:7699768579017394873 原文「15秒转场衔接」在纠错稿里
        # 原样还在，只因模型在前面加了「第三个：」多了个 3，就被判成
        # 15→3/15 的「值改写」——原值没丢，凭什么拒绝？
        # 只有「某值消失 且 同时冒出别的值」才是语义反转。
        lost = Counter(a) - Counter(b)
        added = Counter(b) - Counter(a)
        if not lost and not added:
            continue
        context = src_text[max(0, i1 - ctx):i2 + ctx].replace("\n", " ")
        hits.append(NumberRewrite(
            [v for v, n in lost.items() for _ in range(n)],
            [v for v, n in added.items() for _ in range(n)],
            re.sub(r"\s+", " ", context),
            span=max(i2 - i1, j2 - j1),
        ))
    return hits


# 多位数「全篇消失」判据的最小数字位数。
#
# 为什么至少要 2 位：单位数（1/2/3）几乎全是「一个/两个/三个」这类量词，
# 在正文里密集出现，任何计数差异都是噪音，实测会把单条长文本刷出 20 处
# 假命中（1→3、1→2…），完全不可用。
VANISH_MIN_DIGITS = 2


def _digit_count(value: str) -> int:
    return sum(ch.isdigit() for ch in value)


def _concat_of_out(value: str, seq: list[tuple[str, int]],
                   out_text: str) -> bool:
    """value 是否只是输出里相邻数字 token 的拼接（写法拆分，非值改写）。

    只对「1920*1080 → 1920 x 1080」这类**中间不含汉字**的间隔放行。
    早期版本只比 token 序列，结果「第一个…第三个」的 1、3 被拼成 13，
    把真正的 13→3 漂移洗白了——间隔里只要出现汉字就必须拒绝豁免。
    """
    if not value.isdigit():
        return False
    items = [(t, p) for t, p in seq if t.isdigit()]
    n = len(value)
    for i in range(len(items)):
        acc, prev_end = "", None
        for j in range(i, min(len(items), i + 6)):
            token, pos = items[j]
            if prev_end is not None and CJK.search(out_text[prev_end:pos]):
                break
            acc += token
            prev_end = pos + len(token)
            if len(acc) >= n:
                if acc == value:
                    return True
                break
    return False


def vanished_values(raw: str, out: str, *,
                    min_digits: int = VANISH_MIN_DIGITS) -> list[str]:
    """原文里有、纠错稿里**整篇都不存在**的多位数值。返回消失的值（升序）。

    为什么需要这条判据（2026-12-05 实锤漏洞）
    ----------------------------------------
    原有的「块内值改写」判据只能在块足够小时定位，而块一旦变大就降级为
    advisory。实测 douyin:7575654876982545707（6912 字）里，原文
    「一共 13 个案例」被改成「一共三个案例」——语义完全反转，却因为整篇
    被合并成一个块而溜过闸门。

    这条判据完全不依赖对齐：只要「某个多位数值原文有、输出全篇没有」，
    就说明模型把这个数吞了或换成了别的数。位置无关，所以稀释不了、
    也不会被 difflib 的贪心对齐带偏。

    精度依据（2026-12-05 全库 2121 组实测）
    --------------------------------------
    命中 90 条 = 4.24%；逐条抽验 6/6 都是真实丢失
    （「300兆」「每天送100积分」「测试账号123456」「跑10遍」被整段删掉）。
    同时用 _concat_of_out 豁免写法拆分，实测豁免 35 处。

    只在「值彻底消失」时报告：若值仍在文中别处出现，说明是搬位置/重写，
    不是丢内容，交给块内判据处理。

    **两侧严格度不对称，而且必须这样**
    ----------------------------------
    型号/品牌里的数字（11Labs→ElevenLabs、V41→V4.1、USB302→USB3.2、
    SPC10、T32、i24、F72.0）是 ASR 写错、纠错时**本来就该修**的东西。
    把它们算成「原文有、输出没有」等于惩罚正确行为：实测 18 条命中里
    有 12 条是这一类。

    区分依据很干脆：真数量紧邻汉字（跑10遍、300兆、13个案例），
    假数字紧邻拉丁字母。所以：
      · 原文侧严格（skip_model=True）：字母贴着的数字不算「本该存在的量」；
      · 输出侧宽松（skip_model=False）：只要输出里还能抽出这个值就算在，
        避免「弯2.2（汉字前缀，原文侧被保留）→ Wan2.2（字母前缀，
        输出侧被排除）」这种**同一侧口径不同造成的假消失**。

    一句话：**严进宽出**——只在「清清楚楚是个数量、而且真的没了」时才报。
    """
    seq_out = numeric_sequence(out or "", skip_model=False)
    out_values = {v for v, _ in seq_out}
    lost: list[str] = []
    for value in {v for v, _ in numeric_sequence(raw or "", skip_model=True)}:
        if _digit_count(value) < min_digits or value in out_values:
            continue
        if _concat_of_out(value, seq_out, out or ""):
            continue
        lost.append(value)
    return sorted(lost)


def _block_numbers(segment: str, skip_model: bool) -> list[str]:
    """抽一段文本里的归一化数字（按出现顺序）。"""
    return [v for v, _pos in numeric_sequence(segment, skip_model=skip_model)]


def _same_numbers(a: list[str], b: list[str]) -> bool:
    """两段数字是否等价：拼接相同即放过（456 vs 4,5,6 的切分差异）。"""
    return "".join(a) == "".join(b)


# ---------------------------------------------------------------- 汇总

_LIMIT = 3   # 原因里最多列几处明细


@dataclass
class DriftReport:
    """一次纠错的漂移体检结果。

    `blocking` 与 `advisory` 分层，因为两类证据的置信度差很多：

    · **blocking（拒绝）**：编造（字大量来自原文之外）、数字「值→值」
      改写（13→3 这种语义反转）。这两类一出现，纠错结果就不可信，
      必须退回原文。
    · **advisory（仅记录）**：数字只有删除或只有新增。这类多由 ASR
      粘连、标点合并、切分差异造成（「进一步」的量词、B6600 型号），
      误报率高，不拒绝，只写进 polish_note 供人工复核时对照。
    """

    ok: bool = True
    flags: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)
    advisory: list[str] = field(default_factory=list)
    rewrites: list[NumberRewrite] = field(default_factory=list)
    coverage: float = 1.0

    def summary(self) -> str:
        """给拒单原因用（只含 blocking）。"""
        return "；".join(self.blocking)

    def note(self) -> str:
        """给 polish_note 用（blocking + advisory 全记）。"""
        return "；".join(self.blocking + self.advisory)


def audit(raw: str, out: str) -> DriftReport:
    """对一次纠错做完整漂移体检。

    ok=False 表示存在 blocking 级问题，调用方应退回原文。
    """
    report = DriftReport()
    cov, _ = char_coverage(raw, out)
    report.coverage = cov

    fab = fabricated(raw, out)
    if fab:
        report.blocking.append(fab)

    # 模型写批注：零歧义，直接拒绝（实测 20/20 全真）
    leak = commented(out)
    if leak:
        report.blocking.append(leak)

    # 长文本里的局部插入：**只记不拒**。
    # 覆盖率和长度比是比例判据，150 字注入 11500 字里稀释到失效，
    # 所以需要这条绝对长度判据兜住「长文本局部编造」。
    # 但 difflib 的 insert 操作码不是可靠证据：贪心对齐会把真实内容
    # 也切成 insert（实测 2184 条命中 12.6%，核对后多数是原文就有的
    # 内容，例如原文"Indication"、纠错稿"Indications" 就足以让整段
    # 被切成插入）。所以降级为 advisory，写进 polish_note 供复核。
    runs = injected_runs(raw, out)
    if runs:
        sample = max(runs, key=lambda r: len(r[0]))[0]
        longest = max(len(_norm(r[0])) for r in runs)
        report.advisory.append(
            f"疑似插入原文没有的内容 {len(runs)} 处"
            f"（最长 {longest} 字，如「{sample[:24]}」）"
        )

    # 多位数值「全篇消失」：位置无关，所以长文本稀释不了、对齐错位也带不偏。
    # 这是补上「块太大被降级」那个缺口的关键判据（13→三 就是这么溜过去的）。
    vanished = vanished_values(raw, out)
    if vanished:
        sample = "、".join(vanished[:_LIMIT])
        report.blocking.append(
            f"原文数值在纠错稿中消失 {len(vanished)} 个（{sample}）"
        )

    rewrites = numeric_rewrites(raw, out)
    if rewrites:
        report.rewrites = rewrites
        # 分层：小块里的值→值 才算改写（位置能一一对应）；
        # 大块里的数字对比不可信，降为 advisory
        # 纯删除/新增（ASR 粘连、切分差异）也只记不问
        value_changes = [r for r in rewrites
                         if r.before and r.after and r.span <= REWRITE_MAX_SPAN]
        if value_changes:
            detail = "；".join(r.describe() for r in value_changes[:_LIMIT])
            report.blocking.append(
                f"数字被改写 {len(value_changes)} 处（{detail}）"
            )
        others = len(rewrites) - len(value_changes)
        if others:
            coarse = sum(1 for r in rewrites
                         if r.before and r.after and r.span > REWRITE_MAX_SPAN)
            why = "多为粘连/切分或跨大段对齐" if coarse else "多为粘连/切分"
            report.advisory.append(f"数字疑似增删 {others} 处（{why}，供复核）")

    report.flags = report.blocking + report.advisory
    report.ok = not report.blocking
    return report


if __name__ == "__main__":  # 手工自检
    # (原文, 纠错, 期望「数字改写」命中, 期望「编造」命中)
    cases = [
        ("一共13个案例，三个维度", "一共三个案例，三个维度", True, False),   # 13→3 语义反转
        ("13 个案例", "三个案例", True, False),
        ("500 级", "五百级", False, False),                              # 同值不同写法
        ("主板是B6600M", "主板是B660M", False, False),                    # 型号数字，放过
        ("从456开始", "从4、5、6开始", False, False),                     # 切分差异
        ("十分钟后", "10 分钟后", False, False),                          # 时长写法
        # 已知边界：往数字里插小数点（2511→2.511）对齐后落在 equal 块内，
        # 当前不报。这类改动极罕见，按「宁可漏报不误报」的口径放过。
        ("它是 2511 模型", "它是 2.511 模型", False, False),
        ("这是一段正常的中文口播内容", "这是一段正常的中文口播内容。", False, False),
        ("业务业务业务业务", "今天咱们聊聊图生视频的完整流程", False, True),      # 编造（无数字）
        ("在评论中请不吝点赞订阅转发打赏", "有啦齐耶耶音彩中塑料乾对词只会更辣瓜", False, True),
    ]
    fails = 0
    print("数字改写 + 编造 双判据：")
    for raw, out, want_rw, want_fab in cases:
        rw = bool(numeric_rewrites(raw, out))
        fab = bool(fabricated(raw, out))
        ok = rw == want_rw and fab == want_fab
        fails += 0 if ok else 1
        print(f"  {'OK ' if ok else 'FAIL'} {raw[:14]!r}→{out[:14]!r} "
              f"改写={rw}(期望{want_rw}) 编造={fab}(期望{want_fab})")
    print(f"\n{len(cases) - fails}/{len(cases)} 通过")
