"""条目内容的结构化呈现（2026-12-05）。

设计原则（依据 docs/ima-markdown-rendering.md 的 ima 实测）：

- 表格 ✅ 保留 → 结构化字段（工具、步骤）用表格，比一句话塞进去清楚得多
- `**粗体**` ❌ 标记被剥掉 → 不能用来强调，靠标题和小节名区分
- `- 列表` ❌ 符号消失 → 并列项用「· 」前缀的独立段落
- 引用块 ✅ 保留 → 提示、说明用引用块
- 不空行的连续行会被拆开 → 段落之间必须空行

另外把「内部口径」改成「读者口径」：
- `[关键帧] 1) 「画面」：…「文字」：…` → 人话：「画面 1」+「画面上的文字」
- `依据：口播转录（已纠错）。以上摘要为模型归纳…` → 只在真的需要核对时留一句
"""

from __future__ import annotations

import re

from core.ocr_shape import (  # R31：帧级碎片收敛 + 术语释义 + 语义提炼
    annotate_terms, collapse_fragmented_words, frame_explanation, term_notes,
)

# ---------------------------------------------------------------- 关键帧

# 关键帧 OCR 的原始格式有两种（实测数据里两种都有）：
#   A) [关键帧] 1) 「画面」：描述
#      「文字」：文字1、文字2
#      [关键帧] 2) 「画面」：…
#   B) [关键帧] 画面：描述
#      文字：文字1、文字2
#      [关键帧] 画面：…
# 这个格式是给模型看的，人读起来别扭。转成：
#   画面 1
#   一段描述
#   画面上的文字
#   · 文字1
#   · 文字2
_KEYFRAME_SPLIT = re.compile(r"\[关键帧\]\s*(\d+)?\s*\)?")


def humanize_keyframes(text: str) -> str:
    """把关键帧 OCR 从模板格式改写成读者能扫的格式。

    两种源格式都要认（实测数据里两种都有）。
    """
    text = (text or "").strip()
    if not text or "[关键帧]" not in text:
        return text

    parts = _KEYFRAME_SPLIT.split(text)
    # parts = [前导, '1', 内容1, '2', 内容2, ...] 或 [前导, '', 内容1, '', ...]
    out: list[str] = []
    seq = 0
    for i in range(1, len(parts) - 1, 2):
        # 可选捕获组在没有序号时是 None（格式 B）
        num = (parts[i] or "").strip()
        body = parts[i + 1].strip()
        if not body:
            continue
        seq += 1
        label = num if num else str(seq)

        desc = ""
        words = ""
        # 格式 A：带引号的「画面」/「文字」
        m_desc = re.search(
            r"「画面」\s*[:：]\s*(.+?)(?=\n\s*\d*[.、)]?\s*「文字」|\Z)", body, re.S)
        m_words = re.search(
            r"「文字」\s*[:：]\s*(.+?)(?=\n\s*\d*[.、)]?\s*「画面」|\Z)", body, re.S)
        # 格式 B：不带引号的行首「画面：」「文字：」
        if not m_desc:
            m_desc = re.search(
                r"(?:^|\n)\s*(?:\d+[.、)]?\s*)?画面\s*[:：]\s*(.+?)"
                r"(?=\n\s*(?:\d+[.、)]?\s*)?文字\s*[:：]|\Z)", body, re.S)
        if not m_words:
            m_words = re.search(
                r"(?:^|\n)\s*(?:\d+[.、)]?\s*)?文字\s*[:：]\s*(.+?)"
                r"(?=\n\s*(?:\d+[.、)]?\s*)?画面\s*[:：]|\Z)", body, re.S)

        if m_desc:
            desc = m_desc.group(1).strip()
        if m_words:
            words = m_words.group(1).strip()
            # 【2026-12-05 修】OCR 有时把整个界面文字读成**一行**
            # （实测 890 字的一行）。正则捕获后不切，到后面再切就晚了——
            # 因为 items 只有一个元素，整段会被当成一条。**在捕获时就切**。
            if len(words) > 160:
                words = "\n".join(
                    words[i:i + 160].strip()
                    for i in range(0, len(words), 160)
                    if words[i:i + 160].strip()
                )
        desc = re.sub(r"^\d+[.、)]\s*", "", desc)
        if desc:
            out.append(f"画面 {label}")
            out.append("")
            # 画面描述本身也可能超长（实测：一整段英文界面文字被 OCR 成
            # 一行 527 字）——同样要切，而且切得更细（limit=160）。
            for piece in _wrap_long_item(desc, limit=160):
                out.append(piece)
                out.append("")
        if words and words.strip() != "无":
            # 「画面上的文字」本身常是 markdown 列表（- xxx / 1. xxx），
            # 而实测 ima 会剥掉列表符号 —— 渲染出来是一堆没有层次的行。
            # 统一改成「· 」前缀的独立段落。
            # R31：帧级碎片收敛。关键帧 OCR 把软件界面控件、指法图数字、
            # 节奏谱符号压成一列 token，逐条列出既读不懂又污染检索。
            # 命中时只保留可读文字，并给一句说明；同时把原文里的英文/
            # 专业术语抽成「术语速览」，避免「一略了之」看不懂。
            items, ui_note = collapse_fragmented_words(words)
            terms = term_notes(words) if ui_note else []
            if items or terms or ui_note:
                out.append("画面上的文字")
                out.append("")
                # R31：并列短项压成一行（全角空格分隔），别每条两行把
                # 条目拉成长条；超过 60 字的长项仍独立成段并按标点断行
                # （实测：一整张排行榜被压成一行 700 字就是一堵墙）。
                short = [it for it in items if len(it) <= 60]
                longs = [it for it in items if len(it) > 60]
                if short:
                    # 同样分批（≤240 字/行），别把并列项压成 400+ 字长行
                    row = ""
                    for it in short:
                        piece = f"· {annotate_terms(it)}"
                        if row and len(row) + len(piece) + 1 > 240:
                            out.extend([row, ""])
                            row = piece
                        else:
                            row = f"{row}　{piece}" if row else piece
                    if row:
                        out.extend([row, ""])
                for it in longs:
                    out.extend(_wrap_long_item(annotate_terms(it)))
                    out.append("")
                if terms:
                    out.append("术语速览")
                    out.append("")
                    out.append("　".join(f"· {t}" for t in terms))
                    out.append("")
                if ui_note:
                    # 语义提炼：无语义的单字符/控件名不占版面；有效记号
                    # 已在「术语速览」译出，这里再补一句人话说明这帧是什么。
                    # 一句到底，不堆符号、也不只甩一句「已略，看原图」。
                    expl, kind = frame_explanation(words)
                    out.append(
                        f"（本帧属{kind}：{expl}零散单字符、控件名与二维"
                        "标号无独立语义，未逐条列出；需精确位置请看原图）")
                    out.append("")
    if not out:
        return text
    return "\n".join(out).strip()


