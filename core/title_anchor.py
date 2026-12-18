"""标题锚点：标题是用户自己写的，比 ASR 转录可靠，用它防错误扩散。

背景（2026-12-07 用户连举四例）：
  - 标题「20 个开源工具」→ ASR「这二四个」→ 纠错改成「2 个」→ 摘要照抄
  - 标题「世界电影十佳」→ ASR「释迦个人」→ 摘要造出「释迦个人」这个人名
  - 标题「75 家大模型」→ 摘要写成「75 家厂商」
  - 标题「剪映 Adult Skill」→ 摘要写成「剪映插件」

开源对标（2026-12-07 联网核实；同日更正三处错误断言，详见
output/self-audit-20261207.md）：
  L1 解码期偏置：本项目**已在用** faster-whisper 原生 initial_prompt +
     config/hotwords.txt（transcribe_batch.py:65-81,255-260），无需换模型；
     但它是全局静态热词，不是逐条视频的 per-item biasing。
     FunASR SeACo-Paraformer / NeMo TurboBias 更强，代价是换整套 ASR 栈。
  L2 确定性替换：**本模块没做**（只生成只读 prompt 提示，不改任何字）；
     transcript_clean.py 是规则清洗，也不是拼音/别名替换 → 此层实际缺失。
  L3 LLM 纠错：polish_transcript.py 已有 + 锚点约束 + 原文兜底，但缺
     「错误预检测」与「答案验证」两阶段（RLLM-CF, arXiv 2505.24347）。
更正：此前写的「ASR-EC 实测零样本 CER 12%→20%+」**数字无出处，已作废**。
  ASR-EC（EMNLP 2025 Industry Track）实际结论是：prompting 无效、会给本来
  正确的内容引入新错误；finetuning 仅对部分 LLM 有效；**多模态增强
  （音频+文本联合）效果最好、为 SOTA**。RLLM-CF 消融：简单提示使 CER
  5.06%→53.10%，加预检测 8.19%、CoT 7.05%、迭代 4.89%、验证 4.69%。
  →「不能直接整段 prompt 纠错」这个方向仍成立，但依据换成上述两篇；
  本项目完全没有落地「多模态增强 / 逐断言验证」这一层。

本模块只做两件只读的事：
  1. title_anchor_line()：生成注入纠错 prompt 的锚点提示，明确「禁止改动」
  2. title_conflicts()：比对标题数字/专名与纠错稿，返回冲突（供检测报告用）
绝不写库、绝不自动改正文——扩散防护靠「提示 + 人工可见」，不靠猜测式替换。
"""

from __future__ import annotations

import re

# 只盯「显著」数字：≥2 位阿拉伯数字，或带万/k 的量词。
# 一位数（3D、6 倍、第 3 集）噪声太大，不进锚点——实测 3D 会被
# numeric 归一当成数字、50万被展开成 500000 造成假冲突。
_SIGNIFICANT_NUM = re.compile(r"\d{2,}(?:\.\d+)?(?:\s*[万kK])?")

# 中文数量词：只收「榜单/排名」类（十佳、十大、五大），
# 不收「一条/一个/四大场景」这类普通量词——实测后者全库 300+ 条全是噪声。
# 【2026-12-07 左边界】中文没有天然词边界，纯字面正则会把「九三|大阅兵」
# 切成「三大」、把「第八十|大」切成「十大」，再报「数量词缺失」——但该条
# 正文 402 字、摘要 50 字都完整，「九三」在正文写作「9 月 3 号」，是日期
# 不是数量词。加负向后顾：数量词的数字部分前面不得紧挨另一个数字/数词字符。
# 实测只挡掉这类跨词串，全库 6 条真「三大」与十佳/五大/十大全保留。
_CN_QUANTITY = re.compile(
    r"(?<![〇零一二三四五六七八九十百千万两0-9０-９第])(?:十|五|三|七|八|九|百)\s*[大佳]"
)

# 标题里出现、但不应被当作英文专名的常见词
_STOPWORDS = {
    "the", "and", "for", "with", "how", "why", "you", "your",
    "com", "www", "http", "https", "app", "vlog", "tips", "top",
}


def title_numbers(title: str) -> list[str]:
    """取标题里显著的数字 token（≥2 位或带量词）。"""
    if not title:
        return []
    out: list[str] = []
    for m in _SIGNIFICANT_NUM.finditer(title or ""):
        t = m.group(0).strip()
        if t and t not in out:
            out.append(t)
    return out[:10]


def title_named_entities(title: str) -> list[str]:
    """取标题里的英文专名（≥3 字母，含大小写混合/连字符/点号）。"""
    if not title:
        return []
    words = re.findall(r"[A-Za-z][A-Za-z0-9._+\-]{2,}", title)
    seen: list[str] = []
    for w in words:
        w = w.strip(".,;:!?()[]")
        if len(w) >= 3 and w not in seen and w.lower() not in _STOPWORDS:
            seen.append(w)
    return seen[:12]


def title_quantity_words(title: str) -> list[str]:
    """取标题里的中文数量词（十佳/五大…），这些是 ASR 最容易听错的专名。"""
    return list(dict.fromkeys(m.group(0) for m in _CN_QUANTITY.finditer(title or "")))[:8]


