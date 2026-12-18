"""条目渲染（2026-12-05 按 ima 实测重做）。

排版规则来自 `docs/ima-markdown-rendering.md`——那是把探针笔记投进 ima
再用语义检索读回 chunk 得到的**实测结论**，不是推测。关键几条：

- 表格 ✅ 保留（含 `<br>` 换行、空表头）→ 元信息、字段用表格
- 引用块 ✅ 保留（多行都在）→ 卷头概要、提示用引用块
- `**粗体**` ❌ 标记被剥掉 → **不能用来强调**
- `- 列表` ❌ 列表符号消失 → 并列内容改用「· 」前缀的独立段落
- `---` ❌ 变空行 → 分段靠标题
- 不空行的连续行会被拆开 → 段落之间必须空行
- 图片按容器宽度铺满 → 竖长原图内嵌会变成细长条，需限宽或改给链接

图片策略（用户要求「图片的大小也要合理设计」）：
- **竖长图**（抖音图集多为 1440×2560）：不内嵌，只给链接——
  内嵌会变成占满宽度的细长条，一屏放不下，等于没给信息。
- **横图/封面**：内嵌并限宽（HTML width 属性；ima 若不保留，
  至少图片仍会显示，不会更糟）。
- 一条内容最多内嵌 3 张，其余给链接列表。
"""

from __future__ import annotations

import re
from urllib.parse import unquote

# 内嵌图片的数量上限。实测 ima 会自己处理图片的下载/编码/OCR/尺寸，
# 显示尺寸控制不了——能控制的是数量。一条最多 3 张，再多会把这条
# 撑得比整卷还长，读者也会被图淹没。
MAX_EMBED = 3

# 字面星号串（WPS 表格里的日期占位）——见 escape_literal_stars。
_STAR_CLUSTER_RE = re.compile(r"[*\-–|/.]+")
_STAR_RUN_RE = re.compile(r"\*{3,}")
_BOLD_RE = re.compile(r"(?<!\*)\*\*(?!\*)([^*\n]{1,40})(?<!\*)\*\*(?!\*)")


def escape_literal_stars(text: str) -> str:
    """把「3 个以上连续星号」转义成 Markdown 里的字面星号。

    为什么需要
    ----------
    WPS 表格模板里日期格式常写成 `****-**-**`（`wps:2fe8a8813a98c7ea`
    社报表格模板实测，原文自带几十处）。它**不是**粗体，但 Markdown 会把
    `****` 当成一对空粗体渲染掉 → 读者只看到 `格式：-`，原文信息在渲染层
    丢失；同时 `**-**` 又会被 H2 守卫（正文不用粗体）当成残留粗体误报。

    规则
    ----
    判定「字面星号簇」：一段只由星号和分隔符（- – | / .）组成、且
    **含 3 个以上连续星号、且含至少一个分隔符**的片段。三个条件缺一不可：
      · 含 3+ 连续星号 → 不可能是合法粗体（粗体恰好 2 个）；
      · 含分隔符 → `****-**-**` 这类日期占位是「星号+分隔符」的组合，
        少了它就无法把 `****-**-**` 里的 2 星组一并转义（它们同属一个
        占位，不是独立的粗体）；
      · 整段无字母数字汉字 → 不会误伤 `***强调***` 这种（中文会把片段
        断开，两侧各成纯星号段、没有分隔符 → 不转义）。

    转义结果 `\\*\\*\\*\\*-\\*\\*-\\*\\*` 在 Obsidian/ima 里渲染回
    `****-**-**`，字面保留。
    """
    if not text:
        return text or ""

    def sub(m: re.Match) -> str:
        span = m.group(0)
        if not _STAR_RUN_RE.search(span):
            return span
        if not any(ch in "-–|/" for ch in span):
            return span
        return span.replace("*", "\\*")

    return _STAR_CLUSTER_RE.sub(sub, text)


