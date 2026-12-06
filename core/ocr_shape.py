"""识别「图形化内容被 OCR 压成一维字符流」的情况。

2026-12-05 用户反馈：知识库里的吉他谱排版不对，原文是

    制谱：ABCC吉他
    6
    8
    B
    6
    ...

原因不是我们排版错，而是 **OCR 的固有限制**：六线谱/指板图/拼豆图纸/
流程图这类内容，图形是二维的（横轴是时间、纵轴是弦/行/列），而 OCR
按「从上到下逐行」输出，把二维结构压成了一列单字符。

**关键结论：行列对应关系一旦丢失就不可恢复。** 就算把这串字符排成一行
也读不出谱——「哪个数字在哪根弦、哪个小节」这个信息已经没了。
所以正确的处理不是「修排版」，而是：

1. 识别出这类内容；
2. **不把乱码当成正文呈现**（读者看到的是一串无法解读的字符，
   比不给还糟——它会污染 ima 的语义检索）；
3. 明确标注「图形内容，文字流已失真，请看原图」，把原图内嵌在正文里
   （原图是唯一保真的载体）。

**必须按图分段判定**（2026-12-05 实测）：一条收藏常有多张图，可能
「图 1、图 2 是可读文字，图 3 是谱面」。整段统计会被那张谱面带崩——
实测 seq=1558「年度商品企划策略表」前两张图有 166 行可读句子，
第三张是 410 行符号流；整段判定把整条误判成图形，那条文字内容
（月份、节日、折扣策略）就白白丢了。

误判成本不对称：把正常文字误判成图形 → 少给了正文（还能看原图）；
把图形误判成正常文字 → 往知识库灌乱码（污染检索，且不可逆）。
所以判据要偏保守：只在**特征很强**时才判为图形。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 制谱/指板/谱类专有字符：TAB 谱的弦名（E A D G B e），品格数字
_TAB_CHARS = set("EADGBeadgbrh")

# 明显的非文字行：纯数字、纯符号
_SYMBOL_LINE = re.compile(r"^[\s\d\-–—/()（）\[\].,、·+*=#|~^]+$")
# 带连音/渐变记号的行：7—9-11、9-11、9-7
_TIE_LINE = re.compile(r"^\d+\s*[—–\-]\s*\d+(?:\s*[—–\-]\s*\d+)?$")

# 「标签：值」行：信息图档案卡的典型特征（如「绰号：爵爷」「场上司职：前锋」）
_LABEL_VALUE = re.compile(r"^[^：:]{1,14}[：:]\s*\S")

# 「短行列表」：连续的短行（≤6 字、无标点）——并排栏的候选
_SHORT_ROW = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9]{1,6}$")
# 「年份区间」：1974-1978 / 2006-2014
_YEAR_RANGE = re.compile(r"^(19|20)\d{2}\s*[-–—]\s*(19|20)?\d{2}$")

# 图注分隔：[图 01.jpg]
_FIG_SPLIT = re.compile(r"(\[图\s*\d+\s*\.\s*[a-zA-Z0-9]+\])")


@dataclass
class GraphicBlock:
    """一段（一张图对应的）OCR 文本的判定结果。"""

    label: str              # "[图 01.jpg]"
    text: str               # 该段的原始文本
    is_graphic: bool
    kind: str               # 谱面 / 图示 / 表格 / 未知
    confidence: str         # high / medium / low
    avg_len: float = 0.0    # 平均行长（判定主指标）


@dataclass
class OcrShape:
    """一次 OCR 输出的形状判定（整体 + 分段）。"""

    is_graphic: bool                  # 整条是否属于「图形内容」
    kind: str
    confidence: str
    blocks: list[GraphicBlock] = field(default_factory=list)

    @property
    def graphic_blocks(self) -> list[GraphicBlock]:
        return [b for b in self.blocks if b.is_graphic]

    @property
    def text_blocks(self) -> list[GraphicBlock]:
        return [b for b in self.blocks if not b.is_graphic]


def _strip_fig_labels(text: str) -> list[str]:
    """去掉「[图 01.jpg]」这类图注行。"""
    return [
        line.strip()
        for line in (text or "").split("\n")
        if line.strip() and not re.match(r"^\[图\s*\d+", line.strip())
    ]


def _has_parallel_lists(lines: list[str]) -> bool:
    """是否存在「并排两栏」的文本痕迹。

    原图里左右并排的两栏，OCR 后变成**上下两个连续短行列表**，
    长度相近、位置相邻。检测到就说明原图有并排结构，
    对应关系已丢（这是不可恢复的信息）。

    两种信号：
    1. 两段相邻的短行列表，长度差 ≤1、各 ≥3 行；
    2. 一段年份区间列表紧跟一段短名称列表（队名 ↔ 年份）。
    """
    n = len(lines)
    # 找所有「短行列表」的连续段
    runs: list[tuple[int, int]] = []   # (起, 止) 半开区间
    start = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if _SHORT_ROW.match(s):
            if start is None:
                start = i
        else:
            if start is not None and i - start >= 3:
                runs.append((start, i))
            start = None
    if start is not None and n - start >= 3:
        runs.append((start, n))

    # 信号 1：两个相邻的列表段，长度相近
    for a, b in zip(runs, runs[1:]):
        if b[0] - a[1] <= 2 and abs((a[1] - a[0]) - (b[1] - b[0])) <= 1:
            return True

    # 信号 2：年份区间列表 + 相邻的名称列表
    for i, ln in enumerate(lines):
        if not _YEAR_RANGE.match(ln.strip()):
            continue
        # 从 i 往前后各看一段年份
        j = i
        while j < n and _YEAR_RANGE.match(lines[j].strip()):
            j += 1
        years = j - i
        if years < 3:
            continue
        # 前一段或后一段有相近长度的短名称列表
        for k in range(max(0, i - years - 2), min(n, j + years + 2)):
            seg = [lines[t].strip() for t in range(k, min(n, k + years))]
            if len(seg) == years and all(_SHORT_ROW.match(s) for s in seg) \
                    and not all(_YEAR_RANGE.match(s) for s in seg):
                return True
    return False


def _classify_lines(lines: list[str]) -> tuple[bool, str, str, float]:
    """对一段文本行做判定，返回 (is_graphic, kind, confidence, 平均行长)。

    **主指标是平均行长**（2026-12-05 实测得出的判据）：
    正常段落的行长在 10~60 字；图形/表格被 OCR 压扁后，每行只剩
    1~3 个字符（谱面的一格数字、表格的一个单元格）。
    实测 185 条图文条目里 53 条（29%）平均行长 < 6——这不是个别现象。

    用行长当主指标的好处：**不依赖内容语义**。之前的判据（有没有可读
    句子、有没有 TAB 弦名）都会漏判——实测 seq=822「弗格森资料卡」
    有大量可读中文句子（生日、绰号、战术标签），但它是**图示**
    （八向雷达图 + 队徽横排 + 椭圆散落的战术标签），版面关系全丢，
    按「有可读句子」判就会漏掉。
    """
    if not lines:
        return False, "", "", 0.0
    lengths = [len(ln) for ln in lines]
    avg = sum(lengths) / len(lengths)

    singles = [ln for ln in lines if len(ln) <= 2]
    single_ratio = len(singles) / len(lines)

    # 单字符行里绝大多数是「谱字符」（数字 / 弦名）
    tabish = [ln for ln in singles if ln in _TAB_CHARS or ln.isdigit()]

    # 连音记号（7—9-11 / 9-11）——谱面独有
    ties = [ln for ln in lines if _TIE_LINE.match(ln)]

    # TAB 谱的弦名列（T A B 竖排）
    has_tab_header = any(ln in ("T", "A", "B", "TAB", "tab") for ln in lines)

    # 可读句子行数（≥3 字且含中文/英文词）
    word_lines = [ln for ln in lines
                  if len(ln) >= 3 and re.search(r"[一-鿿A-Za-z]{2,}", ln)]

    graphic = False
    kind = ""
    confidence = "low"

    # —— 判定 1：被压扁的纯符号流（谱面）——
    # 特征：单字符行占绝大多数，且几乎全是数字/弦名。
    if single_ratio >= 0.55 and len(tabish) >= max(5, len(singles) * 0.7):
        graphic = True
        confidence = "high"
        kind = "谱面" if (ties or has_tab_header) else "图示"

    # —— 判定 2：整体行长极短 ——
    # 吉他谱、拼豆图纸、指板图这类：整段被拆成一列单字符。
    if not graphic and len(lines) >= 8 and avg < 4.0:
        graphic = True
        confidence = "high"
        kind = "谱面" if (ties or has_tab_header) else "图示"

    # —— 判定 3：TAB 弦名 + 连音 ——
    if not graphic and has_tab_header and ties:
        graphic = True
        confidence = "medium"
        kind = "谱面"

    # —— 判定 4：图示/表格——有可读句子，但版面关系丢了 ——
    # 特征：行长中等偏短（每行是一个「标签」或「标签：值」的粘连），
    # 且内容像「枚举/对照」而不是连续句子。
    # 判据：平均行长 < 12（正常段落 10~60，但图示是 4~12），
    #       且单字符行占比不低（说明内容被拆成一个个碎片）。
    if not graphic and len(lines) >= 10 and 4.0 <= avg < 12.0 and single_ratio >= 0.25:
        graphic = True
        confidence = "medium"
        kind = "图示"

    # —— 判定 5：完全无句子的符号流 ——
    if not graphic and len(lines) >= 10 and not word_lines and single_ratio >= 0.4:
        graphic = True
        confidence = "medium"
        kind = "图示"

    # —— 判定 6：标签值枚举表（信息图的「档案卡」）——
    # 实测 seq=822「弗格森资料卡」：行都是完整中文短语（「绰号：爵爷」
    # 「场上司职：前锋」），单字符行只有 13%，前面的判据全都漏掉了。
    # 但它是**图示**——八向雷达图、4 个队徽横排、战术标签散落在椭圆里，
    # 左右栏的对应关系已丢（「圣米伦」对应 1974 还是 1978？从 OCR 读不出）。
    #
    # 判据：大量「标签：值」的行 + 几乎没有真正的句子（句子 = 有标点
    # 或 ≥10 字的连续叙述）。这正是「档案卡 / 资料表」的文本特征。
    if not graphic and len(lines) >= 12:
        colon_rows = sum(1 for ln in lines if _LABEL_VALUE.match(ln))
        long_sentences = sum(1 for ln in lines
                             if len(ln) >= 12 or ln.endswith(("。", "！", "？", "；")))
        if colon_rows >= 6 and long_sentences <= len(lines) * 0.15:
            graphic = True
            confidence = "medium"
            kind = "图示"

    # —— 判定 7：并列配对列表（信息图的并排栏）——
    # 实测 seq=822 图 02 的结构（这是它最强的特征）：
    #     17 圣米伦      21 1974-1978
    #     18 阿伯丁      22 2006-2014
    #     19 苏格兰国家队 23 2019-2021
    #     20 曼联        24 1986-2013
    # 两个**长度相同、位置相邻**的短列表 = 原图里左右并排的两栏，
    # 它们的对应关系靠视觉位置，OCR 后彻底丢失（「圣米伦」配 1974 还是
    # 别的？从文字读不出来）。
    # 判据：存在两段连续的短行列表，长度相近（差 ≤1）、行数 ≥3。
    if not graphic and len(lines) >= 12 and _has_parallel_lists(lines):
        graphic = True
        confidence = "medium"
        kind = "图示"

    # —— 判定 8：设备面板 / 软件界面（R29）——
    # 实测 Maag EQ4 那条（seq=418）的第 2 张图：32 行、平均行长 8.0，
    # 单字符行只占 15%，前 7 条判据全过不了，于是 `10 / maag / 2.5kHz /
    # OFF / AUDIO / PEAK` 整段丝印被当正文灌进知识库。
    #
    # 这类内容的特征是**旋钮丝印 + 少量说明文字混排**：单独看每行都「像字」，
    # 合起来却没有句子结构。判据用面板标号的密度（_is_panel_token）：
    # 无中文、无空格、≤5 字或「数字+单位」——正常叙述不会产生这种行。
    if not graphic and len(lines) >= 12:
        panel = sum(1 for ln in lines if _is_panel_token(ln))
        if panel >= 8 and panel >= len(lines) * 0.25:
            graphic = True
            confidence = "medium"
            kind = "界面/面板"

    return graphic, kind, confidence, avg


# 关键帧格式：`[关键帧] 1) 「画面」：…` / `[关键帧] 画面：…`
# （两种都实测存在，见 core/entry_format.py 的人话化逻辑）
_KEYFRAME_SPLIT = re.compile(r"\[关键帧\]\s*(\d+)?\s*\)?")


def split_by_figure(text: str) -> list[tuple[str, str]]:
    """把 OCR 文本切成 (图注, 该图文本) 段。

    **两种切分都要认**：
    1. 图文条目：`[图 01.jpg]` —— 一张图一段；
    2. 视频关键帧：`[关键帧] 1) 「画面」：…` —— 一帧一段。

    只认第 1 种的话，**视频关键帧的图形识别从来没生效过**
    （吉他谱/雷达图的关键帧会被原样灌进知识库）。这正是实测发现的：
    `render_ocr` 对关键帧文本返回空提示。

    两种格式同时出现时，按位置顺序切（先遇到哪个用哪个）。
    """
    text = text or ""
    has_fig = bool(_FIG_SPLIT.search(text))
    has_kf = bool(_KEYFRAME_SPLIT.search(text))
    if not has_fig and not has_kf:
        return [("", text)]

    # 统一成一个切分模式：两种图注都是「行首的 [xxx]」
    marker = re.compile(
        r"^\s*(?:\[图\s*\d+\s*\.\s*[a-zA-Z0-9]+\]|\[关键帧\][^\n]*)",
        re.M)
    parts = marker.split(text)
    if len(parts) < 3:
        # 只有一个图注（没有分隔成多段）→ 整段算一节
        return [("", text)]
    # parts = [前导, 图注1, 内容1, 图注2, 内容2, ...]
    #
    # **图注行必须留在内容里**（不能丢）：关键帧的「画面：…」「文字：…」
    # 就在图注那一行上，丢了就解析不出画面描述。
    # 图文条目的 `[图 01.jpg]` 是纯标记，丢掉没关系——但保留也无害。
    out: list[tuple[str, str]] = []
    pending_label = ""
    for part in parts:
        if not part:
            continue
        stripped = part.strip()
        is_marker = (
            (stripped.startswith("[图 ") and stripped.endswith("]"))
            or stripped.startswith("[关键帧]")
        )
        if is_marker:
            pending_label = stripped
            # 关键帧：图注行本身就是「画面：…」的开头，要留在内容里
            if stripped.startswith("[关键帧]"):
                out.append((pending_label, part))
                pending_label = ""
            continue
        out.append((pending_label, part))
        pending_label = ""
    return out


def _is_panel_token(line: str, panel_mode: bool = False) -> bool:
    """图形段里的一行是不是「面板丝印 / 界面标号」。

    只服务 readable_head（图形块专用），所以可以按形状判、不必担心误杀
    正文：无中文 + 无空格 + （长度≤5 或「数字+单位」）。
    实测正例：SUB、OFF、AUDIO、maag、一、10、160Hz、2.5kHz、40Khz。
    实测反例（必须保留）：Standard tuning、EADGBE、Drop D、= 120、4/4。

    panel_mode（R29）：整段已被判定为「界面/面板」时放宽——
    - 纯大写英文 3~8 字（SIGNAL / LEVEL / PEAK / TRIM / GAIN / BYPASS）是丝印；
    - 带斜杠的 IN/OUT、DRY/WET 也是丝印；
    - 单独的「一」「—」「·」是旋钮刻度线。
    这些放宽**只在面板段生效**：结他谱段的 EADGBE 不在面板段里，不会被吃掉。
    """
    text = line.strip()
    if not text:
        return False
    if panel_mode and text in ("一", "—", "-", "·", "|", "／"):
        return True
    if re.search(r"[一-鿿]", text):
        return False
    if re.search(r"\s", text):
        return False
    if panel_mode and re.fullmatch(r"[A-Z]{3,8}", text):
        return True
    if panel_mode and len(text) <= 8 and re.fullmatch(r"[A-Za-z]+(?:/[A-Za-z]+)+", text):
        return True
    if len(text) <= 5:
        # `= 120`、`4/4` 这类乐谱元信息不是丝印：带符号或斜杠的留着
        return not re.search(r"[=/\\|+,]", text)
    return bool(re.fullmatch(r"[\d.]+\s?[A-Za-z]{1,4}", text))


def readable_head(lines: list[str], max_lines: int = 24,
                  panel_mode: bool = False) -> tuple[list[str], list[str]]:
    """把图形段切成「可读头部」与「符号流」。

    实测（2026-12-05）：吉他谱图的开头总有可读元信息——曲名、调弦
    （Standard tuning）、速度（= 120）、拍号（4/4）、制谱人、弦名列。
    这些是真信息，丢掉可惜；后面才是读不出结构的符号流。

    规则：从段首开始收集「像文字的行」（含中文/英文词，或含数字与
    符号的组合如 "= 120"、"4/4"），遇到连续 2 行以上的纯符号行就停。
    上限从 8 行放宽到 24 行——实测 seq=822 的档案卡里，
    「生日：…」「绰号：爵爷」「MBTI：ESTJ」「场上司职：前锋」分散在
    前 16 行，8 行上限会把「绰号」和「场上司职」截掉。
    """
    head: list[str] = []
    idx = 0
    symbol_streak = 0
    while idx < len(lines) and len(head) < max_lines:
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue
        # R26b：图形段里的「面板标号」不算可读内容。
        # 实测（Maag EQ4 那条，595 字）：`SUB / 160Hz / 2.5kHz / 10 / maag /
        # OFF / 一 / AUDIO` 这些旋钮丝印被当成正文灌进知识库，还给它们配了
        # 一句「以下是图形内容」的说明，同一条里同一段文字出现两遍。
        # 判据只在**图形段**里用（readable_head 只服务图形块）：无中文、
        # 无空格、长度 ≤5，或「数字+单位」形状（160Hz / 2.5kHz / 40Khz）。
        # 这样 `Standard tuning`、`EADGBE` 这类真信息仍保留。
        if _is_panel_token(line, panel_mode=panel_mode):
            idx += 1
            continue
        # 判定这行是不是「纯符号/单字符」
        is_symbol = (len(line) <= 2 and (line.isdigit() or line in _TAB_CHARS)) \
            or (bool(_SYMBOL_LINE.match(line))
                and not re.search(r"[一-鿿A-Za-z]", line))
        if is_symbol:
            symbol_streak += 1
            if symbol_streak >= 2:
                break
            idx += 1
            continue
        symbol_streak = 0
        head.append(line)
        idx += 1
    return head, lines[idx:]


def detect_graphic_ocr(text: str) -> OcrShape:
    """判断一段 OCR 文本是不是「图形被压扁」。按图分段判定。"""
    blocks: list[GraphicBlock] = []
    for label, chunk in split_by_figure(text):
        lines = _strip_fig_labels(chunk)
        graphic, kind, conf, avg = _classify_lines(lines)
        blocks.append(GraphicBlock(label, chunk, graphic, kind, conf, avg))

    graphic_blocks = [b for b in blocks if b.is_graphic]
    text_blocks = [b for b in blocks if not b.is_graphic]

    if not graphic_blocks:
        return OcrShape(False, "", "", blocks)

    # 整条是否算「图形内容」：
    # - 所有段都是图形 → 是
    # - 混合（有可读文字段）→ 整条不算图形，但图形段单独标注
    all_graphic = not text_blocks
    kinds = {b.kind for b in graphic_blocks if b.kind}
    kind = "、".join(sorted(kinds)) if kinds else "图形"
    conf = "high" if all_graphic and any(
        b.confidence == "high" for b in graphic_blocks) else "medium"
    return OcrShape(all_graphic, kind, conf, blocks)


def graphic_note(shape: OcrShape, image_count: int) -> str:
    """生成给读者看的一句话说明。"""
    if not shape.graphic_blocks:
        return ""
    where = "原图" if image_count else "图片链接"
    n = len(shape.graphic_blocks)
    scope = "整条内容" if shape.is_graphic else f"{n} 张图"
    # 不用 **强调**：实测 ima 会剥掉粗体标记，留着只是噪音。
    return (
        f"⚠ 这{scope}的主体是图形/图示（{shape.kind}），"
        f"OCR 只能读出零散文字、读不出版面结构"
        f"（横纵位置、左右对应关系已丢失，无法还原成可读的谱面/图表）。"
        f"下面只保留了能读出的文字，完整信息请看{where}。"
    )


def render_ocr(text: str, image_count: int = 0) -> tuple[str, str]:
    """把 OCR 文本渲染成 (正文, 提示)。

    - 普通文本：原样返回。
    - 图形内容：保留可读元信息头部（曲名/调弦/速度/制谱人），
      符号流部分换成标注——**不把乱码灌进知识库**。
    - 混合（部分图是图形、部分图是文字）：文字部分照常，
      图形部分各自标注。

    返回的正文可直接进 markdown。
    """
    shape = detect_graphic_ocr(text)
    if not shape.graphic_blocks:
        return (text or ""), ""

    note = graphic_note(shape, image_count)
    out: list[str] = []
    for block in shape.blocks:
        lines = _strip_fig_labels(block.text)
        if not lines:
            continue
        if block.label:
            out.append(block.label)
        if not block.is_graphic:
            out.extend(lines)
            out.append("")
            continue
        # 图形段：头部保留，符号流替换为标注
        # panel_mode 不只看「界面/面板」判定：Maag 那条的第 1 张图被判成
        # 「图示」（说明文字多、平均行长 8.5），但里面同样夹着 IN/OUT、SIGNAL
        # 这类丝印。判据改成「块内面板标号 ≥5 个」就放宽，谱面段除外
        # （EADGBE 是弦名，必须留着）。
        panel_like = block.kind != "谱面" and (
            block.kind == "界面/面板"
            or sum(1 for ln in lines if _is_panel_token(ln)) >= 5
        )
        head, _rest = readable_head(lines, panel_mode=panel_like)
        if head:
            out.extend(head)
            out.append("")
        out.append(
            f"（以下为 {block.label or '该图'} 的图形内容，"
            f"OCR 只读出零散字符、无法还原结构，请看原图）"
        )
        out.append("")

    # 合并多余空行
    body = "\n".join(out)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body, note