def title_anchor_line(title: str) -> str:
    """生成注入纠错 prompt 的锚点段；无锚点返回空串。

    措辞按开源实践（RLLM-CF / Whisper 后处理模板）：明确角色边界、
    保留数字与专名、无法确定就返回原文、禁止把参考资料写进输出。
    """
    nums = title_numbers(title)
    names = title_named_entities(title)
    quant = title_quantity_words(title)
    if not (nums or names or quant):
        return ""
    parts = []
    if nums:
        parts.append("标题里出现的数字：" + "、".join(nums))
    if quant:
        parts.append("标题里的数量词：" + "、".join(quant))
    if names:
        parts.append("标题里的产品/专名：" + "、".join(names))
    return (
        "【标题锚点·不要输出】" + "；".join(parts)
        + "\n（标题是用户自己写的，比语音识别可靠。这些数字、数量词与专名必须"
        + "原样保留：禁止改数值、禁止换成别的写法、禁止把它们听成的错字当成正文。"
        + "正文若听成别的音，按标题写法纠正；无法确定就保留原文。"
        + "绝对不要把这段提示写进你的输出。）\n"
    )


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=旧实现残留；真相源 title_conflicts()
def title_name_conflicts(title: str, body: str) -> list[str]:
    """标题英文专名在正文/摘要里没出现（仅供参考，不算错误）。

    视频标题常带设备型号、歌名、hashtag，这些本来就不一定出现在口播里；
    实测全库扫出 200 条，绝大多数是这类噪声。所以从主冲突口径里拆出来。
    """
    if not title or not body:
        return []
    return [n for n in title_named_entities(title)
            if n.lower() not in body.lower()][:10]


def title_conflicts(title: str, body: str) -> list[str]:
    """检测「标题数字被正文改小/改写」——真正的错误扩散信号。

    口径（2026-12-07 二次收紧）：单纯「标题数字没在正文出现」噪声极大——
    集数（342期）、设备型号（sa360）、Star 数本来就不在口播里，实测 629 条
    几乎全是这类。真正有害的是 20→2 这种**同一个数字被写成另一个值**。

    判据：标题里的 ≥2 位数字 T，在正文里找到「数值不同但位数/形态接近」
    的数字（T 的首位或前缀相同、或位数减一），才报。例如 20 vs 2、
    75 vs 7、1990 vs 199。中文数量词（十佳→释迦）单独报，因为那是
    专名级错误、没有可比数字。
    """
    if not title or not body:
        return []
    # 【2026-12-07】先抹掉「复合数字串」（4-2-3-1 阵型、433-4、16v16 这类
    # 连字符/破折号连接的整体）。否则它们会被拆成 4/2/3/1 单独参与比较：
    # 实测摘要「4-2-3-1 战术板」的 '2' 被配成标题 24 的截断 → 报
    # 「标题写 24，摘要写成 2」。那不是改写，是阵型写法。
    body_flat = re.sub(r"\d+(?:\s*[-–—vV]\s*\d+)+", " ", body or "")
    # 正文数字允许一位数：20→2 的「2」必须能抓到，否则漏掉最典型的案例
    body_nums = list(dict.fromkeys(
        m.group(0) for m in re.finditer(r"\d+(?:\.\d+)?(?:\s*[万kK])?", body_flat)))
    hits = []
    for token in title_numbers(title):
        core = token.rstrip("万kK").strip()
        if not core or not core.isdigit() or len(core) < 2:
            continue
        if token in body:
            continue
        for bn in body_nums:
            b = bn.rstrip("万kK").strip()
            if not b or not b.isdigit() or b == core:
                continue
            # 只认「截断/加零」：短的一方必须是长的一方的**前缀**，且位数差正好 1
            # （20→2、75→7、1990→199、20→200）。
            # 【2026-12-07 收紧】原来还允许「首位数字相同」（core[0]==b[0]），
            # 这条把**两个不同的数**全配成冲突：15/16、23/24、26/27 全部互配。
            # 实测 8 条 title_conflict **全是它造的**：
            #   标题「#FIFA23 …#eafc24」的 24 去配摘要的 FIFA 23；
            #   标题「帧数暴涨60+」的 60 去配游戏名「战地6」的 6；
            #   标题「…16v16…叫你15个朋友」的 15 去配 16；
            #   标题「EAFC26/27」的 26 去配 27；
            #   标题「第155期」的 155 去配正文里的「1700+ 应用」。
            # 这些都是同一条视频里并存的**不同量纲**数字，不是改写。
            if len(b) < len(core):
                if len(core) - len(b) != 1 or not core.startswith(b):
                    continue
                # 短数字若在标题里本就独立出现，说明摘要取的是标题里**另一个**
                # 数字（「战地6」的 6 是标题自带的），不是把 60 截断成 6。
                if re.search(rf"(?<!\d){re.escape(b)}(?!\d)", title):
                    continue
            else:
                if len(b) - len(core) != 1 or not b.startswith(core):
                    continue
            hits.append(f"{token}→{bn}")
            break
    for token in title_quantity_words(title):
        if token not in body and token.replace(" ", "") not in body.replace(" ", ""):
            hits.append(f"数量词「{token}」缺失")
    return list(dict.fromkeys(hits))[:10]
