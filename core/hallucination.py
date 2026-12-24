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

# 归一化指纹：去掉空白与标点后再比对。
# 为什么必须这样做（2026-12-07 实测）：ASR 输出的是「请不吝点赞 订阅 转发
# 打赏支持明镜与点点栏目」——带空格；而黑名单存的是无空格整句，`phrase in
# text` 必然失败。同一批 58 条命中里 18 条因此停在 clean 混进卷里，其中 14
# 条正文只有这一句、摘要全靠标题编。句式正则 `.{0,15}` 也被空格撑爆。
_PUNCT_CHARS = (
    r"\s，。、,\.!！?？~～…\-—_·:：;；\"'“”‘’()（）\[\]【】《》〈〉"
    # 【R273 实测补】书名号《》——同一类缺陷的第二例：
    # 2026-12-07 补过一次引号（“明镜与点点”），R273 实测又碰到**书名号**变体：
    # ASR 把「明镜与点点栏目」转成「《明镜》与《点点》栏目」，
    # 而黑名单存的是无书名号版本 → compact 后整句不匹配 →
    # strip_boilerplate 对 3 条 core/keep 的 polished 正文**完全失效**
    # （实测 hits=0、剥离后一字未动），幻觉句就这么进了卷。
    # 教训：同一类缺陷会**换着符号再来**，字符集要能容纳各种包裹符。
)
_PUNCT_SPACE = re.compile(f"[{_PUNCT_CHARS}]")


def compact(text: str) -> str:
    """去掉空白标点并转小写，用于比对「连续口语串」形态的黑名单。"""
    return _PUNCT_SPACE.sub("", text or "").lower()


KNOWN_COMPACT = tuple(compact(p) for p in KNOWN_PHRASES)

# 剔除幻觉句后，剩余有效字占原文的比例低于此值 → 整条没有真内容。
# 0.10 的依据：实测 17 条"正文只有一句幻觉"的比例都在 0 附近，
# 而长文夹一句的（如国产单机盘点）在 0.96 以上，中间没有样本，阈值不敏感。
BOILERPLATE_ONLY_RATIO = 0.10


def _loose_pattern(phrase: str) -> re.Pattern:
    """把黑名单串编译成"字符之间允许夹空白标点"的正则（用于剔除）。

    【2026-12-07 补】间隔类必须与 `_PUNCT_SPACE` **同一份字符集**。原来
    手写的那份漏了引号，实测 `29-待复核` 里留着
    「请不吝点赞、订阅、转发、打赏支持“明镜与点点”栏目」——
    「明镜与点点」被中文引号裹住，正则匹配不到，整句就这么漏进卷里。
    """
    body = f"[{_PUNCT_CHARS}]*".join(map(re.escape, phrase))
    return re.compile(body, re.I)


_LOOSE_PATTERNS = tuple(_loose_pattern(p) for p in KNOWN_PHRASES)


def effective_chars(text: str) -> int:
    """有效字数：不算空白与标点。用于判断"这句到底有没有内容"。"""
    return len(_PUNCT_SPACE.sub("", text or ""))


