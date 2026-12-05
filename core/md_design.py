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

# 内嵌图片的数量上限。实测 ima 会自己处理图片的下载/编码/OCR/尺寸，
# 显示尺寸控制不了——能控制的是数量。一条最多 3 张，再多会把这条
# 撑得比整卷还长，读者也会被图淹没。
MAX_EMBED = 3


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


def meta_table(rows: list[tuple[str, str]]) -> list[str]:
    """元信息表。实测 ima 渲染 markdown 表格（含空表头）。

    用「空表头 + 两列」而不是「字段值表头」——因为表头会出现在每行上方，
    反而啰嗦；空表头渲染出来是干净的两列。
    """
    rows = [(k, v) for k, v in rows if k and v]
    if not rows:
        return []
    lines = ["| | |", "|---|---|"]
    for key, value in rows:
        # 单元格里的竖线会破坏表格结构
        value = value.replace("|", "｜").replace("\n", "<br>")
        key = key.replace("|", "｜")
        lines.append(f"| {key} | {value} |")
    return lines


def bullet_list(items: list[str]) -> list[str]:
    """并列内容。实测 `- ` 的列表符号会被 ima 剥掉，所以改用中点前缀 +
    独立段落——中点是普通文字，会被保留，还保留了视觉上的并列感。"""
    out: list[str] = []
    for text in items:
        text = (text or "").strip()
        if not text:
            continue
        out.append(f"· {text}")
        out.append("")
    return out

# ---------------------------------------------------------------- 折叠

def collapsible(summary: str, body: str) -> str:
    """把一段内容做成折叠块（口播原文用）。

    **实测结论**（docs/ima-markdown-rendering.md，探针 3）：
    ima 的转换器会把 `<details>` / `<summary>` **标签剥掉**，但**内容完整保留**
    （语义检索能搜到折叠块里的文字）。

    所以：
    - 最好情况：ima 渲染时保留 details → 真折叠，默认收起；
    - 最坏情况：标签被剥 → 内容直接铺开 = 现状，**不会丢内容**。

    风险是不对称的（内容丢失 vs 只是没折叠），所以可以放心用。

    注意：折叠块**里的空行分段会被合并**（转换器把 details 当成普通段落
    容器）。所以里面放「一整段」比放「很多段」更合适——反正默认是收起的。
    """
    body = (body or "").strip()
    if not body:
        return ""
    summary = (summary or "展开").replace(">", "＞")
    return (
        "<details>\n"
        f"<summary>{summary}</summary>\n\n"
        f"{body}\n\n"
        "</details>"
    )