def strip_inline_bold(text: str) -> str:
    """剥掉行内的成对粗体标记，保留其中的文字。

    R245 批次 6（2026-12-18）：标题原文里可能自带 `**强调**`（如
    douyin:7699001995475171466 标题里的 `**3 个设计 Skill**`）。旧上限 80
    时它被截断遮住；放宽到 150 后暴露出来 → H2 守卫（ima 会剥粗体标记）
    报红。这是**渲染层清洗**：只去掉 `#` 号标记，不动库内原文、不删内容。
    与 `real_bold_spans()` 共用同一个 `_BOLD_RE`，判定口径单一来源——
    能检测的粗体就能剥掉，不会出现「守卫报红但剥不掉」的死循环。
    """
    if not text:
        return text or ""
    return _BOLD_RE.sub(lambda m: m.group(1), text)


def real_bold_spans(text: str) -> list[str]:
    """找出**真正的粗体强调**，排除字面星号串。

    为什么需要
    ----------
    H2 守卫要拦的是「正文里残留的 `**粗体**`」——ima 会剥掉标记，留着
    只是噪音（见本模块头部的实测结论）。但字面星号串里的 `**-**` 不是
    粗体：渲染层已由 escape_literal_stars 转义，这里再挡一道，
    免得将来有别的路径漏转义时把守卫变成假警报（本次就误报过：
    `24-商业与职场-46.md` 的 `****-**-**`，原文自带，不是生成缺陷）。

    判据：粗体内容里至少有一个不是 `-*| ` 的字符。真粗体是
    `**重点**` 这种有实义文字的；`**-**`（内容只有一个短横）不可能是
    刻意强调，即使漏转义也不会在 ima 里变成可见噪音。
    """
    out: list[str] = []
    for m in _BOLD_RE.finditer(text or ""):
        inner = m.group(1)
        if any(ch not in "-*| \t" for ch in inner):
            out.append(m.group(0))
    return out


def _is_portrait(url: str) -> bool:
    """判断图是否为竖长图。

    【2026-12-05 实测】这个判断**没有用了**，保留只为将来可能要区分。
    起因是一个真实的误判：抖音图 URL 里的 `1844:1440` 被我当成了宽高比，
    实际它是**服务器的处理规格**（长边:短边）——那条图原图是 1440×2560
    的竖图，URL 却写着 `1844:1440`。拿它算比例会判反。

    更根本的是：ima 会自己处理图片（下载、重新编码、OCR、规范化尺寸），
    显示尺寸不由我们决定，所以「竖图会不会变成细长条」这个担心
    本来就不成立——不需要按竖横区别对待。
    """
    return False


def embed_image(url: str, alt: str) -> str:
    """内嵌一张图片。

    【2026-12-05 实测修正】原本用 HTML `<img width="560">` 想限宽，
    实测**这个属性会被 ima 忽略**——ima 会下载图片、重新编码、OCR、
    规范化尺寸，显示尺寸由它自己决定（实测 1440×2560 的原图被转成
    1440×1920）。所以：
      - 限宽没有意义 → 改回 markdown 语法（`![]()`），语义更干净，
        也不会在某些客户端里露出裸 HTML 标签；
      - 真正能控制的是**数量**：一条最多 3 张（MAX_EMBED），
        再多会把这一条撑得比整卷还长。

    alt 里带上原文信息，方便读者在图加载失败时仍知道这是哪张图。
    """
    safe = (alt or "").replace("]", "）").replace("[", "（").replace("\n", " ")
    return f"![{safe}]({url})"


def display_source(value: str, limit: int = 96) -> str:
    """元信息「来源」的展示口径（B11/H6）。

    远程 http(s) 链接原样保留（H6 本来就豁免长 URL，且链接本身有用）。
    本地 ``file:///`` 路径不同：它是一串 URL 编码的 400+ 字绝对路径，
    在 ima 里既点不开也读不动，只会把元信息表撑成一堵墙。库里的原始
    source_url 一个字不改，这里只压成「…/末级目录/文件名」的末段。
    """
    s = (value or "").strip()
    if not s.lower().startswith("file:"):
        return s
    raw = unquote(s.split("://", 1)[-1]).replace("\\", "/")
    parts = [p for p in raw.split("/") if p]
    # 去掉盘符和 C:/Users/<用户> 这层无信息量的前缀
    if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
        parts = parts[1:]
    if len(parts) >= 2 and parts[0].lower() == "users":
        parts = parts[2:]
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else raw)
    shown = f"…/{tail}" if len(parts) > 2 else tail
    return shown[:limit]