def strip_boilerplate(text: str) -> tuple[str, int]:
    """剔除已知幻觉句（含带空格/标点的变体），返回 (清理后文本, 剔除处数)。

    只删黑名单精确命中的串，不做任何"疑似"删改——正文是证据，宁可留一句
    明显幻觉，也不能猜着删掉真内容。整条是否需要隔离由调用方按比例判断。
    """
    if not text:
        return text, 0
    out = text
    hits = 0
    for pat in _LOOSE_PATTERNS:
        out, n = pat.subn("", out)
        hits += n
    if not hits:
        return text, 0
    # 剔除后收拾残留：连续标点/空白、行首孤零零的逗号
    out = re.sub(r"[，、]{2,}", "，", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = re.sub(r"(?m)^[ \t]*[，、。;；]+", "", out)
    return out.strip(), hits


def is_boilerplate_only(text: str) -> bool:
    """整条几乎只有幻觉句（剔除后有效字 < 10%）→ 没有可用的口播内容。"""
    cleaned, hits = strip_boilerplate(text)
    if not hits:
        return False
    before, after = effective_chars(text), effective_chars(cleaned)
    return after / max(1, before) < BOILERPLATE_ONLY_RATIO


def mentions_boilerplate(text: str, min_chars: int = 4) -> bool:
    """文本里是否夹带了已知幻觉句的片段（用于清理摘要的附属字段）。

    与 `is_boilerplate_only` 的分工：那个判断「整条是不是只有幻觉」，
    这个判断「有没有沾到」。因为基于幻觉句编出来的 FAQ 会非常像人话——
    实测 `29-待复核` 卷里挂着「哪里可以找到明镜与点点栏目的其他内容？」，
    它既不是幻觉句本体，也不该进检索。召回只认「幻觉句被削掉了几个字」，
    削掉 ≥ min_chars（默认 4）才认定沾到，避免误伤只碰巧含「栏目」的句子。
    """
    cleaned, hits = strip_boilerplate(text or "")
    if not hits:
        return False
    return effective_chars(text) - effective_chars(cleaned) >= min_chars

# 句式级规则：黑名单挡不住变体，但这些模板的「字幕组尾巴/求三连」结构
# 在纯音乐/静音段出现时几乎必是幻觉。命中同样只标不删，进人工清单。
#
# 【2026-12-18 用户拍板：机制+分级都做】这里分成两档：
#   CRITICAL —— 命中即判 suspect（整条不可信或解码故障）
#   ADVISORY —— 只留痕、不判 suspect（局部噪声 / 平台常规口播）
# 依据见下方 ADVISORY_PATTERNS 注释。
SUSPICIOUS_PATTERNS = (
    # R71（2026-12-11）：「请保留原名」meta 模板。Whisper 在纯音乐/带英文
    # BGM 的视频上会编出「请保留原名：内容可能涉及人工智能、编程、音乐
    # 演奏…其中英文产品名是．」这类描述自己输出的元话语——没有任何真人
    # 会在口播里说「请保留原名」。生产库校准：21 处命中 0 误报，且大多
    # 插在**正常正文中间**（吉他教学/洗车液/穿搭条目里都有），与黑名单
    # 同性质：只说明「这条转录沾了幻觉」，正文其余部分可能是真的。
    (re.compile(r"请保留原名"), "疑似「请保留原名」幻觉模板"),
)

# —— ADVISORY 档：命中只留痕，不判 suspect（2026-12-18 用户拍板）——
#
# 依据（2026-12-18 联网核实的开源做法）：
#   ① Scicom《Whisper-Hallucination》数据集的结论：**不能只靠文本黑名单
#      解决幻觉，否则会删掉真人真说的转录**——他们把每条黑名单短语分成
#      safe_candidate / unsafe / weak_evidence 三档，unsafe 的（如
#      「thank you」）在真人语料里也高频出现，含 substring 匹配会额外牺牲
#      真实转录。
#   ② NVIDIA NeMo Curator 的 WhisperHallucinationStage：短语匹配只当
#      「候选」，且支持 overwrite=True 让二次转录恢复后清除标记。
#
# 本项目对应的三条：
#   a) 「求三连」句式：中文视频平台口播结尾的**标配**（真人真的会说
#      「请不吝点赞订阅转发打赏」）。队列实测 16 条命中里 13 条幻觉短语
#      占比 <2%、8 条在转录末尾，摘要本身完全正常（如「USB Repair 工具」
#      「Hermes Agent 安装避坑」）——判 suspect 属于系统性误伤。
#   b) 黑名单短语**局部**命中：只有整条几乎只有它（is_boilerplate_only）
#      才判 suspect；局部命中按 NeMo 的 EXACT 模式思路降为提示。
#   c) 「字幕由…提供/制作」/Amara 尾巴：字幕组名，真人偶尔会念；命中即
#      判 suspect 同样是误伤（NeMo 的 common_hall_file 也是候选而非判决）。
ADVISORY_PATTERNS = (
    (re.compile(r"请(?:不吝|记得|别忘).{0,12}(?:点赞|订阅|打赏).{0,30}栏目"),
     "疑似「求三连」幻觉句式"),
    (re.compile(r"字幕由[\w\s\.]{2,20}(?:提供|制作)"),
     "疑似字幕组幻觉句式「字幕由…提供/制作」"),
    (re.compile(r"subtitles? (?:by|and translation by).{0,40}amara", re.I),
     "疑似 Amara 幻觉句式"),
)


# —— R71（2026-12-11）：外文伪词流 ——
# Whisper 在纯音乐/BGM 上还会编出大段「外文词表」：3~6 字母的英文伪词
# 用中文顿号/逗号串接（「CodeX、CubeX、Solo、CabinX、Global、Cardio…」、
# 「Drock、Ddrop、Cod、Drand、Dry…」）。真人不会用顿号连英文词表，但
# **真名单会**：AI 工具盘点「Chat、GPT、DeepSeek、Gemini、Grok」、说唱
# 歌手名单「Miss Fizz、Michael Jackson、Leo Wang…」都是真内容。生产库
# 校准（只读扫描 status='ok' 全量转录）：
#   幻觉条目 run 数 7~10（Sprinter 吉他 7 处、吉他指板教学 10 处）
#   真名单条目 run 数 1~2（两处校准样本）
# 中间有清晰间隔 → run 数 ≥3 才标；单 run 不标。外文音译词流
# （「Migusta Smucho、Tipoedo Besar…」）同形态一并覆盖。
FOREIGN_SEG = r"[A-Za-z][A-Za-z\s']{1,15}[A-Za-z]|[A-Za-z]{3,}"
FOREIGN_RUN_RE = re.compile(
    rf"(?:{FOREIGN_SEG})(?:[、，,](?:{FOREIGN_SEG})){{5,}}")
SALAD_RUN_MIN = 3   # 独立串接 run 数阈值（生产校准：幻觉 7~10，真名单 1~2）

# 阈值（都可调，存 note 时带上，人工复核时知道为什么被标）
CHAR_REPEAT_N = 20        # 单字连续重复次数
SENT_REPEAT_N = 3         # 同句紧邻重复次数
PHRASE_REPEAT_N = 6       # 短语循环重复次数（ASR 卡带，R30）
PHRASE_MIN_LEN = 2        # 短语最短字数（单字交给 CHAR_REPEAT_N）
PHRASE_MAX_LEN = 12       # 短语最长字数
# 2026-12-16 #2 性能闸门：短语循环扫描上限。生产库实测口播最长 26663 字
# （bilibili 462 条），douyin 3435 条最长 17699；WPS 文档最长 2498 万字、
# 230 条超 10 万字，不是 ASR 产物、不可能有口播卡带。超阈值直接跳过扫描，
# 一处保护 fold_loops 渲染与 detect_text 检测两条路径。需要补扫超长文本时
# 走下方 _scan_phrase_loops 显式入口（#1 兜底），默认路径不触发。
LOOP_SCAN_MAX_CHARS = 100_000

# ── R244（2026-12-18）尾部 ASR 卡带清洗 ─────────────────────────────────
#
# 为什么要清洗而不只是标记：实测 bilibili:BV1MG41127Po「这样做PPT封面，肯定让
# 领导眼前一亮！」——正文 500 字是一份完整的 PPT 封面教程，卡带「读完了」×10
# 只占**末尾 30 字（5%）**。但因为这个标记，build_kb 把整条隔离进 29-待复核卷：
# 一条好内容因为尾部噪声被踢出主卷。尾部噪声是**可以确定的垃圾**，洗掉比隔离划算。
#
# 为什么只动尾部：中间的循环段可能是作者真的重复讲（洗掉会丢信息）；
# 只有贴着文末的循环段才是「音频收尾时的 ASR 复读」，删掉必然是噪声。
TAIL_LOOP_SLACK = 80        # 循环段末尾离文末多远仍算「尾部」
TAIL_MAX_TRIM = 240        # 单条最多截掉多少字
TAIL_MIN_KEEP_RATIO = 0.6  # 清洗后至少保留原文的多少比例
TAIL_MIN_TEXT = 40         # 原文太短就不动（那种整条都是循环，删了等于删条目）


def _is_repeat_run(seg: str) -> bool:
    """这段是不是「一串同首字短词」的复读体（读完了/读到了/读得了…）。

    判据（刻意保守，宁可不扩展也不吃掉真内容）：
      - 贪心切成 2~5 字的短词；
      - 至少 3 个短词；
      - 所有短词**首字相同**——真内容里连续几句几乎不会都以同一个字开头。
    """
    if len(seg) < 6:
        return False
    phrases: list[str] = []
    i = 0
    while i < len(seg):
        for L in range(5, 1, -1):
            if i + L <= len(seg):
                phrases.append(seg[i:i + L])
                i += L
                break
        else:  # pragma: no cover - 剩余不足 2 字
            phrases.append(seg[i:])
            break
    if len(phrases) < 3:
        return False
    return len({p[0] for p in phrases}) == 1


def _extend_tail_back(text: str, cut: int) -> int:
    """向前扩展截断点：把复读的「同首字短词族」整段吃掉。

    ASR 复读很少是「同一句重复 N 次」，而是「同一批词反复变体」：
    读完读完了读了读好了读到了读到读得了读的读出来读完了读完了…
    严格重复单元只占最后一段，前面是变体；只截严格重复单元会留一地残渣。
    """
    best = cut
    moved = True
    while moved:
        moved = False
        for L in range(30, 5, -1):
            s = best - L
            if s < 0:
                break
            if _is_repeat_run(text[s:best]):
                best = s
                moved = True
                break
    return best


def trim_repeat_tail(text: str, min_count: int = PHRASE_REPEAT_N) -> tuple[str, str]:
    """截掉转录**尾部**的 ASR 卡带段，返回 (清洗后文本, 说明)。

    没命中时原样返回，说明为空串。

    【安全边界】
    - 必须命中「短语循环」规则（同一短语无间隔连说 N 次）；
    - 循环段必须贴着文末（尾部余量 ≤ TAIL_LOOP_SLACK）；
    - 截掉的量有上限（TAIL_MAX_TRIM / TAIL_MIN_KEEP_RATIO），超限就**不动**；
    - 原文太短（< TAIL_MIN_TEXT）不动——那种整条都是循环，删了等于删条目。
    """
    if not text or len(text) < TAIL_MIN_TEXT:
        return text, ""
    loops = [
        hit for hit in _phrase_loops(text, min_count)
        if len(text) - hit[3] <= TAIL_LOOP_SLACK
    ]
    if not loops:
        return text, ""
    unit, count, start, end = min(loops, key=lambda h: h[2])
    cut = _extend_tail_back(text, start)
    if len(text) - cut > TAIL_MAX_TRIM:
        return text, ""
    if cut < len(text) * TAIL_MIN_KEEP_RATIO:
        return text, ""
    cleaned = text[:cut].rstrip()
    if not cleaned:
        return text, ""
    return cleaned, (
        f"尾部 ASR 卡带：截掉末尾 {len(text) - len(cleaned)} 字"
        f"（{unit!r} 连说 {count} 次）"
    )

# 2026-12-16 #1 方案 A：文档平台不跑 ASR 卡带类规则。
# 卡带是语音转写（whisper）独有的解码循环幻觉；文档平台没有音频流，
# 不可能产生口播卡带。生产库实测：wps 1056 条 play_urls 全空（无音频），
# 其中 826 条 ≤10 万字——#2 长度闸门挡不到它们，仍被表格/下划线填空
# 误判为「单字/短语循环」（B8 复扫 11 条 wps 误报即此类）。
# 注意：只跳过卡带类规则，黑名单/句式/外文伪词等平台无关规则照常跑。
# 默认 platform=None 时行为完全不变——所有不显式传 platform 的调用点零回归。
DOCUMENT_PLATFORMS = frozenset({"wps"})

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


# —— advisory 档的 flag 文本特征（供 classify_flags 复用）——
#
# 「哪些 flag 属于提示级」必须只有一处表述：增量路径（detect_text）直接
# 决定不生成这些 flag；存量路径（重分类脚本）靠同一套特征把历史 flag
# 重新分级。两边各写一套必然漂移——库里 229 条 suspect 会有一半被误判成
# 「硬信号」而留在人工队列。
_ADVISORY_FLAG_RES = (
    re.compile(r"^疑似「求三连」幻觉句式"),
    re.compile(r"^疑似字幕组幻觉句式"),
    re.compile(r"^疑似 Amara 幻觉句式"),
    re.compile(r"^单段 .*只产出 \d+ 字"),
    re.compile(r"^连续 \d+ 段置信度异常低"),
)


def classify_flags(flags: list[str], text: str = "") -> tuple[list[str], list[str]]:
    """把疑点分成 (critical, advisory) 两档。**纯函数**，增量与存量共用。

    Args:
        flags: 一条转录的全部疑点（来自 halluc_note 的 flags 列表）。
        text: 转录全文。**R249 起不再参与分级**（保留签名兼容既有调用点）；
              「命中已知幻觉句」无论整条/局部一律 advisory。

    Returns:
        (critical, advisory)：critical 进 flags 判 suspect；advisory 只留痕。

    判据（依据见 ADVISORY_PATTERNS 的注释）：
      · 「求三连」/「字幕由…提供」/「Amara 尾巴」→ advisory（平台常规口播）
      · 「单段只产出 N 字」/「连续低置信段」→ advisory（局部质量问题）
      · 「命中已知幻觉句」→ 一律 advisory（R249 二期永久化，2026-12-18 用户
        拍板：整条求三连句无口播内容但也不进人工队列，只留痕；存量 6 条
        excluded/drop 的 suspect 由重判脚本显式保护，不在此函数按四态分叉）
      · 其余（单字重复/短语循环/同一句连说/请保留原名/外文伪词流/数字漂移/
        采样投票）→ critical

    【R323 职责澄清】本函数的 critical 表示「疑点等级：需留痕」，
    **不是**「进 29-待复核卷」的闸门。隔离与否由 `drift_only_note()`
    单点判定（数字漂移/采样投票属软标记，正文可用、留主卷打提示）。
    两层职责分开，Q220 守卫锁定本函数对数字漂移仍判 critical，
    不得在未经用户拍板的情况下把 SOFT_PREFIXES 并入 _ADVISORY_FLAG_RES。
    """
    critical: list[str] = []
    advisory: list[str] = []
    for flag in flags:
        f = str(flag)
        if any(p.search(f) for p in _ADVISORY_FLAG_RES):
            advisory.append(f)
        elif f.startswith("命中已知幻觉句"):
            advisory.append(f)
        else:
            critical.append(f)
    return critical, advisory


@dataclass
class HallucResult:
    status: str                      # clean / suspect
    flags: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)   # 给人工看的片段
    # 2026-12-16 #1 方案 A：平台不适用的规则留痕。不加 status 第三态——
    # 下游（复扫/B6 守卫/复核队列）全按 clean/suspect 二分，加第三态会静默
    # 漏进/漏出；改为挂 note 的可追溯 key，status 仍是 clean（零口径冲击）。
    skipped: list[str] = field(default_factory=list)

    @property
    def note(self) -> str:
        obj = {"flags": self.flags, "review": self.review[:6]}
        if self.skipped:
            # 截断：ASR 卡带类提示可能几十条，全写进去会让 note 膨胀到几 KB
            obj["skipped"] = self.skipped[:8]
        return json.dumps(obj, ensure_ascii=False)


