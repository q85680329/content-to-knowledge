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
    # 两个坑都要避开：
    # 1) 图注必须放**捕获组**——`re.split` 只把捕获组的内容留在结果里，
    #    写成 `(?:...)` 的话图注被整个丢弃，下面的 is_marker 永远判 False，
    #    label 恒为空（多图条目全部显示成「该图」）。
    # 2) 前导空白只能写 `[ \t]*`——`\s*` 在 MULTILINE 下会吞掉行前的换行。
    # 实测（2026-12-07，vintage 店铺 3 图那条）：两个坑叠在一起，3 个图注全丢。
    marker = re.compile(
        r"^[ \t]*(\[图\s*\d+\s*\.\s*[a-zA-Z0-9]+\]|\[关键帧\][^\n]*)",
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
    scope = "整条内容" if shape.is_graphic else f"其中 {n} 张图"
    # 不用 **强调**：实测 ima 会剥掉粗体标记，留着只是噪音。
    return (
        f"⚠ 这{scope}的主体是图形/图示（{shape.kind}），"
        f"OCR 只能读出零散文字、读不出版面结构"
        f"（横纵位置、左右对应关系已丢失，无法还原成可读的谱面/图表）。"
        f"下面只保留了能读出的文字，完整信息请看{where}。"
    )


# ---------------------------------------------------------------- 标签流收敛（R32）
# 2026-12-07 用户第二次指出同一处（vintage 店铺分享，744 字 OCR）：
# 「为什么还有竖着排列占这么长位置的内容」。病灶不在图形判定——那是
# **一行一个短标签**的截图（店铺主页 / 商品卡 / 软件列表）：行数二三十，
# 每行只有 2~8 字，没有句读，被判成「普通文本」后原样照录，在卷里排成
# 一根竖条，占满一屏只传递了十来个词。
#
# 处理原则仍是 L1「不删字、不改字」：只把「OCR 的伪分行」按原顺序合并成
# 少数几行，用 ` · ` 分隔，保留全部字词与先后次序，换行信息本来就是
# 版面丢失后的产物、不承载语义。判定条件刻意收窄，正常段落一行不动。

LABEL_JOINER = " · "
LABEL_LINE_MAX = 200      # 合并后单行上限（自检 H6 是 240）
LABEL_HINT = ("（该图为截图/界面，OCR 读出的是零散标签，"
              "已按出现顺序合并；原排版请看原图）")
# 谱面帧不能套上面那句：它的「零散标号」是音符与弦位，不是界面控件。
# 实测「喜剧之王」一帧里前半句写着「截图/界面、零散标签」，后半句写着
# 「本帧属吉他谱/简谱」，同一屏自相矛盾，读者不知道这是软件还是谱。
SCORE_HINT = ("（该图为谱面截图，OCR 读出的是调号、速度、曲名等元信息；"
              "音符的弦位与节拍已失真，请看原图）")


def is_label_stream(lines: list[str], allow_prose: bool = False) -> bool:
    """一段 OCR 行是不是「一行一个短标签」（截图/界面/商品卡）。

    阈值来自本条的实测分布（37 行、平均 5.6 字、无句读），并留出余量：
    - 行数够多才值得收敛（≥8 行），否则两行合并毫无收益；
    - 平均行长 < 14（正常段落 15~60）；
    - 带句读或 ≥22 字的「真句子」占比 < 15%（有连续叙述就不是标签流）；
    - 短行（≤14 字）占比 ≥ 75%。

    2026-12-08（理想音响均衡器）：图形界面的 OCR 常是「一串 UI 标签 +
    一小段说明句」交织（图 02：10 个标签 + 3 句爵士音效说明）。原判据
    把说明句也算进 prose，占比 3/16=19% > 15% → 整块放弃，卷里 16 行
    一行一词。`allow_prose=True` 时放宽到「短标签 ≥ 60% 且说明句 ≤ 35%」，
    只认标签仍占多数的情况；正常段落（短行少）依旧不动。
    """
    clean = [ln.strip() for ln in lines if ln.strip()]
    if len(clean) < 8:
        return False
    lens = [len(ln) for ln in clean]
    if sum(lens) / len(lens) >= 14:
        return False
    prose = [ln for ln in clean if len(ln) >= 22 or re.search(r"[，。？！；]", ln)]
    short = [ln for ln in clean if len(ln) <= 14]
    if allow_prose:
        return (len(short) / len(clean) >= 0.60
                and len(prose) / len(clean) <= 0.35)
    if len(prose) / len(clean) > 0.15:
        return False
    return len(short) / len(clean) >= 0.75


def collapse_label_stream(lines: list[str], allow_prose: bool = False) -> tuple[list[str], bool]:
    """把标签流的行合并成少数几行，返回 (新行, 是否收敛)。

    不命中就原样返回（零影响）；命中也不删任何字、不改任何字。
    `allow_prose=True`（图形块的可读头专用）允许标签里夹少量说明句：
    标签按原顺序合并成一行、说明句合并成一行，各自成行不混排，避免
    「16 行一行一词」的竖条版面。两类行都逐字保留。
    """
    clean = [ln.strip() for ln in lines if ln.strip()]
    if not is_label_stream(clean, allow_prose=allow_prose):
        return lines, False

    def join(segment: list[str]) -> list[str]:
        out: list[str] = []
        cur = ""
        for ln in segment:
            # 截图里的项目符号（- 全部 / - 人声）是 OCR 抄下来的符号，合并时
            # 必须去掉，否则拼成「· - 全部 · - 人声」，换行处就成了 markdown
            # 减号列表（自检 H3 抓到 11-3344 的「- 贝」）。
            ln = re.sub(r"^[-*+·]\s+", "", ln).strip()
            if not ln:
                continue
            cand = f"{cur}{LABEL_JOINER}{ln}" if cur else ln
            if cur and len(cand) > LABEL_LINE_MAX:
                out.append(cur)
                cur = ln
            else:
                cur = cand
        if cur:
            out.append(cur)
        return out

    if not allow_prose:
        return join(clean), True

    # 按「连续同类块」分组：连续 ≥22 字的长句为一段（说明文字），
    # 其余（含带句读的短句、UI 标签）为一段各自合并。这样 3 句 14 字
    # 说明合成一行，不会跟「自定义/默认/摇滚」这些标签混排。
    merged: list[str] = []
    buf: list[str] = []
    in_prose = False
    for ln in clean:
        # 长句或带句读的短句都算说明文字；连续同类合成一段，
        # 与 UI 标签分段，避免「自定义 · … · 使节奏感增强」混在一行。
        prose = len(ln) >= 22 or bool(re.search(r"[，。？！；]", ln))
        if buf and prose != in_prose:
            merged.extend(join(buf))
            buf = []
        in_prose = prose
        buf.append(ln)
    if buf:
        merged.extend(join(buf))
    return merged, True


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
        # R32：整条都不是图形、但是「一行一个短标签」的截图——同样要收敛。
        # 这类条目此前原样返回，卷里排成二三十行竖条，是本轮用户反馈的直接病灶。
        parts: list[str] = []
        collapsed = False
        for label, chunk in split_by_figure(text):
            lines = _strip_fig_labels(chunk)
            merged, hit = collapse_label_stream(lines)
            collapsed = collapsed or hit
            if label:
                parts.append(label)
            parts.extend(merged)
            parts.append("")
        if collapsed:
            body = re.sub(r"\n{3,}", "\n\n", "\n".join(parts)).strip()
            body = re.sub(r"(?m)^[-*+]\s+", "· ", body)
            # 谱面帧（含调号/速度）不能套「截图/界面、零散标签」——
            # 那会把音符说成界面控件，且与渲染层「本帧属吉他谱/简谱」打架。
            return body, (SCORE_HINT if _META_TOKEN_RE.search(body)
                          else LABEL_HINT)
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
            merged, hit = collapse_label_stream(lines)
            out.extend(merged)
            if hit:
                out.append("")
                if _META_TOKEN_RE.search(" ".join(lines)):
                    out.append(SCORE_HINT)       # 谱面：音符不是界面控件
                elif block.label.strip():
                    out.append(f"（{block.label.strip()} 为截图/界面，"
                               "OCR 读出的是零散标签，已按出现顺序合并；原排版请看原图）")
                else:
                    # 没有图号时用 LABEL_HINT，别拼成「（该图 为截图」多一个空格
                    out.append(LABEL_HINT)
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
        # R32：图形块的可读头同样常是「一行一个标签」（本条第 1 张图 20 行），
        # 一样合并，否则前面收敛的收益又被这一段吃掉。
        # 2026-12-08（理想音响均衡器图 02/03）：图形界面的可读头常是
        # 「10 个 UI 标签 + 3 句说明」交织，allow_prose 让标签与说明各自
        # 成行收敛；否则 16 行一行一词铺满一屏（实测 is_label_stream 返回
        # False → 整块放弃）。谱面块不启用，弦名/指法符号必须逐行留着。
        head, head_collapsed = collapse_label_stream(
            head, allow_prose=(block.kind != "谱面"))
        if head:
            out.extend(head)
            out.append("")
        if head_collapsed:
            # 可读头本身就是「一行一个标签」→ 和图 2/3 走同一条路时，
            # 说明文案必须一致，否则同一页里前半句说「已按出现顺序合并」、
            # 后半句说「以下为图形内容」，读者会以为两张图性质不同。
            who = block.label.strip()
            if _META_TOKEN_RE.search(" ".join(head)):
                out.append(SCORE_HINT)           # 谱面：音符不是界面控件
            elif who:
                out.append(f"（{who} 为截图/界面，OCR 读出的是零散标签，"
                           "已按出现顺序合并；原排版请看原图）")
            else:
                out.append(LABEL_HINT)
        else:
            who = block.label.strip()
            out.append(
                f"（以下为{' ' + who + ' ' if who else '该图'}的图形内容，"
                f"OCR 只读出零散字符、无法还原结构，请看原图）"
            )
        out.append("")

    # 合并多余空行
    body = "\n".join(out)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    # 行首的 `- ` / `* ` 是 OCR 抄下来的界面项目符号，不是正文结构。
    # 留着会被当成 markdown 列表渲染，ima 还会把符号剥掉只剩一个字
    # （自检 H3：11-3344 的「- 贝」）。换成「· 」视觉等价、不改任何字。
    body = re.sub(r"(?m)^[-*+]\s+", "· ", body)
    return body, note


# ---------------------------------------------------------------- 关键帧碎片收敛（R31）
# 2026-12-06 用户连举四例：设计软件界面（未命名/透明度/填充）、视频编辑
# 软件界面（模板/社区/按钮）、吉他 CAGED 指法图（0/C/A/G/E/D/3/5）、
# 黑板节奏谱（4/4、X.X、XXX、XXXX、V）——都是「二维图形被 OCR 压成一列」。
# 实测全库 1972 条视频关键帧里 1924 条被 detect_graphic_ocr 整块判成
# 普通文本：多帧没被分段，平均行长被画面描述拉高，R29 的按行图形判定
# 根本没机会生效。所以在**帧内 token 级**补一道判定，不依赖整块形状。

_UI_WORDS = (
    "未命名", "透明度", "不透明度", "填充", "渐变", "图片", "图层", "描边",
    "效果", "滤镜", "字体", "字号", "颜色", "画布", "导出", "对齐", "锁定",
    "蒙版", "混合", "缩放", "旋转", "属性", "工具栏", "菜单", "文件", "编辑",
    "视图", "窗口", "帮助", "确定", "取消", "应用", "重置", "新建", "复制",
    "粘贴", "删除", "编组", "路径", "形状", "文本", "段落", "字符", "预设",
    "样式", "色板", "色值", "前景", "背景", "档案", "返回", "模板", "社区",
    "设备", "标志", "社交", "界面", "排行", "图标", "按钮", "正文", "展映",
    "比例", "设置", "播放", "预览", "选择", "控件", "面板", "标签", "输入框",
    "滑块", "收藏", "分享", "下载", "上传", "登录", "注册", "搜索", "筛选",
    "排序", "选项", "参数", "通道", "轨道", "时间轴", "关键帧", "分辨率",
    "帧率", "格式", "编码", "码率", "字幕", "音频", "标题", "层叠", "椭圆",
    "色彩选择器", "用户界面", "混音器", "插件", "均衡", "音量", "静音",
    "主控", "声像", "增益", "母线", "乐器", "帮助", "工具栏", "用户",
    "节拍", "速度", "拍号", "量化", "循环", "录音", "监听", "独奏",
    "声卡", "驱动", "采样", "合成器", "效果器", "最小长度", "最大长度",
)
# 纯符号/标号：数字、单字母、和弦字母串、节奏记号、色值、字体名。
_FRAGMENT_RE = re.compile(r"^[0-9A-Za-z./\-+=×XxVv\s]{1,8}$")
_HEX_PARAM_RE = re.compile(r"^[\d.%#\sA-Fa-f]+$")
_SEMANTIC_PUNCT_RE = re.compile(r"[？?！!。→]")
# 简谱调号 1=C / 1=G / 1=bB / 1=#F —— 是元信息，不是零散标号。
# `_FRAGMENT_RE` 允许 [0-9A-Za-z./\-+=]，`1=E` 正好落进去被判碎片剔掉：
# 实测 11 条谱例的调式在卷里消失（`1=#D` 因带 # 不在字符集里反而保留，
# 同一帧里 `1=C` 被丢、`1=#D` 留着，规则自相矛盾）。调号是谱的检索入口
# （用户会搜「G调前奏」「1=E」），丢了等于这条谱搜不到。
_KEY_SIG_RE = re.compile(r"^[1-7]\s*=\s*[#b]?[A-Ga-g]$")

# 谱面「元信息头部」：调号 / 速度 / BPM与调性。渲染层的设计承诺是
# 「只保留可读的元信息头部（曲名/调弦/速度/制谱人）」，这类 token 有独立
# 检索价值（用户会搜「1=C 前奏」「Bpm 139」），不能跟着零散标号一起清掉。
_META_TOKEN_RE = re.compile(
    r"[1-7]\s*=\s*[#b]?\s*[A-Ga-g]"
    r"|♩\s*=\s*\d+"
    r"|(?:bpm|key|tempo)\s*[:：]\s*\S+",
    re.I,
)


def _is_fragment_token(token: str) -> bool:
    """一个「画面上的文字」token 是不是该收敛的碎片/符号/界面标号。"""
    t = token.strip().lstrip("·-*+ ").strip()
    if not t:
        return True
    if len(t) >= 9:                       # 够长 → 有语义，保留
        return False
    if _SEMANTIC_PUNCT_RE.search(t):      # 带句读 → 可读句子，保留
        return False
    if _KEY_SIG_RE.fullmatch(t):          # 1=C/1=bB 调号：元信息，必须留
        return False
    if _FRAGMENT_RE.fullmatch(t):         # 4/4、X.X、XXX、V、C、G-C=7
        return True
    if _HEX_PARAM_RE.fullmatch(t) and not re.search(r"[一-鿿]", t):
        return True                       # 000000 100%、#FFFFFF
    return any(w in t for w in _UI_WORDS)  # 未命名、透明度、模板、按钮…


def collapse_fragmented_words(words: str) -> tuple[list[str], str]:
    """把一帧的「文字」收敛成 (可读文字列表, 说明)。

    判定：token 数 ≥6 且碎片占比 ≥45% → 认定为界面/图示帧。
    可读文字保留；无语义的单字符/控件名不逐条呈现（占版面又读不懂）；
    有效信息由 term_notes() 译出、frame_explanation() 概括——
    既不是「一略了之」，也不是把符号墙塞给读者。
    没命中就原样返回，零影响。

    故意不依赖画面描述：R29 的图形判定就是因为整块形状被长描述拉偏才
    漏判，这里按 token 本身判最稳，也覆盖所有同类条目。
    """
    raw: list[str] = []
    for line in (words or "").splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^\s*[-*+·]\s*", "", line)
        line = re.sub(r"^\d+[.、)]\s*", "", line).strip()
        if not line:
            continue
        # 长行三种形态都要拆：顿号串（猫粮海报）、逗号串、空格串
        # （Studio One 混音器 559 字一行）。不拆的话整行 len≥9 会被当成
        # 「有语义的长句」直接保留，判定永远不触发。
        if len(line) > 60:
            parts = (re.split(r"[、，,]", line) if re.search(r"[、，,]", line)
                     else re.split(r"\s+", line))
            # 拆分后的碎片仍可能带列表符（实测 11-3344：「- 贝」被切到行首，
            # 卷里渲染成 markdown 减号列表，ima 会把符号剥掉只剩「贝」）。
            # 只清「- 空格」，不动「-7.5」这类负数/区间。
            raw += [re.sub(r"^[-*+·]\s+", "", x.strip()) for x in parts if x.strip()]
        else:
            raw.append(line)
    original = [ln.strip() for ln in (words or "").splitlines() if ln.strip()]
    if len(raw) < 6:
        return original, ""
    frag = sum(1 for t in raw if _is_fragment_token(t))
    if frag / len(raw) < 0.45:
        return original, ""
    kept = [t for t in raw if not _is_fragment_token(t)]
    # 剩下的若只是几个零散短词（如 Studio One 界面残留的「插件」「均衡」），
    # 留着仍是一堵看不懂的字墙——索性只给说明，让读者看原图。
    # 但谱面元信息（1=C / ♩=60 / Bpm:139）必须留：它是这条谱的检索入口，
    # 实测「喜剧之王」「Tokyo Flash」两条吉他谱因此丢了调号，搜不到。
    if len(" ".join(kept)) < 20:
        kept = [t for t in kept if _META_TOKEN_RE.search(t)]
    # 碎片不逐条呈现（无语义、占版面），但也不「一丢了之」：
    # 有效信息由 term_notes() 译出、frame_explanation() 概括，
    # 这条 note 只作为「判定成立」的信号传给渲染层。
    note = f"识别到 {frag} 个无独立语义的零散标号"
    return kept, note


def frame_explanation(words: str) -> tuple[str, str]:
    """给「碎片帧」生成一句人话解释，返回 (释义, 类型)。

    两轮用户反馈合起来才是正确口径：
    - 「所有内容不能一丢了之」→ 不能只写「已略，看原图」；
    - 「无效标点原样给我也是浪费空间」→ 也不能把 0/C/A/G/E/D 全堆上。

    所以做**语义提炼**：无独立语义的单字符、控件名、二维标号不呈现；
    有效信息走两条路——可读句子保留、专业术语由 term_notes() 给中文
    释义；这里再补一句「这帧是什么、关键记号什么意思」。
    解释只取自词典命中的常识，词典没命中就直说，绝不编造。
    """
    text = words or ""
    hits: list[str] = []
    # 谱例帧优先判：调号 1=C / 速度 ♩=60 是谱面最强信号，必须先于
    # 「软件界面」兜底——否则吉他谱会被说成「软件界面/图示、画面文字
    # 多为控件名与标号」，而它其实是音符，读者会被误导去找界面控件。
    if re.search(r"[1-7]\s*=\s*[#b]?[A-Ga-g]|♩\s*=", text) or \
            re.search(r"\bBPM\b", text, re.I):
        for key in TERM_GLOSSARY:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])",
                         text, re.I):
                hits.append(f"{key} 指{_gloss_text(key)}")
        expl = ("该帧是谱面截图，OCR 只读出调号、速度、曲名等元信息；"
                "音符的弦位与节拍已失真，请看原图。")
        if hits:
            expl = "；".join(hits[:3]) + "。" + expl
        return expl, "吉他谱/简谱"
    for key in TERM_GLOSSARY:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])",
                     text, re.I):
            hits.append(f"{key} 指{_gloss_text(key)}")
    if re.search(r"caged|和弦|根音|指法", text, re.I):
        kind = "吉他指法/和弦图示"
    elif re.search(r"4/4|X\.X|XXX|节拍|节奏|BPM", text, re.I):
        kind = "节奏谱/拍号记号"
    elif re.search(r"studio one|jitter|混音器|工具栏|界面|轨道", text, re.I):
        kind = "软件界面控件与参数"
    else:
        kind = "软件界面/图示"
    expl = "；".join(hits[:4]) + "。" if hits else (
        "画面文字多为控件名与标号，本身不构成连续句子。")
    return expl, kind


