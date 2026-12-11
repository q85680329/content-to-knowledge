"""Q62（2026-12-05）：同音/近音归一——忠实度判定的规则复核层。

误判机制（实测 959/2367=40.5% suspect，其中绝大多数是同一类错）：
摘要模型把 ASR 同音/拼写错误纠正成正确词（Claude←Cloud、Tab2Jump←
Tab Control+i），LLM 质检员拿纠正后的摘要对照含错别字的原文，
把「原文里没有这个词」当成编造。

本模块的职责：对 LLM 报出的每个「编造点」，用保守规则判断它是否
其实能在原文里找到对应——

1. 直接命中：归一化（小写/去标点/全半角/千分位逗号，空格折叠）后原文
   包含该词（含去空格合并包含）
2. 中文同音：候选词与原文某窗口的拼音序列完全一致（ASR 同音字）
3. 拉丁近似：编辑距离 ≤1 或序列相似度 ≥0.75——都要求 len≥5 且
   与原文 token 长度差 ≤1（ED）/ ≤2（相似度），覆盖 Claude≈Cloud

设计原则（验收口径：人工抽 30 条误报 ≤3）——**宁可漏放，不可错放**：
- 一个编造点里提取出的候选词**全部**可归一才放行该点；有任何一个
  归一不了 → 该点保留 suspect（规则不确定才交给 LLM/人工）
- 拉丁候选词 <5 字不参与模糊匹配（GPT/TRAE 这种短词模糊匹配必误放）
- 数字只做归一化后精确匹配，不做近似
- **遗漏类编造点永不放行**（v2 教训，实测踩中）：「摘要未提及 X」
  这类点说的是摘要缺了东西，候选词天然都在原文里，按「原文包含」
  放行方向正好反了——直接交给人工
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

try:
    from pypinyin import lazy_pinyin, Style

    _PINYIN_OK = True
except ImportError:  # pragma: no cover - pypinyin 缺席时降级为非拼音规则
    _PINYIN_OK = False

_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9\-\+.]{2,}")
_CJK = re.compile(r"[\u4e00-\u9fff]{2,8}")
_NUM = re.compile(r"\d[\d,，.]*")
# p4：补书名号。实测「摘要中提到的电影名称《多灵之马》…为 ASR 误识」这类
# 断言，候选词全在《》里；不认书名号就只能退化成剥样板后的「电影名称」，
# 而它在原文里当然找不到 → 本该放行的点被留成 suspect。
_QUOTED = re.compile(
    r"[「『\"'“‘《〈]([^」』\"'”’》〉]{1,30})[」』\"'”’》〉]")

_STRIP = re.compile(r"[，。、；：？！,.;:?!()（）\[\]【】\"'“”‘’「」『』]+")


def _norm(s: str) -> str:
    """归一化：小写 + 去标点（空格只折叠不删）+ 千分位逗号去除。

    v2 教训（实测踩中）：空格全删会把 "MiniMax H3" 这类相邻词合并成
    "minimaxh3"，让带空格的候选词靠编辑距离 1（删空格）白捡放行，
    还制造出跨词 Frankenstein token。折叠为单空格后 token 按词切分。"""
    s = s.lower()
    s = s.replace("，", ",").replace("。", ".")
    s = s.replace(",", "") if re.search(r"\d,\d{3}", s) else s
    return re.sub(r"\s+", " ", _STRIP.sub("", s)).strip()


def _pinyin_seq(s: str) -> str:
    if not _PINYIN_OK:
        return ""
    return "".join(lazy_pinyin(s, style=Style.NORMAL))


def edit_distance_leq(a: str, b: str, k: int = 1) -> bool:
    """编辑距离是否 ≤k（经典 DP，词都不长，无需带剪枝）。"""
    if abs(len(a) - len(b)) > k:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        if min(cur) > k:
            return False
        prev = cur
    return prev[-1] <= k


def _latin_hit(source_norm: str, term: str) -> str | None:
    """拉丁词：精确包含 / 编辑距离≤1(len≥5且长度差≤1) / 相似度≥0.7
    (len≥5且长度差≤1)。返回放行依据，找不到返回 None。

    v2 教训（实测踩中）：ED≤1 对 4 字词太松（TRAE→trade/tree 误放）；
    相似度不带长度差门槛会把 WorkBuddyAI→workbuddy（0.90）误放。
    Claude≈Cloud 的相似度只有 0.727（匹配块 4 字符），阈值不能高于 0.7。"""
    t = re.sub(r"\s+", "", term)
    if not t:
        return None
    if term in source_norm or t in re.sub(r"\s+", "", source_norm):
        return "原文包含"
    tokens = set(re.findall(r"[a-z0-9\-\+\.]{3,}", source_norm))
    best: tuple[float, str] | None = None
    for tok in tokens:
        if tok == t:
            return "原文包含"
        if len(t) >= 5 and abs(len(t) - len(tok)) <= 1 and edit_distance_leq(t, tok, 1):
            return f"拼写近似（{tok}）"
        if len(t) >= 5 and abs(len(t) - len(tok)) <= 1:
            ratio = SequenceMatcher(None, t, tok).ratio()
            if best is None or ratio > best[0]:
                best = (ratio, tok)
    if best and best[0] >= 0.7:
        return f"拼写近似（{best[1]}，相似度 {best[0]:.2f}）"
    return None


def _cjk_hit(source: str, term: str) -> str | None:
    """中文词：直接包含 / 同音（拼音序列相等）。窗口滑过原文，
    窗口长度 = 候选词长度（±0，拼音不加长）。找不到返回 None。"""
    if term in source:
        return "原文包含"
    if not _PINYIN_OK:
        return None
    target = _pinyin_seq(term)
    if not target:
        return None
    n = len(term)
    for i in range(0, max(0, len(source) - n + 1)):
        window = source[i:i + n]
        if _CJK.match(window) and _pinyin_seq(window) == target:
            return f"同音（{window}）"
    return None


def resolve_term(source: str, term: str, *, title: str = "") -> str | None:
    """单个候选词能否归一到原文（或标题）。返回放行依据或 None。

    R26（2026-12-06）：加 title 作为兜底证据源。理由见 adjudicate 的
    文档串——摘要生成本来就带标题（summarize_batch.TEMPLATE_HEAD），
    判定却只认正文，两边口径冲突。
    """
    hit = _resolve_in(source, term)
    if hit:
        return hit
    if title:
        hit = _resolve_in(title, term)
        if hit:
            return f"{hit}（标题）"
    return None


def _resolve_in(source: str, term: str) -> str | None:
    """在单一文本里归一候选词。返回放行依据或 None。"""
    if not term:
        return None
    src_norm = _norm(source)
    if re.fullmatch(r"[\d.,，%‰万亿千百]+", term):
        # 数字：只做归一化精确匹配，不做近似
        return "原文包含（数字归一）" if _norm(term) in src_norm else None
    if _LATIN.fullmatch(term) or term.isascii():
        return _latin_hit(src_norm, term.lower())
    if _CJK.fullmatch(term):
        return _cjk_hit(source, term)
    # 混合词（如 Tab2Jump）：整词归一后包含，或拉丁部分近似
    if _norm(term) and _norm(term) in src_norm:
        return "原文包含"
    latin_part = _LATIN.search(term)
    if latin_part:
        return _latin_hit(src_norm, latin_part.group(0).lower())
    return None


# 编造点句子里的「质检员措辞」样板——剥离后才轮到真正的候选词。
# 不剥离的话「编造工具名」这种短语会被当成候选词去原文找（实测踩中）。
_BOILER_PREFIX = re.compile(
    r"^(编造|虚构|提到|出现|写了|写|未见|缺少|原文|摘要|数字|工具名|产品名|"
    r"人名|地名|名词|术语|参数|信息|内容|结论|疑似|可能|概括|总结)+"
)
_BOILER_SUFFIX = re.compile(
    r"(了|的|是|等|但|而|这款|这个|这种|那个|软件|工具|应用|名字|名称|"
    r"原文没有|原文未见|不在原文|没有出现|未出现|未提及)+$"
)


def _strip_boiler(run: str) -> str:
    prev = None
    while prev != run and run:
        prev = run
        run = _BOILER_PREFIX.sub("", run)
        run = _BOILER_SUFFIX.sub("", run)
        run = re.sub(r"^[了的是]+", "", run)
        run = re.sub(r"[了的是等]+$", "", run)
    return run


# 剥完样板后仍剩下的纯否定/指代词——不是候选词（实测踩中：
# CJK 贪婪切分把「原文没有」切成 run，剥完剩「没有」）
_STOP_TERMS = {"没有", "未见", "未出现", "未提及", "不存在", "缺少",
               "这个", "那个", "这些", "那些"}


def extract_terms(point: str) -> list[str]:
    """从一个编造点句子里提取候选词。

    优先级：引号词 > 「：」后内容 > 句内拉丁/数字 > 中文 run（剥样板）。
    中文 run 剥完样板后剩 2~8 字才算候选；全被剥光说明整句都是措辞，
    不产候选。
    """
    quoted = [m.group(1).strip() for m in _QUOTED.finditer(point)
              if len(m.group(1).strip()) >= 2]
    if quoted:
        return quoted

    scope = point.rsplit("：", 1)[-1] if "：" in point else point
    terms: list[str] = []
    seen: set[str] = set()

    def _add(t: str) -> None:
        t = t.strip(".,，")
        if t and t.lower() not in seen:
            seen.add(t.lower())
            terms.append(t)

    for m in _NUM.finditer(scope):
        _add(m.group(0))
    for m in _LATIN.finditer(scope):
        _add(m.group(0))
    for m in _CJK.finditer(scope):
        cleaned = _strip_boiler(m.group(0))
        if 2 <= len(cleaned) <= 8 and cleaned not in _STOP_TERMS:
            _add(cleaned)
    return terms


def split_points(problems: str) -> list[str]:
    """problems 自由文本拆成单个编造点。按分号/换行/编号切。

    编号 "." 只在后面不是数字时才切（"1. 摘要" 切，"8.0" 不切——
    实测踩中：'WorkBuddy 8.0' 被 "8." 拆成两半，候选词全废）。"""
    parts = re.split(r"[；;\n]+|\d+[、)]\s*|\d+\.(?!\d)\s*", problems or "")
    return [p.strip() for p in parts if p.strip()]


# 遗漏/概括/意思类编造点：说的是「摘要缺了什么」或「摘要歪了什么意思」
# 而不是「摘要多造了哪个词」，候选词天然在原文里，按包含规则放行方向
# 正好反了，或根本超出词面归一的能力范围（v2 实测踩中：'爬格子'扭曲
# 结论、'76 家'语义解读，词全在原文但确实该留人工）。
_OMISSION = re.compile(
    r"(摘要|总结|概述)[^；;\n]{0,30}?"
    r"(未提及|未提到|没有提到|遗漏|省略|仅概括|概括为|一笔带过|未覆盖|略过"
    r"|未体现|没有体现|未反映)"
    r"|(扭曲|曲解|歪曲|偷换|断章取义|过度概括|强加|而非|指的不是|指的是)"
)

# p4（2026-12-07）：**只**表示「摘要少写了东西」的那一类，不含「扭曲」。
# 口径修正：RAGAS 的 faithfulness 只算「被支持的断言比例」，遗漏属于
# coverage（摘要本来就该省略），不该让一条摘要因此进待复核。实测
# 23 条 suspect 的 53 个编造点里 22 个（41.5%）是这一类。
# 「扭曲/曲解」是真违规（distortion），绝不能跟着一起跳过——所以必须
# 和 _OMISSION 分开判，不能复用。
_OMISSION_ONLY = re.compile(
    r"(摘要|总结|概述)[^；;\n]{0,30}?"
    r"(未提及|未提到|没有提到|遗漏|省略|仅概括|概括为|一笔带过|未覆盖|略过"
    r"|未体现|没有体现|未反映)"
)


def adjudicate(source: str, problems: str, *, title: str = "",
               ignore_omission: bool = False) -> tuple[bool, str]:
    """规则复核一组编造点。

    返回 (all_pass, basis)：
    - all_pass=True：所有编造点的所有候选词都能归一到原文，可放行，
      basis 是逐点依据（写进 faith_note 留痕）
    - all_pass=False：存在无法归一的点，保持 suspect；basis 是残留点
    没有提取到任何候选词的点视为「规则无法判定」，不放行。

    R26：title 为可选兜底证据源。摘要在生成时就能看到标题
    （summarize_batch 的 TEMPLATE_HEAD 把「标题：xxx」给了模型），
    而此前判定只认正文——模型用标题里的游戏名写摘要，就必然被判
    「原文没有」。实测 82 条可投递 suspect 里，确定性校验（数字/引文/
    英文专名）的硬缺口从「仅正文 16 条」降到「正文+标题 3 条」，
    13 条纯粹是口径冲突造成的假阳性。

    p4（2026-12-07）：ignore_omission=True 时，「摘要未提及/省略」这类
    点**跳过而不是残留**——遗漏不属于忠实度（RAGAS 口径），摘要本来就
    该省略。默认 False 保留旧行为，避免影响已上线路径。
    扭曲/曲解类不受影响，仍然算违规。
    """
    points = split_points(problems)
    if not points:
        return False, "无编造点可复核"
    passed: list[str] = []
    residual: list[str] = []
    omitted: list[str] = []
    for point in points:
        if ignore_omission and _OMISSION_ONLY.search(point):
            omitted.append(point)
            continue
        if _OMISSION.search(point):
            residual.append(f"{point}（遗漏/概括类，规则不判）")
            continue
        terms = extract_terms(point)
        if not terms:
            residual.append(point)
            continue
        bases = []
        all_ok = True
        for t in terms:
            hit = resolve_term(source, t, title=title)
            if hit:
                bases.append(f"{t}：{hit}")
            else:
                all_ok = False
                break
        if all_ok:
            passed.append(f"{point} → {'；'.join(bases)}")
        else:
            residual.append(point)
    if residual:
        return False, "残留：" + "；".join(residual)
    basis = "规则放行（同音/近音归一）：" + "；".join(passed) if passed else "规则放行"
    if omitted:
        basis += f"；遗漏 {len(omitted)} 项不计入忠实度"
    return True, basis