# ---------------------------------------------------------------- 一句话结论

def one_liner(summary: str, limit: int = 60) -> str:
    """抽「第一眼结论」：摘要的第一句完整话。

    R31（2026-12-06）用户定调：知识库是「替我消化」，不是「替我存档」；
    忘了内容或没时间看视频时，打开就要一看就懂。借鉴 Zettelkasten
    原子笔记（一卡一事、用自己的话）、NotebookLM 文献卡→永久卡分层：
    元信息表是**溯源用**，不该占第一屏。

    只认含句末标点的真摘要：图文 OCR 导读常是书名/控件名堆砌，没有
    句读，硬抽一句反而更糟——那种情况返回空，让「讲了什么」原位呈现。
    """
    text = re.sub(r"（模型归纳[^）]*）", "", (summary or "").strip()).strip()
    if not text or not re.search(r"[。！？]", text):
        return ""
    first = next((s.strip() for s in re.split(r"(?<=[。！？])", text)
                  if s.strip()), "")
    if not re.search(r"[一-鿿]", first) or len(first) < 8:
        return ""
    return first[:limit] + "…" if len(first) > limit else first


# ---------------------------------------------------------------- 步骤

# 要点里的有序前缀：「方法一：」「第一步」「1.」「①」
_STEP_PREFIX = re.compile(
    r"^(?:方法[一二三四五六七八九十\d]+|第[一二三四五六七八九十\d]+步|"
    r"\d+[.、)]|[①②③④⑤⑥⑦⑧⑨⑩])\s*[：:、.]?\s*"
)


def extract_steps(points: list[str]) -> list[str]:
    """从要点里识别出「操作步骤」。

    教程类内容的要点常常自带顺序标记（「方法一：…」「第一步…」），
    把它们单列成「步骤」小节，比混在要点里更好读。
    """
    steps = []
    for p in points:
        p = (p or "").strip()
        if not p:
            continue
        if _STEP_PREFIX.match(p):
            steps.append(_STEP_PREFIX.sub("", p).strip() or p)
    return steps