# ---------------------------------------------------------------- 术语释义（R31）
# 用户要求「英文相关的要有翻译、专业性的要智能化」。做法不是让模型现编
# （会幻觉、也拖慢重建），而是**词典驱动的确定注释**：只收录能核实的
# 常识词条，词典没命中的原样保留、绝不猜。词表可增量扩充。
TERM_GLOSSARY: dict[str, str] = {
    "studio one": "PreSonus Studio One，音乐制作软件 DAW",
    "jitter": "Jitter，在线动态图形与视频模板工具",
    "coze": "扣子，AI 应用与工作流开发平台",
    "maag eq4": "Maag EQ4，音频均衡器插件",
    "vocoder": "声码器，把人声合成电子音色的效果器",
    "vocals": "人声轨",
    "master": "主输出总线",
    "daw": "数字音频工作站",
    "vst": "虚拟乐器/效果器插件格式",
    "midi": "乐器数字接口，音符与控制信息协议",
    "bpm": "每分钟拍数，即速度",
    "eq": "均衡器 Equalizer，调节各频段音量",
    "fx": "效果（Effects）通道",
    "ffx": "效果通道",
    "plugin": "插件",
    "template": "模板",
    "morph": "变形（动效模板名）",
    "crt": "CRT 显像管扫描线效果",
    "wait for it": "动效模板名「等一下」",
    "24bit": "量化位深 24 比特",
    "16bit": "量化位深 16 比特",
    "48khz": "采样率 48kHz",
    "192khz": "采样率 192kHz",
    "320kbps": "音频码率 320kbps",
    "4/4": "四四拍：每小节 4 拍，四分音符为 1 拍",
    "caged": "吉他 CAGED 和弦系统，C/A/G/E/D 五种把位",
    "x.x": "节奏记谱，X 为一击/一音，点为附点",
    "xxx": "节奏记谱，连续三击/三音",
    "xxxx": "节奏记谱，连续四击/四音",
    "white meow": "WHITE MEOW 怀特喵，品牌名",
    "machine press": "机械工业出版社",
    "bold": "粗体（字体样式）",
    "ai": "人工智能",
    "saas": "软件即服务（按订阅售卖的在线软件）",
    "bgm": "背景音乐",
    "ocr": "光学字符识别（从图片里读字）",
    "asr": "自动语音识别（语音转文字）",
    "ui": "用户界面",
    "ui设计": "用户界面设计",
}