def _normalize_sentence(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum())


def _sentences(text: str) -> list[str]:
    parts = re.split(r"[。！？；!?;\n]+", text)
    return [p.strip() for p in parts if p.strip()]


def _scan_phrase_loops(text: str, min_count: int = PHRASE_REPEAT_N):
    """无闸门的短语循环扫描，仅供超长文本显式补扫（#1 兜底）。

    正常路径请用 `_phrase_loops`——它带 LOOP_SCAN_MAX_CHARS 闸门。
    本函数保留闸门前的原始扫描逻辑，签名与行为完全不变。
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


def _phrase_loops(text: str, min_count: int = PHRASE_REPEAT_N):
    """找出「同一短语无间隔连说 N 次」的循环段，yield (短语, 次数, 起, 止)。

    性能：先比首字 `text[i] == text[i+p]`，中文文本里这一步就能滤掉绝大多数
    (i, p) 组合，只有真循环才做切片比较；单条 1 万字转录是毫秒级。
    单字型（len(set(unit))<2）跳过，交给 CHAR_REPEAT_N 规则，避免重复标注。

    2026-12-16 #2 性能闸门：超过 LOOP_SCAN_MAX_CHARS 的文本直接跳过扫描——
    生产库里这类文本全是 WPS 文档（非 ASR 产物、不可能有口播卡带），
    最长 2498 万字单条曾耗时 58 秒，拖死 vault 重建。默认路径不触发；
    确有超长文本需要扫描时显式调用 `_scan_phrase_loops`（#1 兜底）。
    """
    if len(text) > LOOP_SCAN_MAX_CHARS:
        return
    yield from _scan_phrase_loops(text, min_count)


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

# 【R264 2026-12-19】原为 `SOFT_PREFIXES = ("数字漂移：", "采样一致性：", ...)`——
# 「数字漂移：」这个字面量在 DRIFT_PREFIX 与 SOFT_PREFIXES 里**各写一份**，
# 而 DRIFT_PREFIX 本身零引用 → 同一事实两处表述（铁律 0.4）：改前缀只改一处
# 就会漏另一处，而这里是**软标记集合**——漏改会让数字漂移条目的隔离判定翻转。
# 现在 SOFT_PREFIXES 引用常量，真相源唯一。
SOFT_PREFIXES = (DRIFT_PREFIX, "采样一致性：", "采样不一致：")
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


# 结构化排版行：WPS 报表的 Markdown 表格（| a | b | / |---|---|）、公众号
# 图文的装饰分割线（==== / ----）。这些不是口播，ASR 卡带规则套上去必然
# 误报——实测 2026-12-16 全量复扫近千条 clean→suspect 全是这类。
# 只屏蔽排版行，不碰正常叙述；等长空格替换以保留 review 的字符偏移。
_STRUCT_LINE_RE = re.compile(r"^\s*(?:\|.*\|+|[=_\-*~+]{8,})\s*$")


def _mask_structure_lines(text: str) -> str:
    """把结构化排版行换成等长空白，供卡带类（1/1b/2）规则扫描。"""
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if body and _STRUCT_LINE_RE.match(body):
            out.append(" " * len(body) + line[len(body):])
        else:
            out.append(line)
    return "".join(out)


def detect_text(text: str, platform: str | None = None) -> HallucResult:
    """纯文本检测：对已入库、没有段级信号的转录也适用。

    `platform` 为可选参数（默认 None = 完全保持旧行为，老调用点零回归）。
    文档平台（见 DOCUMENT_PLATFORMS）跳过三条 ASR 卡带规则——单字重复 /
    短语循环 / 同句重复——因为文档没有音频流，表格/合同下划线/破折号填空
    的重复是排版而非卡带；黑名单、句式、外文伪词流与平台无关，照常检测。
    跳过的原因写进 `skipped`，随 note 落库，可追溯但不改 status 口径。
    """
    result = HallucResult(status="clean")
    skip_carrier = (platform in DOCUMENT_PLATFORMS)
    if skip_carrier:
        result.skipped.append("文档类型不检 ASR 卡带（单字重复/短语循环/同句重复）")

    # 卡带规则只对口播有意义；表格/装饰线用原文摘 review，用屏蔽版做匹配。
    # 文档平台整体跳过这三条（1 / 1b / 2），平台无关规则（3 / 3b / 3c）照常跑。
    scan = _mask_structure_lines(text)

    # 1. 单字连续重复
    if not skip_carrier:
        for match in re.finditer(r"(.)\1{%d,}" % (CHAR_REPEAT_N - 1), scan):
            ch = match.group(1)
            if ch.isspace():  # 排版缩进/屏蔽后的等长空白不是口播卡带
                continue
            result.flags.append(f"单字 {ch!r} 连续重复 {len(match.group(0))} 次")
            result.review.append(text[max(0, match.start() - 10): match.end() + 10])

        # 1b. 短语循环重复（无标点 ASR 卡带）：单字/同句两条规则都抓不到它。
        for phrase, count, start, end in _phrase_loops(scan):
            result.flags.append(
                f"短语 {phrase!r} 连续重复 {count} 次（疑似 ASR 卡带，阈值 {PHRASE_REPEAT_N}）"
            )
            result.review.append(text[max(0, start - 12):min(len(text), end + 12)])

        # 2. 同句紧邻重复 ≥3 次（合并相邻相同句后数连续段）
        sents = [_normalize_sentence(s) for s in _sentences(scan)]
        run = 1
        for prev, cur in zip(sents, sents[1:]):
            if cur and cur == prev:
                run += 1
                if run == SENT_REPEAT_N:
                    result.flags.append(f"同一句连说 {run} 次（阈值 {SENT_REPEAT_N}）")
                    result.review.append(cur[:60])
            else:
                run = 1

    # 3. 黑名单（去空白标点后再比对：ASR 输出带空格，原句是不带的）
    #
    # 【R249 二期永久化 2026-12-18 用户拍板】黑名单命中一律只留痕、不判 suspect：
    #   整条几乎只有它（旧版判 suspect）与局部命中（旧版 skipped）现在同路。
    # 依据：Scicom《Whisper-Hallucination》「不能只靠黑名单，否则会删掉真人
    # 真说的转录」；NeMo Curator 短语匹配只当候选、且支持二次转录后清除。
    # 生产库实测：队列里 16 条命中中 13 条幻觉短语占比 <2%、8 条在末尾，
    # 摘要本身完全正常——判 suspect 是系统性误伤。整条求三连句（23 字）
    # 已由 Q115 的正文剔除链处理，摘要证据不受污染，无需再进人工队列。
    # 注：存量 6 条 excluded/drop 的 suspect 是拍板保留的历史标记，由重判
    # 脚本显式保护；is_boilerplate_only 仍保留给 Q114-Q116 守卫使用。
    compacted = compact(text)
    if compacted:
        for phrase, cph in zip(KNOWN_PHRASES, KNOWN_COMPACT):
            if cph in compacted:
                result.skipped.append(
                    f"命中已知幻觉句「{phrase[:20]}…」（只留痕，不判可疑）"
                )
                result.review.append(phrase)

    # 3b. 句式级规则（黑名单挡不住的变体模板）
    #     CRITICAL 档进 flags（判 suspect），ADVISORY 档进 skipped（只留痕）。
    for pattern, label in SUSPICIOUS_PATTERNS:
        for match in pattern.finditer(text):
            result.flags.append(label)
            result.review.append(match.group(0)[:60])

    # 3b-2. ADVISORY 档句式：命中只留痕，不判 suspect。
    #      「求三连」是中文平台口播结尾的标配，字幕组名真人偶尔会念——
    #      判 suspect 会把整条正常教程拖进人工队列（实测队列 65 条里
    #      有 24 条是这一类，摘要本身毫无问题）。
    for pattern, label in ADVISORY_PATTERNS:
        for match in pattern.finditer(text):
            result.skipped.append(f"{label}（局部提示，不判可疑）")
            result.review.append(match.group(0)[:60])

    # 3c. 外文伪词流（R71）：外文 token 用中文顿号/逗号串接的独立 run 数。
    #     校准依据见 FOREIGN_RUN_RE 注释——真名单 1~2 run、幻觉 7~10 run，
    #     阈值 SALAD_RUN_MIN 挡在中间；单 run 的真名单不标。
    runs = list(FOREIGN_RUN_RE.finditer(text))
    if len(runs) >= SALAD_RUN_MIN:
        result.flags.append(
            f"外文伪词流：{len(runs)} 处串接词表（阈值 {SALAD_RUN_MIN}）"
        )
        result.review.extend(m.group(0)[:60] for m in runs[:3])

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
        #
        # 【2026-12-18】这一条降为「提示级」：它说明**某一段**可能空转，
        # 不说明整条转录不可信。实测队列里 8 条是这一类，整条正文都在
        # 1051~1844 字之间（如「NAS 内网穿透」全文正常，只是有两段
        # 各 22s 只出 8~11 字）。按 NeMo Curator 的「片段级定位、只让
        # critical 进人工」思路，局部质量问题不该把整条拖进人工队列。
        if not batched and duration >= LONG_SEG_SECONDS and len(text.strip()) >= SEGMENT_MIN_CHARS:
            result.skipped.append(
                f"单段 {duration:.0f}s 只产出 {len(text.strip())} 字（{seg.start:.0f}s 起）"
                "（局部提示，不判可疑）"
            )
            result.review.append(text[:60])

        # 4. 置信度异常低的段，连续出现才算（孤立的低分段常是正常的唱段）
        #    【2026-12-18】同 3：连续低置信是「这段可能没转好」的局部信号，
        #    降为提示级。
        if getattr(seg, "avg_logprob", 0.0) is not None and seg.avg_logprob < LOW_LOGPROB:
            low_prob_run.append(f"{seg.start:.0f}s({seg.avg_logprob:.2f})")
        else:
            if len(low_prob_run) >= 3:
                result.skipped.append(
                    f"连续 {len(low_prob_run)} 段置信度异常低: {' '.join(low_prob_run[:4])}…"
                    "（局部提示，不判可疑）"
                )
            low_prob_run = []
    if len(low_prob_run) >= 3:
        result.skipped.append(
            f"连续 {len(low_prob_run)} 段置信度异常低: {' '.join(low_prob_run[:4])}…"
            "（局部提示，不判可疑）"
        )

    # 文本层规则同样跑一遍（黑名单、重复字、重复句）
    text_result = detect_text(full_text)
    result.flags.extend(text_result.flags)
    result.review.extend(text_result.review)
    result.skipped.extend(text_result.skipped)

    result.status = "suspect" if result.flags else "clean"
    return result