def split_step_title(step: str) -> tuple[str, str]:
    """把一步拆成「小标题 + 做法」。

    用户要求「步骤的编号与标题给每步起个小标题」。实测现有要点里已经有
    大量自带小标题的写法：
        「第一步创意裂变：用 nanobanana 将一张产品图…」
        「第一步：将资料放入 Workbody，使用老董选题提炼 skill…」
        「第二步拆分画面：按语义理解内容…」
    这些直接切出来就是「小标题 + 做法」，不用重跑摘要（重跑 2367 条要几小时）。

    切分点：序号前缀之后，第一个冒号（中英文都算）。没有冒号就
    「前半句是做法、没小标题」——此时从做法里再找一个短的名词短语当标题。

    返回 (小标题, 做法)。小标题可能为空（此时调用方显示「步骤 N」）。
    """
    step = (step or "").strip()
    if not step:
        return "", ""
    # 去掉序号前缀
    m = _STEP_PREFIX.match(step)
    if m:
        step = step[m.end():].strip()
    # 小标题 = 第一个冒号前的内容（限长，避免把整句当标题）
    for sep in ("：", ":"):
        if sep in step:
            head, tail = step.split(sep, 1)
            head = head.strip()
            tail = tail.strip()
            if head and len(head) <= 14 and tail:
                return head, tail
            # 冒号前太长 → 不是小标题，整段当做法
            break
    # 没有可用冒号：找第一个「，」前的短片段当标题
    for sep in ("，", ","):
        if sep in step:
            head, tail = step.split(sep, 1)
            head = head.strip()
            if head and len(head) <= 14 and tail.strip():
                return head, tail.strip()
            break
    return "", step


def steps_table(steps: list[str]) -> list[str]:
    """步骤表：小标题 + 做法。实测 ima 渲染表格。

    用户要求每步有小标题。存量要点里已经有一部分自带（「第一步创意裂变：…」），
    这里拆出来；没有的就用「步骤 N」当标题，不硬编。
    """
    if not steps:
        return []
    lines = ["| 步骤 | 做什么 | 怎么做 |", "|---|---|---|"]
    for i, step in enumerate(steps, 1):
        title, detail = split_step_title(step)
        title = title.replace("|", "｜") or f"步骤 {i}"
        detail = detail.replace("|", "｜").replace("\n", " ")
        lines.append(f"| {i} | {title} | {detail} |")
    return lines


# ---------------------------------------------------------------- 工具

def tools_table(tools: list[dict]) -> list[str]:
    """工具表：工具名 + 在这条里用它做什么。

    原来把所有工具挤进一句「A（用途）、B（用途）」，工具一多就成了一坨，
    读者扫不出「有哪几个工具、分别干什么」。
    """
    rows = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        use = str(t.get("use") or "").strip()
        rows.append((name, use or "—"))
    if not rows:
        return []
    lines = ["| 工具 | 在这条里用它做什么 |", "|---|---|"]
    for name, use in rows:
        lines.append(f"| {name.replace('|', '｜')} | {use.replace('|', '｜')} |")
    return lines


# ---------------------------------------------------------------- 精简

def compact_questions(questions: list[str], limit: int = 3) -> str:
    """「可能问到」压成一行。

    这三个问题的作用是**对齐检索措辞**（用户提问时更容易命中），
    不是给人读的。原来每个问题独占一段，3 个问题占 6 行——
    对一篇几千字的卷来说太占版面，压成一行更合适。
    """
    picked = [q.strip() for q in questions if q.strip()][:limit]
    if not picked:
        return ""
    return "　".join(picked)

# ---------------------------------------------------------------- 内容清洗

