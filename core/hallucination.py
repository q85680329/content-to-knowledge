"""Whisper 幻觉检测：标记而不删除。

背景（来自 B 站 BV16mpb6VEzr 的实测 + 我们自己音乐类收藏的规模）
----------------------------------------------------------------
Whisper 在纯音乐、长静音、极弱的背景声上会凭空编出流畅的中文，典型如
「请不吝点赞订阅转发打赏支持明镜与点点栏目」——同一段音乐跑四次出四种结果，
黑名单挡不住（换一种说法它又编）。所以只认破绽，不认内容：

1. 单字连续重复 ≥20 次（正常说话不会把一个字连说二十遍）
1b. 短语循环重复 ≥6 次（ASR 卡带，见下）
2. 同一句话紧挨着重复 ≥3 次（真人的最终规则：连说三遍才判幻觉）
3. 一段占满 ≥20 秒且含字（whisper 的段通常几秒，整段 20 秒不换气很反常）
4. 置信度异常低：整段 avg_logprob < -1.0（模型自己都心虚）
5. 已知幻觉句黑名单（作为快捷通道，命中即标）

1b 是 R30（2026-12-06）补的：18-影视与读书卷里有一条抗战回顾视频，
转录把「的传统中央」无标点连说 26 次，单字规则抓不到（不是同一个字），
同句规则也抓不到（没有标点、整句不相等），于是 halluc_status=clean
混进了主卷。短语循环是无标点 ASR 退化最常见的形态，必须单独认。

判定输出三态：clean / suspect / ''（未检）。标记不删除，
suspect 的进人工确认清单，由人决定留不留。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# Whisper 中文幻觉的高频句式（社区广泛报告的），命中直接标。
# 存小写：匹配时对转录统一 lower，避免 Amara/amara 这类大小写变体漏网。
KNOWN_PHRASES = tuple(
    phrase.lower()
    for phrase in (
        "请不吝点赞订阅转发打赏支持明镜与点点栏目",
        "明镜与点点栏目",
        "字幕由amtgroup提供",
        "字幕由plonklabs制作",
        "字幕由电视猫提供",
        "字幕由电视猫网站提供",
        "更多字幕视频请关注电视猫网站",
        "字幕由amara.org社区提供",
        "字幕由amara.org提供",
        "subtitles by the amara.org community",
        "字幕由esubsubs制作",
        "请订阅频道并按铃铛",
        "感谢观看别忘了点赞订阅",
        "谢谢收看明镜与点点",
        "字幕由opusteam制作",
        # 明报片头字幕被 whisper 认作正文（2026-12-04 实测 16 条不同视频
        # 转出同一句，重复检测时才暴露）。存小写。
        "ming pao canada",
    )
)

# 句式级规则：黑名单挡不住变体，但这些模板的「字幕组尾巴/求三连」结构
# 在纯音乐/静音段出现时几乎必是幻觉。命中同样只标不删，进人工清单。
SUSPICIOUS_PATTERNS = (
    # 字幕由 XXX 提供/制作（X 为短 token）——正常口播极少念字幕组名单
    (re.compile(r"字幕由[\w\s\.]{2,20}(?:提供|制作)"), "疑似字幕组幻觉句式「字幕由…提供/制作」"),
    # 请(不吝/记得)…支持 XX 栏目 —— 明镜与点点的变体模板
    (re.compile(r"请(?:不吝|记得|别忘).{0,12}(?:点赞|订阅|打赏).{0,15}栏目"), "疑似「求三连」幻觉句式"),
    # 英文 Amara 社区尾巴
    (re.compile(r"subtitles? (?:by|and translation by).{0,40}amara", re.I), "疑似 Amara 幻觉句式"),
)

# 阈值（都可调，存 note 时带上，人工复核时知道为什么被标）
CHAR_REPEAT_N = 20        # 单字连续重复次数
SENT_REPEAT_N = 3         # 同句紧邻重复次数
PHRASE_REPEAT_N = 6       # 短语循环重复次数（ASR 卡带，R30）
PHRASE_MIN_LEN = 2        # 短语最短字数（单字交给 CHAR_REPEAT_N）
PHRASE_MAX_LEN = 12       # 短语最长字数
LONG_SEG_SECONDS = 20     # 单段时长上限
LOW_LOGPROB = -1.0        # avg_logprob 下限
SEGMENT_MIN_CHARS = 2     # 长段里至少要有几个字才算"含字"


@dataclass
class SegmentSignal:
    """转录时的段级信号：transcribe_batch 逐段喂进来。"""

    start: float
    end: float
    text: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0


@dataclass
class HallucResult:
    status: str                      # clean / suspect
    flags: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)   # 给人工看的片段

    @property
    def note(self) -> str:
        return json.dumps(
            {"flags": self.flags, "review": self.review[:6]},
            ensure_ascii=False,
        )


def _normalize_sentence(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum())


def _sentences(text: str) -> list[str]:
    parts = re.split(r"[。！？；!?;\n]+", text)
    return [p.strip() for p in parts if p.strip()]


def _phrase_loops(text: str, min_count: int = PHRASE_REPEAT_N):
    """找出「同一短语无间隔连说 N 次」的循环段，yield (短语, 次数, 起, 止)。

    性能：先比首字 `text[i] == text[i+p]`，中文文本里这一步就能滤掉绝大多数
    (i, p) 组合，只有真循环才做切片比较；单条 1 万字转录是毫秒级。
    单字型（len(set(unit))<2）跳过，交给 CHAR_REPEAT_N 规则，避免重复标注。
    """
    n = len(text)
    i = 0
    while i + PHRASE_MIN_LEN * min_count <= n:
        hit = None
        for p in range(PHRASE_MIN_LEN, PHRASE_MAX_LEN + 1):
            if i + 2 * p > n:
                break
            if text[i] != text[i + p]:
                continue
            unit = text[i:i + p]
            if text[i + p:i + 2 * p] != unit:
                continue
            if len(set(unit)) < 2:
                continue
            count = 2
            while i + (count + 1) * p <= n \
                    and text[i + count * p:i + (count + 1) * p] == unit:
                count += 1
            if count >= min_count and (
                hit is None or count > hit[1] or (count == hit[1] and p < hit[2])
            ):
                hit = (unit, count, p)
        if hit:
            unit, count, p = hit
            yield unit, count, i, i + count * p
            i += count * p
        else:
            i += 1


# 纠错数字漂移检测：LLM 编造最爱动数字（改价格、改参数、加数据）。
# 对比纠错前后的数字多重集合，丢失/新增超阈值就标 suspect（不拒绝——
# 可能只是格式化，由人工复核）。
#
# 口径（2026-12-04 修正）：早期版本只比对阿拉伯数字，于是把
# 「500级」→「五百级」、「13个案例」→「三个案例」、「4万多」→「四万多」
# 这类**同一个数的不同写法**全判成「丢失数字」，误报率极高。
# 现在统一走 core.numeric 的归一化口径，中文数字与阿拉伯数字、单位换算
# 都能对上，只有真正被改掉/丢掉的数字才会命中。
NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def numeric_drift(raw: str, out: str, *, lost_ratio: float = 0.2, min_hits: int = 3) -> str:
    """返回标注文案，空串 = 无漂移。原文数字少于 3 个不判（基数太小）。"""
    from core.numeric import numeric_diff

    lost, added, total = numeric_diff(raw, out)
    if total < min_hits:
        return ""
    flags = []
    if lost >= min_hits and lost / total > lost_ratio:
        flags.append(f"纠错丢失数字 {lost}/{total}")
    if added >= min_hits and added / total > lost_ratio:
        flags.append(f"纠错新增数字 {added} 个")
    return "；".join(flags)


# 「数字漂移」的标记前缀。R23 起这类**不再隔离**（见 drift_only_note）：
# 隔离卷的语义是「正文不可信」，而数字漂移是「正文可用、个别数字被纠错
# 调整过」，性质与忠实度待核同级 → 留主卷打提示即可。
DRIFT_PREFIX = "数字漂移："


SOFT_PREFIXES = ("数字漂移：", "采样一致性：", "采样不一致：")
# 确定性硬证据：不是模型投票，是能直接看出来的正文损坏。
HARD_MARKERS = (
    "连续重复", "连说", "命中已知幻觉句", "疑似「求三连」",
    "幻觉胡话", "逐字相同", "乱码", "卡带",
)


def drift_only_note(note: str) -> bool:
    """这个 suspect 标记**是否只由软标记构成**（数字漂移 + 模型采样投票）。

    halluc_note 两种格式（见 scripts/detect_hallucination._extract_flags）：
    - JSON：`{"flags": [...], "review": [...], "selfcheck": {...}}`
    - 纯文本：「单字 'x' 连续重复 30 次；命中已知幻觉句「…」」

    R23：只有「数字漂移」不隔离（正文可用，只是个别数字被纠错调整）。
    R31（2026-12-06）：用户发现 seq=3238「OpenMontage」分类正确、摘要
    faith=ok、keep=6，却进了 29-待复核。它的判据是「数字漂移 14/15 +
    selfcheck 采样 3/3 认为有编造」，而 selfcheck_note 自己写明那批是
    ASR 同音错字（「减成一个共识」=「剪成一个成片」、「显当过 GP」=
    「显存占用 GPU」）——模型把**转录错字**误判成了**编造**。

    所以隔离卷只认硬证据：卡带/单字重复/同句连说/命中已知幻觉句/
    与另一条逐字相同/乱码。采样投票是软信号，不足以把正文判成不可信。
    实测全库 21 条「数字漂移 + 采样投票」属这类误隔离。
    """
    raw = (note or "").strip()
    if not raw:
        return False
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False
        flags = [str(f) for f in (data.get("flags") or []) if f]
        # 不再因 selfcheck.status=='suspect' 直接返回 False：那是软投票。
    else:
        flags = [p.strip() for p in raw.replace("\n", "；").split("；") if p.strip()]
    if not flags:
        return False
    # 任一 flag 命中硬证据 → 仍隔离（宁可保守）
    if any(any(h in f for h in HARD_MARKERS) for f in flags):
        return False
    return all(f.startswith(SOFT_PREFIXES) for f in flags)


def detect_text(text: str) -> HallucResult:
    """纯文本检测：对已入库、没有段级信号的转录也适用。"""
    result = HallucResult(status="clean")

    # 1. 单字连续重复
    for match in re.finditer(r"(.)\1{%d,}" % (CHAR_REPEAT_N - 1), text):
        ch = match.group(1)
        result.flags.append(f"单字 {ch!r} 连续重复 {len(match.group(0))} 次")
        result.review.append(text[max(0, match.start() - 10): match.end() + 10])

    # 1b. 短语循环重复（无标点 ASR 卡带）：单字/同句两条规则都抓不到它。
    for phrase, count, start, end in _phrase_loops(text):
        result.flags.append(
            f"短语 {phrase!r} 连续重复 {count} 次（疑似 ASR 卡带，阈值 {PHRASE_REPEAT_N}）"
        )
        result.review.append(text[max(0, start - 12):min(len(text), end + 12)])

    # 2. 同句紧邻重复 ≥3 次（合并相邻相同句后数连续段）
    sents = [_normalize_sentence(s) for s in _sentences(text)]
    run = 1
    for prev, cur in zip(sents, sents[1:]):
        if cur and cur == prev:
            run += 1
            if run == SENT_REPEAT_N:
                result.flags.append(f"同一句连说 {run} 次（阈值 {SENT_REPEAT_N}）")
                result.review.append(cur[:60])
        else:
            run = 1

    # 3. 黑名单（转录统一小写匹配，防大小写变体漏网）
    low = text.lower()
    for phrase in KNOWN_PHRASES:
        if phrase in low:
            result.flags.append(f"命中已知幻觉句「{phrase[:20]}…」")
            result.review.append(phrase)

    # 3b. 句式级规则（黑名单挡不住的变体模板）
    for pattern, label in SUSPICIOUS_PATTERNS:
        for match in pattern.finditer(text):
            result.flags.append(label)
            result.review.append(match.group(0)[:60])

    result.status = "suspect" if result.flags else "clean"
    return result


def detect_segments(segments, batched: bool = False) -> HallucResult:
    """段级检测：转录时调用，segments 是 faster_whisper 的 segment 迭代器
    或已收集的 SegmentSignal 列表（duck-typing：有 start/end/text/avg_logprob）。
    注意：要一次性消费完，调用方需同时自行拼接 text。

    batched=True 时（GPU 批量推理），段是固定 ~30s 的切块而非自然停顿，
    「单段占满 ≥20s」规则跳过——否则每条都误报。其余规则不受影响。
    """
    result = HallucResult(status="clean")
    segs = list(segments)
    full_text = "".join(s.text for s in segs)

    low_prob_run: list[str] = []
    for seg in segs:
        text = seg.text or ""
        duration = (seg.end or 0.0) - (seg.start or 0.0)

        # 3. 单段占满 ≥20 秒且含字（批量模式下跳过：切块长度是算法决定不是语流决定）
        if not batched and duration >= LONG_SEG_SECONDS and len(text.strip()) >= SEGMENT_MIN_CHARS:
            result.flags.append(
                f"单段 {duration:.0f}s 只产出 {len(text.strip())} 字（{seg.start:.0f}s 起）"
            )
            result.review.append(text[:60])

        # 4. 置信度异常低的段，连续出现才算（孤立的低分段常是正常的唱段）
        if getattr(seg, "avg_logprob", 0.0) is not None and seg.avg_logprob < LOW_LOGPROB:
            low_prob_run.append(f"{seg.start:.0f}s({seg.avg_logprob:.2f})")
        else:
            if len(low_prob_run) >= 3:
                result.flags.append(f"连续 {len(low_prob_run)} 段置信度异常低: {' '.join(low_prob_run[:4])}…")
            low_prob_run = []
    if len(low_prob_run) >= 3:
        result.flags.append(f"连续 {len(low_prob_run)} 段置信度异常低: {' '.join(low_prob_run[:4])}…")

    # 文本层规则同样跑一遍（黑名单、重复字、重复句）
    text_result = detect_text(full_text)
    result.flags.extend(text_result.flags)
    result.review.extend(text_result.review)

    result.status = "suspect" if result.flags else "clean"
    return result
