"""把关键帧 OCR 拆成「画面描述」与「画面上的字」。

**为什么需要这个模块**

``items.ocr_text`` 里以 ``[关键帧]`` 开头的内容，是 ``generate_video_keyframes``
交给 qwen3.5-vision 的两段输出拼起来的：

    [关键帧] 1)「画面」：一个穿着红色外套的人正在折叠一条牛仔裤。
             2)「文字」：TOMMY HILFIGER

「画面」是**模型自己写的叙述**，「文字」才是画面上的字。``core.evidence.
ocr_evidence_chars`` 把两者一起数，于是模型描述被当成画面文字计入证据——
实测 2741 条里约 250~300 条的「有正文」完全靠描述撑着（那条牛仔裤的真实
画面文字只有两个品牌名，有效字 45 全来自描述）。

**为什么在读取侧拆、不改生成侧**

改生成侧要动 schema（多一列）或换格式（存量 2741 条还是旧格式），两者都得
迁移 + 重启守护；而读取侧纯函数零成本、两条链路（决策层 ``core.forms`` 与
卷层 ``has_verifiable_body``）本来就共用 ``ocr_evidence_chars``，改一处两边
同时生效，不会又制造一次口径分叉。生成侧改成规范格式仍推荐，但不急。

**格式实测（2026-12-08，2741 条）**

    ] 1) 「画面」   1826 条      [关键帧] 画面：      620 条
    ] 1. 「画面」    216 条      帧] 1)「画面」       188 条
    无「文字」段      29 条      含「字幕要点」         8 条

所以标记必须支持：行首 / 换行 / ``|`` 分隔、``1)`` ``1.`` ``1）`` 编号、
``「」`` 括号可有可无、``：`` 冒号可有可无。

**边界**：非 ``[关键帧]`` 格式的文本（图片 OCR 的 ``[图 01.jpg]``）原样返回，
本模块不猜、不改写。
"""
from __future__ import annotations

import re

KEYFRAME_PREFIX = "[关键帧]"
FAILED_PREFIX = "[关键帧失败]"

# 这些段算「画面上的字」。「字幕要点」也是内容（很多无口播视频只有字幕），
# 而「画面」是模型叙述，不属于画面文字。
_TEXT_KINDS = frozenset({"文字", "字幕要点", "字幕"})
_KINDS = "画面|文字|字幕要点|字幕"

# 写法 A：带「」括号的标记（覆盖 1826 + 216 + 188 + 部分 620 条）
_BRACKET = re.compile(rf"[「\"']\s*(?:{_KINDS})\s*[」\"']")
# 写法 B：裸标记，必须落在段首（行首 / 换行 / | 之后），可带 1) 1. 1）编号
_BARE = re.compile(
    rf"(?:\A|[\n|])\s*(?:\d{{1,2}}\s*[).、）]\s*)?"
    rf"[「\"']?\s*({_KINDS})\s*[」\"']?\s*[：:]?"
)
# 写法 C：行内编号标记（前面有内容，不是行首）。
#
# 2026-12-18 实测（_diag_r241c.py）：生成侧常把两段挤在一行——
#   「[关键帧] 1) 「画面」：… 2) 「文字」：…」
# 写法 B 的段首约束让第 2 段的标记不被识别，于是整段「文字」被归进描述侧，
# 真实画面文字全丢 → ``ocr_evidence_chars`` 判 0 → 87 条条目的证据失真，
# 其中 74 条现状有效字=0、修好后 >0（合计 +4417 字）。这些条目被
# 「正文无可核验内容」规则分支直接判 suspect，白进人工队列。
#
# 启用条件：**已经识别到编号式段首标记**（1) / 2. / 1））。编号序列是生成侧的
# 强结构信号，正文里几乎不会出现「2) 「文字」：」这种写法；没有编号标记时
# 仍走段首约束，避免把正文里的「文字」两个字错当成分段点。
# 前置断言 (?<=[^\s\n|]) 保证它是行内（前面有实际内容），不会与写法 B 重复。
_INLINE_NUM = re.compile(
    rf"(?<=[^\s\n|])\d{{1,2}}\s*[).、）]\s*[「\"']?\s*({_KINDS})\s*[」\"']?\s*[：:]?"
)
_NUMBERED = re.compile(r"\s*\d{1,2}\s*[).、）]")
_EMPTY = re.compile(r"^[\s|｜]*$")
_NONE_WORD = re.compile(r"^(?:无|無|没有|暂无)[。.、,，\s]*$")
_LEAD_PUNCT = " \t|｜：:，,、。"


def is_keyframe_text(text: str | None) -> bool:
    """这段 OCR 是不是关键帧格式（含失败标记）。"""
    return (text or "").lstrip().startswith((KEYFRAME_PREFIX, FAILED_PREFIX))


def split(text: str | None) -> tuple[str, str]:
    """拆成 ``(画面描述, 画面上的字)``。非关键帧格式返回 ``("", 原文)``。

    关键是**不丢字**：拿不准的段落归到描述侧（不进证据），但原文仍完整留在
    ``items.ocr_text`` 里，卷面展示与人工复核都能看到。
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    if raw.startswith(FAILED_PREFIX):
        return raw[len(FAILED_PREFIX):].strip(), ""
    if not raw.startswith(KEYFRAME_PREFIX):
        return "", raw
    body = raw[len(KEYFRAME_PREFIX):].strip()

    # 先用「段首裸标记」：它同时兼容带括号的写法，且要求标记落在段首，
    # 不会把正文里的「文字」两个字错当成分段点。只有在段首一个都没找到时，
    # 才退回「括号标记」兜底（标记被写在句子中间的少数条目）。
    marks = list(_BARE.finditer(body))
    # 【2026-12-18】段首标记带编号时，允许行内编号标记作为分段点。
    # 见 _INLINE_NUM 的说明：单行「1) 画面：… 2) 文字：…」格式此前会把
    # 「文字」段整段归进描述侧，导致真实画面文字被丢弃（实测 87 条）。
    if marks and any(_NUMBERED.match(m.group(0)) for m in marks):
        extra = [m for m in _INLINE_NUM.finditer(body)
                 if not any(abs(m.start() - x.start()) < 4 for x in marks)]
        if extra:
            marks = sorted(marks + extra, key=lambda m: m.start())
    if not marks:
        marks = list(_BRACKET.finditer(body))
    if not marks:
        # 有 [关键帧] 前缀却一个标记都没有：整段当描述，证据记 0。
        return body, ""

    desc: list[str] = []
    onscreen: list[str] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        seg = body[m.end():end].strip().strip(_LEAD_PUNCT)
        if not seg or _EMPTY.match(seg) or _NONE_WORD.match(seg):
            continue
        # 标记本身决定归属：带括号时 group(1) 有值，裸标记同理。
        kind = m.group(1) if m.groups() else ""
        if not kind:
            kind = re.search(_KINDS, m.group(0)).group(0)  # type: ignore[union-attr]
        (onscreen if kind in _TEXT_KINDS else desc).append(seg)
    return "\n".join(desc).strip(), "\n".join(onscreen).strip()


def onscreen_only(text: str | None) -> str:
    """只留画面上的字。非关键帧格式原样返回（图片 OCR 全是真文字）。"""
    if not is_keyframe_text(text):
        return (text or "").strip()
    return split(text)[1]


def describe_only(text: str | None) -> str:
    """只留画面描述（卷面展示「画面里有什么」时用）。"""
    if not is_keyframe_text(text):
        return ""
    return split(text)[0]