def _wrap_long_item(text: str, limit: int = 160) -> list[str]:
    """把一条超长的并列项拆成几段。

    实测：关键帧 OCR 里的一整张排行榜（表头 + 十几行数据）会被压成
    **一行** 700 字——渲染出来就是一堵没有层次的墙。按中文标点断，
    保留语义边界。
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return [f"· {text}"] if text else []
    pieces = [p for p in re.split(r"(?<=[，,、。；;])", text) if p.strip()]
    if len(pieces) <= 1:
        # 没有标点可断（表格数据连在一起）：按固定长度硬切，且**不加「· 」前缀**——
        # 这些是同一个单元格的碎片，加了前缀反而像一串并列项。
        return [text[i:i + limit].strip() for i in range(0, len(text), limit)
                if text[i:i + limit].strip()]
    out: list[str] = []
    buf = ""
    for piece in pieces:
        if len(buf) + len(piece) > limit and buf.strip():
            out.append(f"· {buf.strip()}")
            buf = ""
        buf += piece
    if buf.strip():
        out.append(f"· {buf.strip()}")
    return out


_HASHTAG = re.compile(r"[#＃][^\s#＃]+")


def short_title(title: str, limit: int = 80) -> str:
    """把过长的标题截断。

    实测：有些抖音收藏的**标题字段就是整段口播文案**——实测 seq=2184
    的标题是 518 字的完整文稿。整段塞进 `### {编号}｜{标题}` 后面，
    渲染出来是一堵墙，而且标题下面就是「讲了什么/要点/口播原文」，
    内容重复三遍。

    R26（2026-12-06）：先剥掉 # 话题标签再截断。抖音标题常是
    「文案 + #标签1 #标签2」，标签在条目里另有「标签」段完整列出，
    留在标题里只会把标题撑长、逼出省略号——实测一条 88 字标题里
    30 字是标签，读者第一眼看到的是「#珠改配饰 #手串搭配」而不是
    「这条讲了什么」。
    剥完若不足 10 字（标题本身就是一串标签），保留原文，否则会变成空标题。

    正文里本来就有全文，不会丢信息。
    """
    title = (title or "").strip()
    bare = _HASHTAG.sub(" ", title)
    bare = re.sub(r"[ \t]{2,}", " ", bare).strip(" ，,、。；;")
    # R28：门槛从 10 字降到 2 字。实测 342 条标题残留话题标签，全是
    # 「主体只有 7~9 字」的短标题——「这简直是个邪修#网站推荐 #CuFlow…」
    # 剥完只剩 7 字，被 10 字门槛挡住，于是三四个标签又回到标题行。
    # 只有「标题本身就是一串标签」（剥完为空）才退回原文。
    if len(bare) >= 2:
        title = bare
    # 收尾：单独一个 # 的残渣（`…教学 #`）也要清掉
    title = re.sub(r"\s*[#＃]+\s*$", "", title).strip()
    if len(title) <= limit:
        return title
    return title[:limit].rstrip() + "…"


def clean_body(text: str) -> str:
    """清洗正文里「ima 会剥掉格式」的那类写法。

    实测（docs/ima-markdown-rendering.md）：ima 会剥掉 `**粗体**` 的标记、
    `- ` 的列表符号、`---` 分隔线。这些内容主要来自**口播转录原文**——
    ASR 的输出里偶尔带这些符号（口播里念到「减号」「星号」「破折号」，
    或者视频里念的是列表）。原样灌进去，ima 渲染出来就是一堆没有层次的行。

    这里统一处理：
    - `- ` / `* ` / `+ ` 开头的行 → `· `（中点是普通文字，会被保留）
    - 单独一行 `---` / `***` / `___` → 删掉（会变空行）
    - `**xx**` / `*xx*` → `xx`（标记会被剥掉，留着只是噪音）

    注意：**不做**「把口播改写成通顺中文」这种加工——转录原文的价值就在于
    它是原话，改了就失去核对的意义。这里只动**排版符号**。
    """
    if not text:
        return ""

    out: list[str] = []
    for line in text.split("\n"):
        s = line.strip()
        # 分隔线：单独一行的 --- / *** / ___
        if s and len(s) >= 3 and set(s) <= set("-*_") and len(s) >= 3:
            out.append("")
            continue
        # 强调标记剥掉（**先剥强调，再处理列表符号**——
        # 反过来的话 `- **Role**: x` 会在列表分支提前 continue，
        # 粗体标记永远剥不掉，实测就漏在这一处）
        s = re.sub(r"\*\*([^*]{1,120})\*\*", r"\1", s)
        s = re.sub(r"(?<![*\w])\*([^*\n]{1,120})\*(?![*\w])", r"\1", s)
        # 列表符号 → 中点
        m = re.match(r"^([-*+])\s+(.*)$", s)
        if m:
            out.append(f"· {m.group(2)}")
            continue
        out.append(s)
    return "\n".join(out)
