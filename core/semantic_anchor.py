"""语义锚点：从用户自写的标题里抽「这条内容讲什么」，替代字符级数字比对。

背景（2026-12-07 用户连举三例，均用库内真实正文复现）：
  - 「九三大阅兵」→ 字符正则把「九三|大阅兵」切成「三大」→ 假报数量词缺失
  - 「Windows10/11」→ 只识别 10/11，真正的 ASR 错字 Wen11/Tany11 反而漏掉
  - 「73集《最后一页》…」→ 报 73→7、15→12（品位/集数/型号互相乱配），
    而标题的语义主体《最后一页》在正文首句就出现，一个字都没用上

共同根因：把「标题字符串 vs 正文字符串」的字面差异当错误信号。标题是
营销/索引文案，口播不复读标题是常态；型号/期数/参数全是数字，字符比对
在视频语料上信噪比天然极低（全库 2396 条扫描产生 100 次数字信号，
绝大多数是噪声）。

设计：只做确定性的结构抽取，**不调 LLM**（避免再引入一层幻觉）、**不写库**。
一个抽取器服务三处消费：
  L1  build_item_prompt()      —— 逐条 per-item 解码偏置（替代全局静态热词）
  L2  semantic_coverage()      —— 语义覆盖扫描（替代「正文缺失」报告）
  L2  find_asr_name_errors()   —— 存量 ASR 专名错字候选（同音/近形）

与 core/title_anchor.py 的关系：旧模块是字符级冲突检测，保留作对比，
本模块是语义级替代方案；两者不互相调用。阈值口径与 core/near_match.py
对齐（中文拼音全等 / 拉丁相似度 ≥0.7），但方向相反：near_match 是
「摘要词能否归一到原文」，这里是「标题专名在正文里被写成了什么」。

【铁律】「正文里没出现标题词」**不是错误**，视频口播不复读标题是正常态
（用户原话「正文缺失有可能是视频操作的」）。本模块只把「疑似同音/近形
错字」列为有害信号，未出现一律标「未复现（正常）」，不报缺失、不拦截。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

try:
    from pypinyin import lazy_pinyin, Style

    _PINYIN_OK = True
except ImportError:  # pragma: no cover - 与 near_match 同款降级
    _PINYIN_OK = False

from core.near_match import edit_distance_leq  # noqa: E402  复用阈值实现


# ---------------------------------------------------------------- 数据模型

@dataclass(frozen=True)
class Anchor:
    text: str
    kind: str          # quoted / hashtag / latin / cn_topic
    confidence: str    # high / low


# ---------------------------------------------------------------- 排除规则
# 这些是索引/型号/参数/日期，不是内容语义。只用于**过滤候选**，不做跨词切分
# ——这正是旧 _CN_QUANTITY 把「九三|大阅兵」切成「三大」的病根。

_NOISE_FULL = [
    re.compile(r"^\d+[期集话部篇课]$"),                 # 73集 / 342期
    re.compile(r"^[A-Za-z]{1,2}\d{2,}[A-Za-z]?$"),    # Dc15s / sa360 / 5020
    re.compile(r"^\d+(?:\.\d+)?(?:[万kKmM%倍寸gG])?$"),  # 纯数字/参数
    re.compile(r"^(?:十|五|三|七|八|九|百)\s*[大佳]$"),   # 三大 / 十佳
    re.compile(r"^\d{1,4}年$|^\d{1,2}月\d{1,2}日?$|^九三$"),  # 日期
]

_LATIN_STOP = {
    "the", "and", "for", "with", "how", "why", "you", "your", "com", "www",
    "http", "https", "app", "vlog", "tips", "top", "one", "get", "new",
}

# 通用标签对解码没有帮助（不容易被听错），只进覆盖统计、不进 per-item 提示，
# 否则会把 5–50 个关键术语的预算稀释掉（faster-whisper 实践建议）。
_GENERIC_TAG = {
    "电脑", "软件", "视频", "原创视频", "教程", "教学", "分享", "推荐", "干货",
    "新手", "入门", "必备", "神器", "实测", "日常", "音乐", "游戏", "学习",
    "好物", "技巧", "方法", "攻略", "指南", "生活", "知识", "科技", "数码",
    "电脑系统", "系统", "收藏", "涨知识", "冷知识", "热门", "同款",
}

_CN_STOP = {
    "教程", "教学", "视频", "分享", "推荐", "盘点", "干货", "新手", "入门",
    "完整版", "最新", "实测", "全网", "必看", "收藏", "一期", "下集", "上集",
    "这个", "那个", "什么", "怎么", "如何", "可以", "我们", "大家", "版本",
    "方法", "技巧", "设置", "指南", "攻略", "讲解", "介绍", "一下", "真的",
    "演奏", "用琴", "音箱", "第二", "第一", "最后", "今天", "老师", "同学",
}

_QUOTED = re.compile(r"[《「『“\"']([^》」』”\"']{1,30})[》」』”\"']")
_HASHTAG = re.compile(r"#([^\s#、，,。]{2,20})")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9._+\-]{2,}")
_CN_RUN = re.compile(r"[\u4e00-\u9fff]{2,14}")
_SENT_SPLIT = re.compile(r"[，。！？；、\n,.;:!?（）()\[\]【】]+")


def _is_noise(t: str) -> bool:
    return any(p.search(t) for p in _NOISE_FULL)


def _pinyin_seq(s: str) -> str:
    if not _PINYIN_OK:
        return ""
    return "".join(lazy_pinyin(s, style=Style.NORMAL))


def _split_cn_run(run: str) -> list[str]:
    """把中文连续片段按停用词切成主题词，保留 2–10 字。"""
    if not _CN_STOP:
        return [run] if 2 <= len(run) <= 10 else []
    pattern = "|".join(sorted((re.escape(w) for w in _CN_STOP), key=len, reverse=True))
    parts = re.split(f"(?:{pattern})", run)
    return [p for p in parts if 2 <= len(p) <= 10 and p not in _CN_STOP]


# ---------------------------------------------------------------- 抽取

def extract_anchors(title: str) -> list[Anchor]:
    """从标题抽语义锚点，按可信度排序、去重。

    quoted《…》/「…」最强（曲名/书名/影视名）；hashtag 是用户主动标的主题；
    latin 是产品/工具名；cn_topic 是中文主题词（低置信，只作补充）。
    纯数字、期数、型号、数量词、日期一律不进锚点。
    """
    if not title:
        return []
    out: list[Anchor] = []
    seen: set[str] = set()

    def add(text: str, kind: str, confidence: str) -> None:
        t = (text or "").strip(" .,，。:：!！?？、")
        if not t or len(t) < 2 or t.lower() in seen or _is_noise(t):
            return
        seen.add(t.lower())
        out.append(Anchor(t, kind, confidence))

    # 1. 书名号/引号内容：语义主体，最高优先级
    quoted_spans: list[tuple[int, int]] = []
    for m in _QUOTED.finditer(title):
        add(m.group(1), "quoted", "high")
        quoted_spans.append(m.span())

    # 2. hashtag：用户自己打的主题词
    tag_spans: list[tuple[int, int]] = []
    for m in _HASHTAG.finditer(title):
        add(m.group(1), "hashtag", "high")
        tag_spans.append(m.span())

    # 3. 英文/数字混合专名（排除停用词与型号）
    for m in _LATIN.finditer(title):
        w = m.group(0).strip(".,;:!?()[]")
        if len(w) >= 3 and w.lower() not in _LATIN_STOP:
            add(w, "latin", "high")

    # 4. 中文主题词：在「去掉引号内容/hashtag」后的主干上切
    main = list(title)
    for a, b in quoted_spans + tag_spans:
        for i in range(a, min(b, len(main))):
            main[i] = " "
    main_s = "".join(main)
    for m in _CN_RUN.finditer(main_s):
        for part in _split_cn_run(m.group(0)):
            add(part, "cn_topic", "low")

    # 高置信优先，同置信保持标题内出现顺序
    rank = {"high": 0, "low": 1}
    out.sort(key=lambda a: rank[a.confidence])
    return out[:10]


# ---------------------------------------------------------------- L1：解码偏置

def build_item_prompt(title: str, base: str = "", max_chars: int = 180) -> str:
    """生成该条视频专属的 initial_prompt（Whisper 软偏置）。

    开源实践约束（2026-12-07 联网核实，见 output/self-audit-20261207.md §5）：
      1. 只注入**用户自己写的**标题词，绝不回灌上一段 STT 结果（错误会被固化）；
      2. 长度控制在 ~150–200 字符，长 prompt 会让 Whisper 把提示本身幻听成音频；
      3. initial_prompt 是 soft constraint，对声学上无法区分的同音词无效。

    **写法铁律（2026-12-07 A/B 实测，见 output/ab-prompt-20261207.md）**：
    initial_prompt 在 Whisper 里是「上文」，模型会顺着它续写。所以只能用
    **自然陈述句**；一旦写成指令式（「不要输出」「请保留」这类祈使句或
    【括注】），实测直接崩坏：同一条音频字数 701→39、avg_logprob
    -0.08→-0.92、输出退化成「请请请请…」循环。

    无锚点时原样返回 base（幂等、不改变既有行为）。
    """
    anchors = [a for a in extract_anchors(title)
               if a.confidence == "high"
               and not (a.kind == "hashtag" and a.text in _GENERIC_TAG)]
    if not anchors:
        return base
    lead = (base or "以下是普通话口播视频的转写").rstrip("。")
    names = "、".join(dict.fromkeys(a.text for a in anchors))
    # 预算扣掉固定模板，保证只在「、」处截断，绝不切出半截专名
    budget = max_chars - len(lead) - len("，视频中提到的专有名词有：。")
    if budget < 6:
        return base
    if len(names) > budget:
        cut = names[:budget]
        pos = cut.rfind("、")
        names = cut[:pos] if pos > 0 else cut
    return f"{lead}，视频中提到的专有名词有：{names}。"


def extract_hotwords(title: str, max_chars: int = 200) -> str:
    """逐条专名串，供 faster-whisper 原生 `hotwords` 参数（sot_prev 通道）。

    为什么优先用它而不是 initial_prompt（2026-12-07 三轮 A/B 实测，
    见 output/ab-hotwords-20261207.md）：
      - 同一批 67 个锚点：全局 PROMPT 命中 52 次 → 逐条 initial_prompt 64 次
        → **hotwords 68 次**，且 67/67 个锚点不低于 initial_prompt；
      - hotwords 有独立 224 token 预算、超限截断保留**头部**，不挤占
        initial_prompt，也不进入上文，因此不会被模型续写（B0 崩坏的根因）；
      - 解码置信度与全局 PROMPT 持平（initial_prompt 方案会小幅下降）。

    无高置信锚点返回空串 → 调用方不传 hotwords，行为与旧版完全一致。
    """
    anchors = [a for a in extract_anchors(title)
               if a.confidence == "high"
               and not (a.kind == "hashtag" and a.text in _GENERIC_TAG)]
    if not anchors:
        return ""
    picked: list[str] = []
    used = 0
    for a in anchors:
        t = a.text
        if not t:
            continue
        # 子串去重：「Agency」不必要地重复注入「Agency Agents」
        if any(t in p or p in t for p in picked):
            continue
        if used + len(t) > max_chars:
            break
        picked.append(t)
        used += len(t) + 1
    return " ".join(picked)


# ---------------------------------------------------------------- L2：语义覆盖

def _direct_hit(term: str, *texts: str) -> bool:
    """锚点在某文本里直接出现（大小写不敏感，忽略空格差异）。"""
    t = term.lower().replace(" ", "")
    return any(t in (x or "").lower().replace(" ", "") for x in texts)


def _cjk_homophone_window(body: str, term: str) -> str | None:
    """中文锚点在正文里的同音窗口（按句切 + 拼音串粗筛 + 句内精确滑窗）。"""
    if not _PINYIN_OK or not re.fullmatch(r"[\u4e00-\u9fff]+", term):
        return None
    target = _pinyin_seq(term)
    if not target:
        return None
    n = len(term)
    for sent in _SENT_SPLIT.split(body):
        if len(sent) < n:
            continue
        if target not in _pinyin_seq(sent):   # 拼音串粗筛，避免全字符滑窗
            continue
        for i in range(len(sent) - n + 1):
            w = sent[i:i + n]
            if re.fullmatch(r"[\u4e00-\u9fff]{%d}" % n, w) and _pinyin_seq(w) == target:
                if w != term:
                    return w
    return None


def _norm_latin(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _latin_candidate(body: str, term: str) -> str | None:
    """英文锚点在正文里的近形/缩写候选。

    只产**候选**，不自动改字。先排掉三类「写法差异」（不是听错），
    再用两条规则找真错字。口径与 core/near_match.py 一致：宁可漏放、
    不可错放（4 字以内短词不做模糊匹配，会漏 TRAE→tree 这类，属已知取舍）。

    排除：归一化相等（大小写/连字符，如 Voice-Pro↔voicepro）、单复数
    （skills↔skill）、数字后缀省略（sora2↔sora、GPT4↔gpt、PPTX↔ppt）。
    保留：a) 共享 ≥2 位数字后缀且首字母相同 —— Windows11↔Wen11 这类
    音节缩写；b) len≥5 且长度差 ≤1 且（ED≤1 或相似度 ≥0.7）。
    """
    t = term.lower().replace(" ", "")
    if len(t) < 3:
        return None
    n_t = _norm_latin(t)
    tail = re.search(r"(\d{2,})$", t)
    for m in _LATIN.finditer(body or ""):
        w = m.group(0).lower().strip(".,;:!?()[]")
        if len(w) < 3 or w == t:
            continue
        n_w = _norm_latin(w)
        if n_t == n_w:                                  # 大小写 / 连字符
            continue
        if n_t == n_w + "s" or n_w == n_t + "s":        # 单复数
            continue
        if (n_t.rstrip("0123456789") == n_w
                or n_w.rstrip("0123456789") == n_t):     # 数字后缀省略
            continue
        if tail and w[0] == t[0]:
            w_tail = re.search(r"(\d{2,})$", w)
            if w_tail and w_tail.group(1) == tail.group(1):
                return w
        if len(t) >= 5 and abs(len(t) - len(w)) <= 1 and (
            edit_distance_leq(t, w, 1)
            or SequenceMatcher(None, t, w).ratio() >= 0.7
        ):
            return w
    return None


def find_asr_name_errors(title: str, body: str, max_hits: int = 6) -> list[tuple[str, str, str]]:
    """标题专名在正文里疑似被听错。返回 (标题写法, 正文写法, 判据)。

    只查高置信锚点；已直接命中的不查。中文走拼音全等，英文走近形/缩写。
    """
    if not title or not body:
        return []
    hits: list[tuple[str, str, str]] = []
    seen_cand: set[str] = set()
    for a in extract_anchors(title):
        if a.confidence != "high" or _direct_hit(a.text, body):
            continue
        pure_cjk = bool(re.fullmatch(r"[\u4e00-\u9fff]+", a.text))
        pure_latin = bool(re.fullmatch(r"[A-Za-z0-9._+\-]+", a.text))
        if not (pure_cjk or pure_latin):
            continue   # 「93阅兵」这类混合锚点不参与，避免拿数字后缀乱配
        if pure_cjk:
            cand = _cjk_homophone_window(body, a.text)
            basis = "中文同音"
        else:
            cand = _latin_candidate(body, a.text)
            basis = "英文近形/缩写"
        if cand and cand.lower() not in seen_cand:
            seen_cand.add(cand.lower())
            hits.append((a.text, cand, basis))
            if len(hits) >= max_hits:
                break
    return hits


def semantic_coverage(title: str, body: str, summary: str = "") -> dict:
    """语义覆盖报告：**不产生「缺失/错误」判定**。

    covered      —— 锚点在正文或摘要直接出现（内容主体被接住了）
    suspect_asr  —— 疑似 ASR 专名错字（唯一值得人工看的信号）
    uncovered    —— 正文没提（视频口播不复读标题，正常，不拦截）
    """
    anchors = extract_anchors(title)
    covered, uncovered = [], []
    for a in anchors:
        (covered if _direct_hit(a.text, body, summary) else uncovered).append(a)
    return {
        "anchors": anchors,
        "covered": covered,
        "uncovered": uncovered,
        "suspect_asr": find_asr_name_errors(title, body),
        "coverage_rate": (len(covered) / len(anchors)) if anchors else 0.0,
    }
