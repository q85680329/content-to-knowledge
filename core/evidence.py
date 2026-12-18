"""证据包（Evidence Pack）：判定与生成必须看到同一份「原文」。

【R36 2026-12-08】证据充分性也在这里单源定义：
  has_verifiable_body(speech, ocr) 与 ocr_evidence_chars()
原先三处各自判：build_kb 用「导读字数」、selfcheck_abstain 同样用导读、
decision_policy 用「原始字符数 ≥200/100」。导读是**有损展示层**，它的
「句末标点收尾」规则会让「感觉声音突然变小 怎么办？？？」在问号处截断，
把后面的 1000 字教程全丢掉——实测 8 条干货被判无正文（3 条在 core/keep）。
证据判定必须看 L1 原文的有效字，不能拿展示层的字数当证据。


为什么需要（2026-12-07 用户指出「拿错原文判错摘要」）
------------------------------------------------------
现行链路里「原文」不是一个对象，而是三处各自拼出来的字符串：

  摘要生成  summarize_batch.pick_rows：`polished or text`（只有口播）
  忠实度判定 faithfulness_check.pick ：`polished or text`（只有口播）
  确定性校验 grounding.check        ：`title + source`（口播 + 标题）

三者不一致就会互相判错，实测到的四种形态：

  A. 图文条目：真正的原文是 `items.ocr_text`（画面上写的教程步骤/榜单），
     口播只有一两句开场白。摘要是 no_body（空），判定却拿口播当原文
     → 有干货的图文条目永远进不了知识库，也永远「不可判定」。
     实测 117 条 image+OCR>500 的条目里，只有 19 条摘要有正文。
  B. 截断：判定只喂前 12000 字，摘要覆盖全文 → 后半段信息被判「编造」。
  C. 职责越界：ASR 把「十佳」听成「释迦」，摘要照抄，判定却判
     「编造人名」。实测「本世纪世界电影十佳」条：原文逐字有
     「释迦个人的观点」，LLM 仍判编造（附录 9.4% 的编造点属此类）。
  D. 遗漏当编造：摘要省略细节被判不忠实（实测 41.5% 的编造点是
     「摘要未提及…」）。RAGAS 的 faithfulness 只算「被支持的断言比例」，
     遗漏属于 coverage，不该进忠实度。

本模块负责：
  build_pack()        从库里取齐全部真实证据（标题/话题/口播纠错稿/
                      原始 ASR/画面 OCR/分段摘要）
  render_for_judge()  按预算分块渲染，每块标来源与效力
  render_for_writer() 给摘要生成用（与 judge 同源，避免两边口径漂移）
  full_source()       不截断的合并证据，供规则层做机械回溯
  fingerprint()       证据指纹：判定/生成各记一份，对不上就说明
                      「证据源已变」，不是「摘要编造」

设计约束
--------
- 纯标准库 + core 内部模块，不引新依赖、不调模型。
- 不改任何数据库状态（只读连接）。
- 预算受 ollama num_ctx 约束：中文约 1 字 1 token，证据总量压在
  ~11000 字以内，给指令与输出留余量。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, field

_IMG_MARK = re.compile(r"^\[图\s*\d+[^\]]*\]$")

# 证据预算（字）。判定 prompt 还有约 1200 字指令 + 600 字摘要，
# num_ctx=16384，留 20% 余量给 tokenizer 的偏差（中英混排 1.2~1.5 token/字）。
BUDGET_TITLE = 300
BUDGET_ASR = 7200
BUDGET_OCR = 2400
BUDGET_CHUNKS = 800

# OCR 的有效汉字占比低于这个值，判为「机械编号/图形」（拼豆图纸、谱面
# 编号那种）。这类文本对语义判定只有干扰，压到 240 字只作存在性证明。
OCR_MIN_CJK_RATIO = 0.18
OCR_NOISE_LIMIT = 240

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# ---------------------------------------------------------------- 证据充分性（单源）
# 判定「这条有没有可核验正文」的唯一口径，供 build_kb / selfcheck_abstain /
# shadow_decision 共用。不要再拿 ocr_lead()（有损展示层）的字数当证据。
MIN_SPEECH_CHARS = 40    # 与 faithfulness_check.NO_SPEECH_MIN_CHARS 相等
MIN_OCR_EVIDENCE = 20    # L1 原文有效字下限（OCR 本就短，比口播宽松）


def ocr_evidence_chars(ocr: str) -> int:
    """L1 原文里「实质画面文字」的有效字数——判证据用，不是展示用。

    与 ocr_lead() 同源清洗（去图注/水印/单字装饰/重复行），但**不做**
    「在最后一个句末标点收尾」：那是 L2 展示规则，遇到标题式问号
    （「感觉声音突然变小 怎么办？？？」）会提前截断，丢掉后面的教程。
    实测 8 条干货因此被判无正文，其中 3 条已进 core/keep 主卷。

    【R56 2026-12-08｜A】``[关键帧]`` 的「画面」段是**模型写的叙述**，不是
    画面上的字。此前整段计入证据，实测 3083 条关键帧条目里 616 条靠它才过
    20 字门槛（真画面文字 <20），其中 308 条已判进主卷、45 条完全靠它进主卷。
    ``core.keyframe_text.onscreen_only`` 只留「文字/字幕要点」段，是同一件事
    的读取侧拆分。接在这里而不是判定层：判定层、卷层 ``has_verifiable_body``、
    质检 ``faithfulness_check`` 三处共用本函数，改一处三边同时生效——这个项目
    已经因为「同一条内容两个结论」踩过五次口径分叉。

    非 ``[关键帧]`` 格式（图片 OCR）原样返回：那本来就是真实画面文字。
    """
    if not ocr:
        return 0
    from core.hallucination import effective_chars
    from core.keyframe_text import onscreen_only
    from core.textutil import _CJK, _EN_FUNCTION_WORD

    ocr = onscreen_only(ocr)

    raw = [ln.strip() for ln in ocr.splitlines()
           # 「[图 NN.jpg]」是图注；「[关键帧失败] …」是**处理故障留痕**，
           # 不是画面上的字。混进来会把「OperationalError: database is locked」
           # 数成 37 字证据——实测 9 条 failed 条目里 7 条靠这行撑起「有正文」，
           # 技术故障被当成内容，是最典型的假证据。
           if ln.strip()
           and not ln.strip().startswith("[图 ")
           and not ln.strip().startswith("[关键帧失败]")]
    if not raw:
        return 0
    cjk_total = sum(len(_CJK.findall(ln)) for ln in raw)
    kept = [ln for ln in raw if _CJK.search(ln)] if cjk_total >= 6 else raw[:]
    if cjk_total >= 6 and len(kept) > 1:
        kept = [ln for ln in kept
                if not (len(ln) == 1 and not any(c in "。！？；，、：" for c in ln))]
    if cjk_total == 0:  # 纯英文：只认含功能词的可读句子，水印/碎片不算证据
        kept = [ln for ln in kept if _EN_FUNCTION_WORD.search(ln)]
    seen: set[str] = set()
    uniq = []
    for ln in kept:
        if ln in seen:
            continue
        seen.add(ln)
        uniq.append(ln)
    return sum(effective_chars(x) for x in uniq)


def has_verifiable_body(speech_chars: int, ocr_text: str) -> bool:
    """口播有效字 ≥40，或画面文字有效字 ≥20，或画面标签清单 ≥3 个 → 有可核验正文。

    标签清单 = 中文标签（ocr_label_items）+ 英文/数字标签（ocr_tag_items），
    两者都是「条数」形态的 L1 真实画面文字。
    """
    return (speech_chars >= MIN_SPEECH_CHARS
            or ocr_evidence_chars(ocr_text) >= MIN_OCR_EVIDENCE
            or len(ocr_label_items(ocr_text)) >= MIN_LABEL_ITEMS
            or len(ocr_tag_items(ocr_text)) >= MIN_LABEL_ITEMS)


# ---------------------------------------------------------------- 标签清单证据（R70）
# 背景：弹奏/动作演示类视频的知识在手上不在嘴上——口播只有技巧名词（20~50 字），
# 指法动作 OCR 抓不到，而关键帧字幕恰恰是一列技巧名：
#   「勾弦、揉弦、切音扫弦」「2.无头滑音 12.推弦 23.打弦」「拍正脸、要低头、高角度」
# 有效字 8~15，过不了 20 字散文门槛，于是结构性判「无可核验正文」
# （实测 73 条 alive suspect 里 24 条吉他相关全部如此，2026-12-11）。
#
# 注意这与 R56 关掉的东西性质不同：R56 砍的是 [关键帧]「画面」段的**模型叙述**
# （自由文本，可以编）；标签清单是「文字」段的 **L1 真实画面文字**，只是形态
# 是词表不是散文。判据：≥3 个互不相同的 2~6 字、含 ≥2 个汉字的标签——
# 门槛取「清单感」而不取字数，因为词表的信息密度按条数算不按字数算；
# 去重天然杀掉重复水印（@杰克绳结×3 → 1 个）。

MIN_LABEL_ITEMS = 3

# 标签切分面：字幕/标题里常用的分隔符（不含小数点，「2.无头滑音」整段剥编号）
_LABEL_SEG_SPLIT = re.compile(r"[、，。；：！？\s/|·（）()「」『』\[\]-]+")
_LABEL_NUM_PREFIX = re.compile(r"^\d{1,2}[.、)）]\s*")


def ocr_label_items(ocr: str) -> list[str]:
    """画面文字里的「标签清单」：≥2 个汉字的 2~6 字短词，去重保序。

    判证据用，与 ocr_evidence_chars（散文有效字）平行——词表的证据形态
    是条数不是字数。非关键帧格式（图片 OCR）同样适用：图上的品牌词表/
    步骤词表是同一种 L1 证据。
    """
    if not ocr:
        return []
    from core.keyframe_text import onscreen_only

    out: list[str] = []
    for seg in _LABEL_SEG_SPLIT.split(onscreen_only(ocr)):
        seg = seg.strip().lstrip("@#").strip()
        seg = _LABEL_NUM_PREFIX.sub("", seg).strip()
        if not (2 <= len(seg) <= 6):
            continue
        if len(_CJK_RE.findall(seg)) < 2:
            continue
        if seg not in out:
            out.append(seg)
    return out


# ── 英文/数字型标签清单（R241，2026-12-18）────────────────────
# R70 的中文标签清单只认「≥2 个汉字」，英文标签于是被
# ``ocr_evidence_chars`` 的 ``_EN_FUNCTION_WORD`` 过滤整段杀掉：
# 吉他指法表「Amaj9 / C#m7 / Aadd9」这类**真实画面文字**算成 0 字
# → 条目被判「正文无可核验内容」→ 白进人工队列
# （实测 32 条，其中 30 条已归卷；用户点名的「分享一些好听的和弦」是其一）。
#
# 标签的证据形态是**条数**不是字数（R70 的结论），英文同理。
# 判据保守，宁可漏抓：
#   ① 单行单 token（不含空格）
#   ② 长度 2~12
#   ③ 以字母开头
#   ④ 满足其一：
#      (a) 含数字（Amaj9 / C#m7 / Aadd9 / SATA3.0）
#      (b) 长度 ≤4 且为 Title Case（Am / Dm / Au / Pr 这类短标签）
#      这样排除全大写水印/品牌名（PRIVATE / MATEUS / AKHIL）与普通英文单词
#      （About / Chrome / Codex / Gemini / Microsoft —— 它们都是 Title Case，
#      但长度 ≥5；用「≤4」把两类分开）
_EN_TAG = re.compile(r"^[A-Za-z][A-Za-z0-9#&.\-]{1,11}$")


def ocr_tag_items(ocr: str) -> list[str]:
    """画面文字里的「英文/数字标签清单」，与 ``ocr_label_items`` 平行。

    只取「文字」段（同 ``ocr_label_items``），「画面」段的模型叙述不算。
    """
    if not ocr:
        return []
    from core.keyframe_text import onscreen_only
    from core.textutil import _EN_FUNCTION_WORD

    out: list[str] = []
    for ln in onscreen_only(ocr).splitlines():
        seg = ln.strip().strip("：:，,。.、|-")
        if not seg or " " in seg or not _EN_TAG.match(seg):
            continue
        if _EN_FUNCTION_WORD.search(seg):
            continue
        has_digit = any(c.isdigit() for c in seg)
        title_case = seg[0].isupper() and seg[1:].islower()
        if not (has_digit or (title_case and len(seg) <= 4)):
            continue
        if seg not in out:
            out.append(seg)
    return out


# 处理故障留痕的前缀。它们落进 items.ocr_text，但**不是画面上的字**。
OCR_FAIL_PREFIXES = ("[关键帧失败]", "[关键帧异常]")
# 摘要生成层的「有材料」门槛，与 MIN_OCR_EVIDENCE 同值但含义不同：
# 这里问的是「有没有可喂给模型的文字」，不是「能不能当证据」。
MIN_OCR_INPUT = MIN_OCR_EVIDENCE


def clean_ocr_input(ocr: str) -> str:
    """给**摘要生成**用的画面文字：只剔掉处理故障留痕，其余原样保留。

    与 ``ocr_evidence_chars`` 的分工必须分清，否则会互相拆台：

    - ``ocr_evidence_chars`` 是**判定口径**，它用 ``onscreen_only`` 把
      ``[关键帧] 「画面」`` 这一段模型叙述也砍掉——判定只认画面上真实存在的字。
    - 本函数是**生成口径**。生成恰恰需要那段视觉描述，砍了它，图文条目就只能
      靠标题猜（那是 Z 类幻觉的来源）。所以这里只删故障行。

    【2026-12-10】此前 summarize_batch 直接用 ``len(ocr) >= 20`` 判「有画面文字」，
    而 ``[关键帧失败] ValueError: 抽帧为空`` 正好 25 字，过线后被当成正文喂进
    模型，产出「画面文字仅显示部署时遇到关键帧抽取失败的报错信息」这种摘要——
    系统故障被写成了视频内容。判定层早已返回 0，是挑选条件没跟上。
    """
    if not ocr:
        return ""
    kept = [
        line.rstrip() for line in ocr.splitlines()
        if line.strip() and not line.strip().startswith(OCR_FAIL_PREFIXES)
    ]
    return "\n".join(kept).strip()

_TAG_RE = re.compile(r"#([^\s#]{1,24})")


def _clean_asr(text: str | None) -> str:
    """口播证据先剔掉已知 ASR 幻觉句。

    2026-12-07：58 条正文里混着「请不吝点赞 订阅 转发 打赏支持明镜与点点
    栏目」（whisper 在纯音乐/静音段编的）。这段进证据包有两个坏处：
    ① 质检员看到它会认为「摘要里写『引导观众点赞订阅』是有原文支撑的」，
    实际那是幻觉；② 占掉本已紧张的证据预算。
    只删黑名单精确命中的串，不猜着删（core.hallucination.strip_boilerplate）。
    """
    if not text:
        return ""
    from core.hallucination import strip_boilerplate

    cleaned, _ = strip_boilerplate(text)
    return cleaned.strip()


@dataclass
class EvidencePack:
    uid: str
    title: str = ""
    author: str = ""
    hashtags: str = ""
    asr_polished: str = ""
    asr_raw: str = ""
    ocr_text: str = ""
    media_kind: str = ""
    transcript_status: str = ""
    chunks: list[str] = field(default_factory=list)
    fingerprint: str = ""

    # ---- 派生 ----
    @property
    def ocr_is_noise(self) -> bool:
        text = self.ocr_text.strip()
        if len(text) < 120:
            return True
        cjk = len(_CJK_RE.findall(text))
        return cjk / max(1, len(text)) < OCR_MIN_CJK_RATIO

    @property
    def has_ocr(self) -> bool:
        return bool(self.ocr_text.strip())

    @property
    def asr_text(self) -> str:
        """纯口播文本（纠错稿优先，回退原始 ASR）。**不回退画面文字**。

        与 ``primary_text()`` 的区别就是这一条：primary_text 是「摘要取材
        该看哪段原文」（无口播时用画面文字），asr_text 是「这段视频到底
        有没有口播」。
        """
        if self.asr_polished.strip():
            return self.asr_polished
        return self.asr_raw

    @property
    def effective_speech_chars(self) -> int:
        """剔除 ASR 幻觉句后，**口播**还剩几个有效字（不算空白标点）。

        正文只有一句幻觉时这里接近 0——此时摘要必然是从标题猜的，
        忠实度无从判定，不能判 ok（见 faithfulness_check.NO_SPEECH_MIN_CHARS）。

        【2026-12-18 修】此前这里算的是 ``primary_text()``，而 primary_text
        在无口播时会**回退到画面文字**——于是图文条目的「口播有效字」其实
        是 OCR 字数。实测 4 条无转录的图文条目被判「口播有效字 0」（判定时
        口径不同）与「口播有效字 161」（现码口径），同一个事两套数。
        而且这与 ``core.forms.speech_evidence_chars()``（只算口播，被 5 个
        审计脚本与 build_kb 的形态判定共用）**口径不一致**——同一概念两处
        表述，必然分叉。现统一为「只算口播」，与 forms 同源。
        需要「口播优先、无口播用画面文字」的取材长度请用 effective_body_chars。
        """
        from core.hallucination import effective_chars

        return effective_chars(self.asr_text)

    @property
    def effective_body_chars(self) -> int:
        """取材长度：口播优先，无口播则用画面文字（= 旧 effective_speech_chars）。

        与 ``effective_speech_chars`` 的分工：前者答「摘要该依据多少字原文」，
        后者答「这条视频有没有口播」。两者混用就会把 OCR 字数当口播字数。
        """
        from core.hallucination import effective_chars

        return effective_chars(self.primary_text())

    def primary_text(self) -> str:
        """摘要生成时真正该依据的正文：口播优先，无口播则用画面文字。

        这是给 writer 用的口径——它目前**没有**接进 summarize_batch
        （图文摘要链路属 G3，待用户拍板），这里先提供，接的时候只换一行。
        """
        if self.asr_polished.strip():
            return self.asr_polished
        if self.asr_raw.strip():
            return self.asr_raw
        return self.ocr_text

    def basis(self) -> str:
        """人类可读的证据构成，写进 faith_note。"""
        parts = []
        if self.title.strip():
            parts.append("标题")
        if self.hashtags:
            parts.append("话题")
        if self.asr_polished.strip():
            parts.append("口播纠错稿")
        elif self.asr_raw.strip():
            parts.append("口播原始")
        if self.has_ocr:
            parts.append("画面文字(噪音)" if self.ocr_is_noise else "画面文字")
        if self.chunks:
            parts.append(f"分段摘要x{len(self.chunks)}")
        return "+".join(parts) or "无"


def _compact_ocr(text: str) -> str:
    """把画面文字里的「编号/单字墙」压掉，保留有语义的行（保守，不重写）。

    OCR 是 L0 证据，不能改字——这里只做**折叠**：连续 ≥6 行都是
    「≤6 字且无汉字」的碎片（拼豆图纸的 H2/29/G7、谱面的 A12）时，
    折成一行「…（此处 N 行编号/单字略）」。含汉字或较长的行原样保留，
    顺序与用词一律不动。判定只需要知道「这段是画面编号不是文案」。
    """
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if not run:
            return
        if len(run) >= 6:
            out.append(f"…（此处 {len(run)} 行编号/单字略）")
        else:
            out.extend(run)
        run.clear()

    for line in lines:
        body = line.strip()
        if (
            body
            and not _IMG_MARK.match(body)
            and len(body) <= 6
            and not _CJK_RE.search(body)
        ):
            run.append(body)
            continue
        flush()
        out.append(line)
    flush()
    return "\n".join(ln for ln in out if ln.strip())


def _clip(text: str, limit: int) -> tuple[str, bool]:
    text = (text or "").strip()
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def build_pack(conn: sqlite3.Connection, uid: str) -> EvidencePack | None:
    """取齐一条的全部证据。条目不存在返回 None。"""
    row = conn.execute(
        """
        select i.uid, i.title, i.author, i.ocr_text, i.media_kind, i.transcript_status,
               t.text as asr_raw, t.polished as asr_polished
        from items i
        left join transcripts t on t.uid = i.uid and t.status = 'ok'
        where i.uid = ?
        """,
        (uid,),
    ).fetchone()
    if not row:
        return None
    pack = EvidencePack(
        uid=row["uid"],
        title=(row["title"] or "").strip(),
        author=(row["author"] or "").strip(),
        asr_polished=_clean_asr(row["asr_polished"]),
        asr_raw=_clean_asr(row["asr_raw"]),
        ocr_text=(row["ocr_text"] or "").strip(),
        media_kind=row["media_kind"] or "",
        transcript_status=row["transcript_status"] or "",
    )
    pack.hashtags = " ".join(dict.fromkeys(_TAG_RE.findall(pack.title)))
    try:
        rows = conn.execute(
            "select summary from summary_chunks where uid=? order by idx", (uid,)
        ).fetchall()
        pack.chunks = [str(r["summary"]).strip() for r in rows if str(r["summary"]).strip()]
    except sqlite3.OperationalError:
        pack.chunks = []
    pack.fingerprint = fingerprint(pack)
    return pack


def fingerprint(pack: EvidencePack) -> str:
    """证据指纹：各证据源**长度 + 内容哈希**拼一起再哈希。

    用途：生成时记一份、判定时记一份。两份不一致说明摘要看到的原文
    与判定看到的不是同一份（例如纠错稿被 force 重跑改过），此时判
    「编造」是错误的——正确结论是「证据源已变，需重生成」。
    """
    h = hashlib.sha1()
    for part in (pack.title, pack.asr_polished, pack.asr_raw, pack.ocr_text):
        h.update(str(len(part)).encode())
        h.update(hashlib.sha1(part.encode("utf-8")).digest())
    return h.hexdigest()[:12]


def full_source(pack: EvidencePack) -> str:
    """不截断的合并证据，供规则层机械回溯（同音/逐字检索）。

    为什么规则层要用全量而不是渲染后的片段：LLM 只看到前 N 字，
    它报的「原文没有」经常是「我没看到」。规则层拿全量检索一遍，
    命中就放行——这是对截断与漏看最便宜的兜底。
    """
    parts = [pack.title, pack.author, pack.asr_polished, pack.asr_raw, pack.ocr_text]
    return "\n".join(p for p in parts if p)


def render_for_judge(pack: EvidencePack) -> str:
    """给质检员的分块证据。每块标来源与效力，并显式声明截断。

    显式声明截断是关键：不写「原文共 N 字，只展示前 M 字」，模型会
    把没看到的部分当成「原文没有」——这是 SOURCE_LIMIT 时代最常见的
    误判来源（实测 3 条超长正文、1 条被误判）。
    """
    blocks: list[str] = []

    title, cut = _clip(pack.title, BUDGET_TITLE)
    if title:
        # R32（2026-12-07）：作者必须出现在证据里。摘要的 prompt 里本来就
        # 带着 author（summarize_batch TEMPLATE 的 {author}），质检时却不给，
        # 于是「摘要写了作者名」被判 fabricated_entity——实测 25 条里 3 条
        # 全是这个误判（12%）。信息在 items.author，属元数据，不是正文。
        blocks.append(
            "【证据 1｜标题（用户/平台写的，生成摘要时已提供）】\n"
            + (f"作者：{pack.author}\n" if pack.author else "")
            + title
            + ("\n（标题过长已截断）" if cut else "")
        )

    if pack.asr_polished.strip():
        body, cut = _clip(pack.asr_polished, BUDGET_ASR)
        blocks.append(
            "【证据 2｜口播纠错稿（摘要生成时的正文输入）】\n"
            + body
            + (f"\n（正文共 {len(pack.asr_polished)} 字，此处只展示前 {BUDGET_ASR} 字；"
               "未展示部分不算「原文没有」）" if cut else "")
        )
        if pack.asr_raw.strip() and pack.asr_raw.strip() != pack.asr_polished.strip():
            raw, cut_r = _clip(pack.asr_raw, 1200)
            blocks.append(
                "【证据 3｜原始语音识别（未纠错，仅追溯 ASR 同音错字）】\n"
                + raw
                + (f"\n（原始共 {len(pack.asr_raw)} 字，已截断）" if cut_r else "")
            )
    elif pack.asr_raw.strip():
        body, cut = _clip(pack.asr_raw, BUDGET_ASR)
        blocks.append(
            "【证据 2｜口播原始转录（尚未纠错）】\n"
            + body
            + (f"\n（正文共 {len(pack.asr_raw)} 字，已截断）" if cut else "")
        )

    if pack.has_ocr:
        limit = OCR_NOISE_LIMIT if pack.ocr_is_noise else BUDGET_OCR
        ocr, cut = _clip(_compact_ocr(pack.ocr_text), limit)
        head = "【证据 4｜画面文字 OCR（画面/图片上的字，生成摘要时未提供）】"
        if pack.ocr_is_noise:
            head += "\n（机械编号或图形占比高，信息量低，只作存在性参考）"
        blocks.append(head + "\n" + ocr + ("\n（已截断）" if cut else ""))

    if pack.chunks:
        joined = "\n".join(f"第{i + 1}段：{c}" for i, c in enumerate(pack.chunks))
        text, cut = _clip(joined, BUDGET_CHUNKS)
        blocks.append(
            "【证据 5｜分段小结（长文摘要由此合并而来，是二手概括）】\n"
            + text + ("\n（已截断）" if cut else "")
        )

    if not blocks:
        return "（本条没有任何可用证据）"
    return "\n\n".join(blocks)


def render_for_writer(pack: EvidencePack) -> str:
    """给摘要生成用的证据（与 judge 同源）。

    目前 summarize_batch 仍只用口播（图文链路是 G3，待拍板）。
    这里先定好口径，接入时换一行即可——两边同源才不会互相判错。
    """
    parts = []
    title, _ = _clip(pack.title, BUDGET_TITLE)
    if title:
        parts.append(f"标题：{title}")
    body, cut = _clip(pack.primary_text(), BUDGET_ASR)
    if body:
        parts.append("正文：\n" + body + ("\n（已截断）" if cut else ""))
    if pack.has_ocr and not pack.asr_polished.strip():
        ocr, cut = _clip(_compact_ocr(pack.ocr_text), BUDGET_OCR)
        parts.append("画面文字：\n" + ocr + ("\n（已截断）" if cut else ""))
    return "\n\n".join(parts)