_TERM_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    + "|".join(re.escape(k) for k in sorted(TERM_GLOSSARY, key=len, reverse=True))
    + r")(?![A-Za-z0-9])",
    re.I,
)


def _gloss_text(key: str) -> str:
    """释义要被塞进「原文（释义）」的括注里，自身不能再带括号。

    否则会出现 `Bpm（每分钟拍数（速度））` 这种双重嵌套——语义没错，
    但人读起来卡壳，版面也乱。词条本身已改成无括号写法，这里再兜一层，
    防止以后新增词条（如「均衡器（Equalizer）」）把这个坑带回来。
    """
    return TERM_GLOSSARY[key].replace("（", "，").replace("）", "")


def annotate_terms(line: str) -> str:
    """给一行文字里命中的英文/专业术语加中文括注；不改原字、不猜词。"""
    return _TERM_RE.sub(
        lambda m: f"{m.group(1)}（{_gloss_text(m.group(1).lower())}）",
        line or "",
    )


def term_notes(words: str, limit: int = 12) -> list[str]:
    """从一帧原始文字里挑出术语，给出「原文（释义）」清单供速览。

    碎片收敛后二维结构丢了，但 Studio One / 24bit / 4/4 这类**术语本身**
    仍有价值——逐条列出会是一堵字墙，抽成术语速览正好。
    """
    hits: list[str] = []
    seen: set[str] = set()
    for m in _TERM_RE.finditer(words or ""):
        key = m.group(1).lower()
        if key in seen:
            continue
        seen.add(key)
        hits.append(f"{m.group(1)}（{_gloss_text(key)}）")
        if len(hits) >= limit:
            break
    return hits
