"""内容形态判定（form-first routing）。

病根：``decide()`` 用 ``media_kind``（抓取时的快照）＋一套门槛判所有条目，
而 OCR / 转录 / 关键帧都是**后补**的。于是「证据还在排队」被当成「没有证据」：

    形态              条数   进主卷   进卷率
    V_SPEECH 有口播    2280    2001    87.8%
    V_FRAME  帧待抽     535       0     0.0%   ← 证据未到货，被判成没证据
    V_OCR    仅画面字   298      61    20.5%   ← 最大漏判池
    IMG_OCR  图片有字   236     144    61.0%
    IMG_NONE 图片无字    53       8    15.1%
    V_SILENT 抽完仍空     2       0     0.0%

本模块只回答一个问题：**此刻这条内容属于哪种形态**。不看 ``media_kind``
快照，按现算证据判。

三条硬约束：

1. **判据常量与卷层同源**。直接 import ``core.evidence`` 的
   ``MIN_SPEECH_CHARS=40`` / ``MIN_OCR_EVIDENCE=20``，不另立一套。
   两套门槛必然分叉（决策层 100 原始字 vs 卷层 20 有效字，实测夹缝 112 条，
   同一批条目两个相反结论），这是已经踩过五次的口径债。
2. **"还没查"与"查过了没有"严格分开**。``V_FRAME``（pending=True）不得写入
   任何终态判定，否则会像今天这样把 535 条正常条目钉死在待复核。
3. **纯函数**。不写库、不调 LLM、无副作用；贵的摘要另用 ``fingerprint()``
   节流，不与形态判定绑在一条链上。

对齐 RAGFlow Parser 的做法：先识别输入形态，再路由到对应解析器，统一输出
格式；parser 内部还按内容特征二次降级（纯文本 PDF 用 Naive 跳过 OCR/TSR/DLR）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from .evidence import (
    MIN_LABEL_ITEMS,
    MIN_OCR_EVIDENCE,
    MIN_SPEECH_CHARS,
    EvidencePack,
    fingerprint as evidence_fingerprint,
    ocr_evidence_chars,
    ocr_label_items,
    ocr_tag_items,
)
from .hallucination import effective_chars, strip_boilerplate

# 六形态 + 未知兜底
FORM_V_SPEECH = "V_SPEECH"    # 视频·有有效口播
FORM_V_OCR = "V_OCR"          # 视频·口播不足但有画面文字
FORM_V_FRAME = "V_FRAME"      # 视频·证据还在路上（关键帧未抽）
FORM_V_SILENT = "V_SILENT"    # 视频·抽过帧仍无文字
FORM_IMG_OCR = "IMG_OCR"      # 图片·有画面文字
FORM_IMG_NONE = "IMG_NONE"    # 图片·无文字
FORM_UNKNOWN = "UNKNOWN"      # media_kind 缺失/异常

FORMS: tuple[str, ...] = (
    FORM_V_SPEECH, FORM_V_OCR, FORM_V_FRAME, FORM_V_SILENT,
    FORM_IMG_OCR, FORM_IMG_NONE, FORM_UNKNOWN,
)

# 形态 → 中文说明（审计输出、卷头提示共用一套措辞）
FORM_LABELS: dict[str, str] = {
    FORM_V_SPEECH: "视频·有口播",
    FORM_V_OCR: "视频·仅画面文字",
    FORM_V_FRAME: "视频·关键帧未抽（证据待补）",
    FORM_V_SILENT: "视频·抽帧后仍无文字",
    FORM_IMG_OCR: "图片·有画面文字",
    FORM_IMG_NONE: "图片·无文字",
    FORM_UNKNOWN: "形态未知",
}

# 门槛分桶：给摘要节流用（指纹变了才值得重跑 LLM）
#
# 【R264 2026-12-19】桶标签改为**从阈值派生**，不再写死数字。
# 此前 `speech_bucket()` 里写死返回 "<40"、阈值却用 `MIN_SPEECH_CHARS`
# 常量 —— 两者分离。阈值一旦从 40 改成 50，40~49 的内容会被标成 "<40"，
# **标签说谎**，且会污染摘要节流指纹（同一内容改阈值前后得到不同标签 →
# 可能触发不该发生的重摘，或漏掉该发生的）。
#
# 现在：标签由阈值生成 → 元组常量**派生自标签函数** → 分桶函数也用同一份
# 标签。改阈值，三处（常量元组、分桶返回值、指纹内容）自动一致。
def _speech_bucket_labels() -> tuple[str, str, str, str]:
    """口播分桶标签（从当前阈值派生）。

    Returns:
        ("0", "<阈值", "<200", ">=200") —— 第二段随 `MIN_SPEECH_CHARS` 变。
    """
    return ("0", f"<{MIN_SPEECH_CHARS}", "<200", ">=200")


def _ocr_bucket_labels() -> tuple[str, str, str, str]:
    """画面文字分桶标签（从当前阈值派生）。

    Returns:
        ("0", "<阈值", "<100", ">=100") —— 第二段随 `MIN_OCR_EVIDENCE` 变。
    """
    return ("0", f"<{MIN_OCR_EVIDENCE}", "<100", ">=100")


SPEECH_BUCKETS = _speech_bucket_labels()
OCR_BUCKETS = _ocr_bucket_labels()


@dataclass(frozen=True)
class Form:
    """一条内容此刻的形态快照。

    speech_chars / ocr_chars 是**有效字**（已剔 ASR 幻觉句 / 图注水印），
    与卷层 ``has_verifiable_body()`` 用的是同一个数，可直接比对。
    """

    name: str
    speech_chars: int
    ocr_chars: int
    has_text: bool        # 此刻已有可核验正文
    pending: bool         # 证据仍在路上（不得写入终态判定）

    @property
    def label(self) -> str:
        return FORM_LABELS.get(self.name, self.name)


def speech_evidence_chars(text: Any = "", polished: Any = "") -> int:
    """口播有效字：纠错稿优先，剔掉 ASR 幻觉句后计字。

    与 ``faithfulness_check`` 的口播判据同源（同一个 ``strip_boilerplate``
    + ``effective_chars``）。whisper 会在静音段编「请不吝点赞 订阅 转发…」，
    不剔掉会让一条纯音乐被算成有 30 字口播。
    """
    raw = str(polished or "").strip() or str(text or "")
    if not raw:
        return 0
    return effective_chars(strip_boilerplate(raw)[0])


def classify(
    media_kind: Any,
    speech_chars: int,
    ocr_text: Any,
    keyframe_status: Any = "",
) -> Form:
    """按现算证据判形态。纯函数。

    Args:
        media_kind: 库里的快照字段，只在"怎么补证据"上起作用，不决定有无证据。
        speech_chars: ``speech_evidence_chars()`` 的结果。
        ocr_text: 原始画面文字（内部换算成有效字）。
        keyframe_status: ``''``/None 表示还没抽帧；其他值（done/failed/
            no_media/missing）都表示"已尝试过"。
    """
    ocr = ocr_evidence_chars(str(ocr_text or ""))
    # R70：标签清单是第三类证据源，与卷层 has_verifiable_body 同源同门槛
    # （「勾弦、揉弦、切音扫弦」这类词表过不了 20 字散文门槛，按条数判）
    has_labels = len(ocr_label_items(str(ocr_text or ""))) >= MIN_LABEL_ITEMS
    kind = str(media_kind or "").strip().lower()
    kf = str(keyframe_status or "").strip()

    if kind == "video":
        if speech_chars >= MIN_SPEECH_CHARS:
            return Form(FORM_V_SPEECH, speech_chars, ocr, True, False)
        if ocr >= MIN_OCR_EVIDENCE or has_labels:
            return Form(FORM_V_OCR, speech_chars, ocr, True, False)
        if not kf:
            # 关键帧没抽过 → 证据可能还在路上，不能判死
            return Form(FORM_V_FRAME, speech_chars, ocr, False, True)
        return Form(FORM_V_SILENT, speech_chars, ocr, False, False)

    if kind == "image":
        if ocr >= MIN_OCR_EVIDENCE or has_labels:
            return Form(FORM_IMG_OCR, speech_chars, ocr, True, False)
        return Form(FORM_IMG_NONE, speech_chars, ocr, False, False)

    # 非视频非图片：没有"补证据"的通道，只能按现有文字两分。
    # 不归到 V_FRAME——那会让它永远等一个永远不会来的关键帧。
    has_text = (speech_chars >= MIN_SPEECH_CHARS
                or ocr >= MIN_OCR_EVIDENCE or has_labels)
    return Form(FORM_UNKNOWN, speech_chars, ocr, has_text, False)


def from_row(row: Any) -> Form:
    """从 items 行（sqlite3.Row / dict）判形态。

    需要键：media_kind / ocr_text / keyframe_status / transcript_text（或
    text）/ polished。缺键按空处理——宁可判成"无文字"，也不抛异常打断批处理。
    """
    def _g(key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return ""

    text = _g("transcript_text") or _g("text")
    return classify(
        media_kind=_g("media_kind"),
        speech_chars=speech_evidence_chars(text, _g("polished")),
        ocr_text=_g("ocr_text"),
        keyframe_status=_g("keyframe_status"),
    )


def speech_bucket(n: int) -> str:
    """按有效口播字分桶（标签由阈值派生，见 _speech_bucket_labels）。"""
    zero, low, mid, high = SPEECH_BUCKETS
    if n <= 0:
        return zero
    if n < MIN_SPEECH_CHARS:
        return low
    if n < 200:
        return mid
    return high


def ocr_bucket(n: int) -> str:
    """按有效画面文字分桶（标签由阈值派生，见 _ocr_bucket_labels）。"""
    zero, low, mid, high = OCR_BUCKETS
    if n <= 0:
        return zero
    if n < MIN_OCR_EVIDENCE:
        return low
    if n < 100:
        return mid
    return high


def fingerprint(form: Form, keyframe_status: Any = "") -> str:
    """摘要/质检的节流键：形态不细，分桶更细，另带关键帧状态。

    用途：判定（纯函数、毫秒级）每轮全量重算；摘要（调 LLM、秒级）只在
    指纹变化时重跑。过去两者绑在一条 ``reason_codes`` 上，互相拖累。
    """
    return "|".join((
        form.name,
        speech_bucket(form.speech_chars),
        ocr_bucket(form.ocr_chars),
        str(keyframe_status or "").strip() or "none",
    ))


def decision_fingerprint(row: Any) -> str:
    """判定层的证据指纹：**任何判定输入变化都会变**（不分桶）。

    与上面 ``fingerprint()`` 的分工：那个是「值得为它重跑一次 LLM 吗」的粗桶；
    这个是「结论可能已经过期了吗」的精确哈希——判定本身是纯函数、毫秒级，
    宁可多算也不能漏算。

    三段拼成：

    1. ``core.evidence.fingerprint``（标题 + 纠错稿 + 原始稿 + 画面文字）
    2. 关键帧状态：抽过帧但没字，结论会从 ``EVIDENCE_PENDING`` 变成 ``V_SILENT``
    3. **判定读、但 1/2 里没有的事实**（R55，2026-12-08）——
       ``summary`` / ``keep_status`` / ``keep_score`` / ``keep_reason`` /
       ``media_kind`` / 有没有媒体。

    第 3 段为什么必须补：``decide()`` 的六个出口里有五个读它们——
      * ② ``score == -1`` → UNSCORED（读 keep_score）
      * ② 拒答/异常 → 读 keep_reason 措辞
      * ⑤ ``legacy == 'drop'`` → 读 keep_status
      * 形态判定 → 读 media_kind
      * 素材层出口 → 读 has_media（image_urls/cover_url）
      * 知识信号 → 读 summary（``body = transcript + summary``）
    漏任何一个都会出现「输入变了、结论不重算」的静默过期。实测证据：
    52 条 reason_codes 是 ``KNOWLEDGE_PRESENT`` 却 ``keep_score=-1``——
    按现行规则 ② 会把它拦成 UNSCORED，不可能到 ⑥，说明判定时有分、
    之后被改回 -1，而指纹没变所以从没重判。

    对齐 LlamaIndex ``IngestionPipeline`` 的做法：缓存键要覆盖「输入」与
    「处理输入的方式」，二者任一变化都不能复用旧结果。这里第 1/2 段是输入，
    第 3 段是「判定还会看哪些输入」——``policy_version`` 另由
    ``redecide_stale`` 单独比对，所以不再重复进哈希。
    """
    def _g(key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return ""

    text = str(_g("transcript_text") or _g("text") or "")
    pack = EvidencePack(
        uid="",
        title=str(_g("title") or ""),
        asr_polished=str(_g("polished") or ""),
        asr_raw=text,
        ocr_text=str(_g("ocr_text") or ""),
    )
    kf = str(_g("keyframe_status") or "").strip() or "none"

    media_kind = str(_g("media_kind") or "").strip().lower()
    has_media = bool(
        str(_g("image_urls") or "").strip()
        or str(_g("cover_url") or "").strip()
        or media_kind == "image"
    )
    score = _g("keep_score")
    # 【2026-12-18 R241】第 3 段补上「证据**充分性**判定结果」。
    # 起因：修了三个 OCR **解析**口径 bug（关键帧行内分段 / 版本号边界 /
    # 英文标签清单），改的是「同一份 OCR 原文怎么解析」——原文一个字没变，
    # 第 1/2 段的哈希自然不变，redecide_stale 于是不知道要重判，库里 3 条
    # 判定与现码漂移（Q139 红灯）。**解析结果也是判定读的事实**，必须进指纹。
    ocr_text = str(_g("ocr_text") or "")
    sufficiency = "\x1f".join((
        str(pack.effective_speech_chars),
        str(ocr_evidence_chars(ocr_text)),
        str(len(ocr_label_items(ocr_text))),
        str(len(ocr_tag_items(ocr_text))),
    ))
    verdict_inputs = "\x1f".join((
        str(_g("summary") or ""),
        str(_g("keep_status") or ""),
        "" if score in ("", None) else str(score),
        str(_g("keep_reason") or ""),
        media_kind,
        "1" if has_media else "0",
        sufficiency,
    ))
    tail = hashlib.sha1(verdict_inputs.encode("utf-8")).hexdigest()[:8]
    return f"{evidence_fingerprint(pack)}|{kf}|{tail}"