def meta_table(rows: list[tuple[str, str]]) -> list[str]:
    """元信息表。实测 ima 渲染 markdown 表格（含表头）。

    R45（2026-12-08）：旧版用空表头 `| | |`，理由是「表头出现在每行上方
    反而啰嗦」——但实测读者看到的是两列没有名字的格子，要猜哪个是字段、
    哪个是值。改为显式表头 `| 字段 | 内容 |`，每条多 1 行，换字段名自解释。
    """
    rows = [(k, v) for k, v in rows if k and v]
    if not rows:
        return []
    lines = ["| 字段 | 内容 |", "|---|---|"]
    for key, value in rows:
        # 单元格里的竖线会破坏表格结构
        value = value.replace("|", "｜").replace("\n", "<br>")
        key = key.replace("|", "｜")
        lines.append(f"| {key} | {value} |")
    return lines


def bullet_list(items: list[str], max_items: int | None = None) -> list[str]:
    """并列内容：短项逐行编号，长项独立成段。

    R45（2026-12-08）：旧版把短项用「· 」压成一行（上限 240 字），
    用户反馈「一堵墙」——从「竖着太长」矫枉过正成「横着读不动」。
    实测 ima 会剥掉 `- `/`1. ` 列表符号，但**纯文字的「数字 + 全角空格」**
    会保留。改成每条一行 `1　内容` / `2　内容`，既能扫读又不依赖列表语法。
    超过 80 字的长项仍用 `· ` 独立成段，避免超长编号行。

    max_items 用于要点（建议 8）：超出的收成一行提示，防止教程类十条八条
    把一条撑爆；概念/相关条目数量本就少，传默认值 None 不截断。
    """
    shown = [(t or "").strip() for t in items]
    shown = [t for t in shown if t]
    truncated = 0
    if max_items is not None and len(shown) > max_items:
        truncated = len(shown) - max_items
        shown = shown[:max_items]
    out: list[str] = []
    seq = 0
    for text in shown:
        text = escape_literal_stars(text)
        if len(text) > 80:
            out.append(f"· {text}")
        else:
            seq += 1
            out.append(f"{seq}　{text}")
        out.append("")
    if truncated:
        out.append(f"……另有 {truncated} 条，详见口播原文")
        out.append("")
    return out

# ---------------------------------------------------------------- 折叠

def collapsible(summary: str, body: str) -> str:
    """口播原文的容器：可见引导段 + ima 确定支持的引用块。

    R31（2026-12-06）用户反馈「折叠块在 ima 中不生效」，与项目早期实测
    一致（docs/ima-markdown-rendering.md 探针 3）：ima 的转换器会把
    `<details>` / `<summary>` **标签剥掉**，只留下内容平铺在正文里。
    当时判断「不会丢内容，风险可接受」就继续用了，但代价是：
    预览页有折叠、ima 里没有，**预览失真**，而且几百字口播没有层次。

    ima 唯一确定支持的容器是 `>` 引用块（实测：保留，灰色缩进，
    多行会合并成一段）。所以卷里不再写任何 HTML 标签，改成：
    第一行是可见的引导语，正文整段进引用块。折叠能力不再承诺；
    本地预览页也按同一份 markdown 渲染，与 ima 保持一致。

    R45（2026-12-08）修正：旧版把段落间的空行写成 `>`（空引用行），
    整篇口播就变成一个**连续**引用块，ima 实测「多行合并成一段」——
    878 字糊成一块灰，没法跳读。现在段落间写**真正的空行 `""`**，
    形成多个**独立引用块**（实测独立块之间会分行保留），本地预览一致。
    """
    body = (body or "").strip()
    if not body:
        return ""
    summary = (summary or "展开").replace(">", "＞")
    quoted = "\n".join("> " + ln if ln.strip() else ""
                       for ln in body.splitlines())
    return f"{summary}\n\n{quoted}"
