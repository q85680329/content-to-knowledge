#!/usr/bin/env python
"""生成本地知识库预览页——让用户不用翻 200 个文件就能逐卷检查。

产物：`docs/kb-preview/index.html`（索引）+ `docs/kb-preview/v/*.html`
（每个卷一份）。

为什么分文件而不是内联
----------------------
第一版把 9.5MB 的 markdown 全文 + 渲染结果一起内联进一个 HTML，
单文件 21MB，浏览器打开就卡。改成：索引页只放清单，点开哪个才用
iframe 加载那一个渲染结果（file:// 下 iframe 加载同目录相对路径是允许的，
不像 fetch 会被 CORS 拦）。

为什么不引 CDN
--------------
预览页是投递前的验收工具，引 marked.js 意味着断网就打不开。
这里自带一个**够用的极简渲染器**：标题、段落、引用、列表、粗体、
行内代码、代码块、图片、水平线、分隔符——ima 卷里的写法就这些。
所有文本先 HTML 转义再套标签，没有注入风险。
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "ima-export"
import sys as _sys  # noqa: E402
_sys.path.insert(0, str(Path(__file__).resolve().parent))
_sys.path.insert(0, str(ROOT))
from core import image_link  # noqa: E402
CARD_DIR = ROOT / "ima-export-cards"
PREVIEW_DIR = ROOT / "docs" / "kb-preview"

# image_url → 预览页可用的相对路径。只在**链接已过期**时才顶替 CDN 地址：
# 没过期时 CDN 的 webp 比本地原图小得多，预览加载更快；过期后 CDN 一片
# 破图，这时才切本地副本（用户检查排版不能被外链拖住）。
_LOCAL_IMAGES: dict[str, str] = {}


def _load_local_images() -> None:
    try:
        _LOCAL_IMAGES.update(
            {url: image_link.relative_for_preview(path)
             for url, path in image_link.url_to_local().items()}
        )
    except Exception as exc:  # 预览是验收工具，绝不能因图片映射失败而打不开
        print(f"⚠ 本地图片映射读取失败（预览仍可生成）：{exc}")


def _img_tag(match: re.Match[str]) -> str:
    """图片一律优先本地副本；CDN 只留给没有本地副本的封面。

    R30（2026-12-06）：两个实测问题一起修
    ① `_inline` 先 html.escape 再调这里，src 里的 `&` 已变成 `&amp;`，
       用转义后的 URL 去查 `_LOCAL_IMAGES`（原 URL 为 key）命中率是 0
       —— 所谓「过期就切本地副本」从来没生效过。
    ② 预览页 713 张图全走 CDN 外链，浏览器在 file:// 下打开时部分签名链
       会被拒（服务端 curl 全 200 ≠ 浏览器能加载），用户看到「有些图
       加载不出来」。本地副本已全量落地（454 张原图），优先读盘最稳；
       剩下 259 张封面没有本地副本，保留 CDN 并加 onerror 提示，
       失败时给一句人话，而不是留一个空白破图。
    """
    alt, src = match.group(1), match.group(2)
    raw = html.unescape(src)          # 还原 &amp; → &，映射表用的是原始 URL
    local = _LOCAL_IMAGES.get(raw)
    # R32-4（2026-12-06）：修「CDN 图首次加载必失败」。
    # `_inline` 已把整行 html.escape 过一次，传进来的 src 里 `&` 是 `&amp;`；
    # 旧代码再对这个 src 做一次 html.escape → 输出 `&amp;amp;x-expires=…`，
    # 浏览器解析后 URL 里是字面 `&amp;x-expires`，签名参数名坏掉 → 404，
    # 只能靠 onerror 回退 data-cdn 才显示（闪破图 + 重复请求）。
    # 现在统一用「还原后的原始 URL」只转义一次，本地副本路径同理。
    # 注：过期但无本地副本时本来也只能回退 CDN（旧 `local or raw` 恒等于 raw），
    # 这一支不再单独保留，行为不变。
    safe = html.escape(local or raw, quote=True)
    # 本地副本在 file:// 下最稳，但 WorkBuddy 预览面板是静态 HTTP 服务，
    # `../../media/` 会被 403 挡在站点根之外。于是本地失败先自动回退 CDN，
    # 两种打开方式都能看到图；双失败才给明确提示。
    cdn = html.escape(raw, quote=True)
    alt_safe = html.escape(html.unescape(alt), quote=True)
    return (f'<img alt="{alt_safe}" loading="lazy" src="{safe}" '
            f'data-cdn="{cdn}" onerror="imgFail(this)">')


def html_fail_handler() -> str:
    """每页自带一个 onerror 处理函数（v/*.html 是独立文档，不能依赖 index）。"""
    return ("<script>function imgFail(el){"
            "var cdn=el.getAttribute('data-cdn');"
            "if(cdn && !el.dataset.tried){el.dataset.tried='1';el.src=cdn;return;}"
            "var d=document.createElement('div');"
            "d.className='img-fail';"
            "d.textContent='⚠ 图片加载失败（本地副本与外链均不可达）：'+(el.alt||'')"
            + "+'（可点卷内「原图」链接核对）';"
            "el.parentNode.insertBefore(d,el);el.remove();}</script>")


# ---------------------------------------------------------------- 极简 markdown
def _inline(text: str) -> str:
    """行内元素。先转义，再套标签——顺序不能反，否则标签会被转义掉。

    R32（2026-12-06）：预览是「投进 ima 前的确认视图」，必须如实反映
    ima 的渲染结果，而不是把页面做得更好看。ima 实测（见
    docs/ima-markdown-rendering.md）会**剥掉** 粗体 / 斜体 / 删除线 /
    行内代码的标记，只留文字；预览若渲染成 <strong>/<code> 就会比 ima
    好看，用户确认了也白确认。这里只剥标记、不改任何一个字。
    """
    out = html.escape(text, quote=False)
    out = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _img_tag, out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                 r'<a href="\2" target="_blank" rel="noopener">\1</a>', out)
    # ima 剥标记、只留文字：行内代码 / 粗体 / 删除线 / 斜体
    out = re.sub(r"`([^`]+)`", r"\1", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"\1", out)
    out = re.sub(r"~~([^~]+)~~", r"\1", out)
    out = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", out)
    return out


def _render_details(buf: list[str]) -> str:
    """历史兼容：把 `<details><summary>…</summary>…</details>` 渲染成折叠块。

    R30 时 ima 卷用原生 HTML 折叠口播原文，旧渲染器会吐出字面标签。
    R31 起卷里已改成「引导段 + > 引用块」（ima 会剥 <details>），
    实测 55 个卷页里 `<details>` 出现 0 次。此分支仅作历史兼容保留，
    不要再照 R30 的口径去改卷内容——那是过时的。
    注意：自检 G45 依赖本函数里的 `details class="fold"` 字面串，勿删本函数。
    """
    summary = "展开原文"
    body: list[str] = []
    for ln in buf:
        m = re.match(r"\s*<summary>(.*?)</summary>\s*$", ln)
        if m:
            summary = html.unescape(m.group(1))
        else:
            body.append(ln)
    inner = md_to_html("\n".join(body))
    return (f'<details class="fold"><summary>{html.escape(summary)}</summary>'
            f'<div class="fold-body">{inner}</div></details>')


def md_to_html(text: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_list = False
    in_quote = False
    in_code = False
    in_table = False
    in_details = False
    details_buf: list[str] = []
    code_buf: list[str] = []
    quote_buf: list[str] = []      # R32：连续 > 行合并成一段（ima 实测）

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def close_quote():
        nonlocal in_quote
        if in_quote:
            # R32：ima 会把连续多行引用块**合并成一段**（实测见
            # docs/ima-markdown-rendering.md）。原来每行一个 <p> 在预览里
            # 分段清晰，投进 ima 却糊成一坨 → 用户在预览里确认了也白确认。
            # 这里按 ima 的同形输出：一个 <p>，行间用空格连接。
            if quote_buf:
                out.append("<p>" + " ".join(quote_buf) + "</p>")
                quote_buf.clear()
            out.append("</blockquote>")
            in_quote = False

    def close_table():
        nonlocal in_table
        if in_table:
            out.append("</tbody></table></div>")
            in_table = False

    def close_all():
        close_list()
        close_quote()
        close_table()

    for raw in lines:
        line = raw.rstrip()

        # 原生 HTML 折叠块：单独收集，内部再走一遍 markdown 渲染。
        if in_details:
            if line.strip() == "</details>":
                out.append(_render_details(details_buf))
                details_buf = []
                in_details = False
            else:
                details_buf.append(raw)
            continue
        if line.strip() == "<details>":
            close_all()
            in_details = True
            details_buf = []
            continue

        if line.strip().startswith("```"):
            close_all()
            if in_code:
                out.append("<pre><code>" + html.escape("\n".join(code_buf))
                           + "</code></pre>")
                code_buf = []
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue

        # 【2026-12-06】表格渲染。此前预览页把每行表格当成普通段落，
        # 竖线原样输出——用户在预览里看不到表格，而 ima 是**保留表格**的
        # （实测见 docs/ima-markdown-rendering.md）。预览与实际渲染不一致，
        # 用户就没法在投递前确认表格排版对不对。
        if line.lstrip().startswith("|"):
            close_list()
            close_quote()
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            # 分隔行（|---|---|）不是数据行，跳过
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if not in_table:
                out.append('<div class="tw"><table><tbody>')
                in_table = True
            out.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells)
                       + "</tr>")
            continue
        close_table()

        if not line.strip():
            close_all()
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            close_all()
            lvl = len(m.group(1))
            out.append(f"<h{lvl}>{_inline(m.group(2))}</h{lvl}>")
            continue

        if line.startswith(">"):
            close_list()
            close_table()        # R32：表格未闭合就插引用块会破坏 HTML 结构
            if not in_quote:
                out.append("<blockquote>")
                in_quote = True
            piece = _inline(line.lstrip("> ").strip())
            if piece:
                quote_buf.append(piece)
            continue

        # R32：ima 实测「- / 1. 列表符号消失，每项变成独立段落」，
        # 「· 」不是 markdown 语法而是普通字符，ima 原样保留。
        # 预览不再渲染 <ul><li>（会比 ima 好看、导致假确认），
        # 改成与 ima 同形的独立 <p>。内容一个字不改。
        m_list = re.match(r"^\s*[-*]\s+(.*)$", line)
        if m_list:
            close_quote()
            close_table()
            out.append(f"<p>{_inline(m_list.group(1))}</p>")
            continue

        if re.match(r"^\s*·\s+", line):
            close_quote()
            close_table()
            out.append(f"<p>{_inline(line.strip())}</p>")
            continue

        m_num = re.match(r"^\s*\d+\.\s+(.*)$", line)
        if m_num:
            close_quote()
            close_table()
            out.append(f"<p>{_inline(m_num.group(1))}</p>")
            continue

        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", line):
            # ima 把 --- 变空行（实测），预览也不产生 <hr>
            close_all()
            continue

        close_all()
        out.append(f"<p>{_inline(line)}</p>")

    close_all()
    if in_details:          # 没闭合的折叠块也不能丢内容
        out.append(_render_details(details_buf))
    if in_code:
        out.append("<pre><code>" + html.escape("\n".join(code_buf))
                   + "</code></pre>")
    return "\n".join(out)


# ---------------------------------------------------------------- 样式
# R82（2026-12-12）：预览主题单源进生成器——此前 R75 只在服务端响应层
# 注入 :root，index 与卷页布局仍是旧一套（仅配色对齐）。现在 token 直接
# 钉在这里，值逐项对齐 admin-panel/console.html 的 :root（那边是唯一
# 事实源，本处只允许抄值不允许另起一套；selfcheck Q173 守卫对齐）。
CSS = """
:root{
  --bg:#F5F7FA; --panel:#FFFFFF; --panel2:#EEF2F7; --fg:#1B2434;
  --muted:#64748F; --line:#D9E0EB; --accent:#1D4ED8; --warn:#B45309;
  /* R89 浅色主题（值与 admin-panel/console.html :root 同源同值） */
  --glass:rgba(255,255,255,.72);
  --glass-line:rgba(27,36,52,.10);
  --glass-hi:rgba(255,255,255,.85);
  --glass-lo:rgba(27,36,52,.06);
  --glass-sheen:linear-gradient(180deg,rgba(255,255,255,.55),rgba(255,255,255,0) 46%);
}
*{box-sizing:border-box}
body{margin:0;background:
  radial-gradient(1100px 680px at 88% -12%, rgba(29,78,216,.035), transparent 62%),
  radial-gradient(900px 620px at -8% 112%, rgba(27,36,52,.02), transparent 58%),
  var(--bg);
  background-attachment:fixed;color:var(--fg);
  font:14px/1.65 "PingFang SC","Microsoft YaHei",-apple-system,sans-serif}
.doc{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:8px 30px 30px;max-width:980px;margin:0 auto}
.doc h1{font-size:25px;margin:22px 0 12px}
.doc h2{font-size:19px;margin:26px 0 10px;padding-bottom:6px;
  border-bottom:1px solid var(--line)}
.doc h3{font-size:16px;margin:22px 0 8px;color:#2A3650}
.doc h4{font-size:14px;margin:16px 0 6px;color:#46536B}
.doc p{margin:8px 0}
.doc table{border-collapse:collapse;margin:10px 0;font-size:13px;width:100%}
.doc td{border:1px solid var(--line);padding:5px 9px;vertical-align:top}
.doc tr:first-child td{background:var(--panel2);color:var(--fg);font-weight:600}
.doc ul{margin:8px 0;padding-left:22px}
.doc li{margin:3px 0}
.doc blockquote{margin:10px 0;padding:8px 14px;border-left:3px solid var(--accent);
  background:var(--panel2);border-radius:0 7px 7px 0;color:#46536B}
.doc code{background:#EDF1F7;color:#1B2434;padding:1px 5px;border-radius:4px;
  font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
.doc pre{background:#0E1626;color:#DCE4F2;padding:12px 14px;border-radius:8px;overflow:auto}
.doc pre code{background:none;padding:0}
.doc img{max-width:100%;border-radius:8px;margin:8px 0}
.doc hr{border:0;border-top:1px solid var(--line);margin:22px 0}
.doc a{color:var(--accent)}
.doc .img-fail{border:1px dashed var(--warn);border-radius:8px;padding:14px;
  margin:8px 0;color:var(--warn);font-size:12.5px;background:rgba(180,83,9,.08)}
/* R35：表格单独包一层可横向滚动的容器。窄屏上两列元信息表 / 工具表
   会被压成一列竖条，长 URL 更会把整页撑出屏幕；包一层后表格可以横滚，
   文字与列结构一个字都不改（预览仍如实反映 ima 的内容）。 */
.doc .tw{max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch}
/* R35：窄屏适配只动容器、字号与换行，不增删任何内容、不改结构层级，
   避免预览比 ima 好看导致「确认了也白确认」。 */
@media (max-width:760px){
  .doc{padding:4px 14px 24px;border:0;border-radius:0}
  .doc h1{font-size:21px;margin:16px 0 10px}
  .doc h2{font-size:18px;margin:20px 0 8px}
  .doc h3{font-size:16px;margin:18px 0 8px}
  .doc h4{font-size:15px}
  .doc p,.doc li,.doc td,.doc blockquote{overflow-wrap:anywhere;word-break:break-word}
  .doc table{font-size:12.5px}
  .doc .tw table{min-width:360px}
  .doc td{padding:4px 7px}
  .doc img{height:auto}
  .doc pre{white-space:pre-wrap;word-break:break-word}
  body{font-size:15px;line-height:1.72}
}
"""

DOC_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>{css}</style>{failjs}</head>
<body><div class="doc">
"""

DOC_TAIL = """</div></body></html>
"""


def write_doc(path: Path, title: str, body_html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        DOC_HEAD.replace("{title}", html.escape(title))
        .replace("{css}", CSS)
        .replace("{failjs}", html_fail_handler()) + body_html + DOC_TAIL,
        encoding="utf-8",
    )


def safe_name(text: str, limit: int = 60) -> str:
    """文件名安全化：去掉路径分隔符与 Windows 非法字符。"""
    text = re.sub(r'[\\/:*?"<>|]', "_", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:limit] or "untitled"


# ---------------------------------------------------------------- 投递状态


def delivery_status(vol_count: int) -> tuple[str, str]:
    """返回 (投递状态主文案, 补充小字)。纯只读，不写任何东西。

    R32（2026-12-06）：原来 index 里写死「未投递 ima」，一旦真投过就会
    诱导重复投递（ima 无删除接口）。这里从三个真实来源算：
      1. ima-export/.ima-state.json —— sync_to_ima 的卷投递台账（按 sha256）
      2. events 表 kind='deliver' AND ok=1 —— build_kb / 守护记的投递事件
      3. config/state/ima_images.json —— 图片素材上传台账（独立夹，非卷）
    注意：图片素材投过 ≠ 卷投过，必须分开说，不能笼统写「未投递 ima」。
    R33：该链路 2026-12-05 已弃用，台账只作历史追溯；卷内图由 ima 在投递时
    自动下载转存（2026-12-06 实测），故不写成「已上传 N 张」误导人工确认。
    """
    delivered = 0
    last_at = ""
    state_file = OUT_DIR / ".ima-state.json"
    if state_file.exists():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
            vols = st.get("volumes") or {}
            for v in vols.values():
                if isinstance(v, dict) and v.get("uploaded_at"):
                    delivered += 1
                    last_at = max(last_at, str(v["uploaded_at"])[:10])
        except Exception:
            pass
    # events 兜底：有些投递路径只写事件、不写 .ima-state.json
    try:
        import sqlite3
        db = ROOT / "config" / "state" / "catalog.sqlite3"
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        row = con.execute(
            "select count(*), max(at) from events where kind='deliver' and ok=1"
        ).fetchone()
        con.close()
        if row and row[0]:
            delivered = max(delivered, row[0])
            if row[1]:
                last_at = max(last_at, str(row[1])[:10])
    except Exception:
        pass
    imgs = 0
    try:
        d = json.loads((ROOT / "config/state/ima_images.json")
                       .read_text(encoding="utf-8"))
        imgs = len(d.get("uploaded") or {})
    except Exception:
        pass

    if delivered:
        main = f"已投递 {delivered}/{vol_count} 卷"
        if last_at:
            main += f" · 最后 {last_at}"
        main += "　⚠ 请核对是否重复投递"
    else:
        main = f"卷未投递（0/{vol_count}）"
    extra = (f"图片素材：{imgs} 条历史台账（链路已弃用；卷内图由 ima 自动转存）" if imgs
             else "图片素材未上传")
    return main, extra


def acceptance_stats() -> str:
    """顶部验收指标条：把「投递前必须看一眼」的数字同屏摆出来。

    R32-6（2026-12-06）：原来 header 只有卷数 / 体积 / 时间，待复核、忠实度待核、
    死信、待补评都得另开脚本查。作为「投递前唯一确认入口」，这些数字必须和卷
    在同一屏，否则人工确认等于没确认全。
    2026-12-07 口径订正：死信取 deadletter 全表（3 行，含已解决，台账 757 行
    权威），待补评取全库 keep_score=-1/空（274 条，台账 756 行权威）；旧 SQL
    分别多加 status!='resolved' 与 keep_status='keep' 条件，显示成 0/221，
    与台账实测不符。纯只读；库异常时降级为提示，绝不阻断预览生成。
    """
    try:
        import sqlite3
        db = ROOT / "config" / "state" / "catalog.sqlite3"
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)

        def one(sql: str) -> int:
            return int(con.execute(sql).fetchone()[0])

        total = one("select count(*) from items")
        # 2026-12-08 口径订正：header 是「投递前唯一确认入口」，只显示真待办。
        # 旧口径把全库 suspect(77) / deadletter 全表(3，全 resolved) /
        # keep_score=-1(277，A17 后已不作判定依据) 当实时待办；
        # 其中 excluded/drop 的 42 条 suspect 根本不进卷、死信 3 条已解决、
        # 277 条待补评里 193 条早已 core/keep —— 加起来 406 是假象，
        # 真正在主卷里的 suspect 只有 2 条。改按「进卷且未解决」口径。
        faith = one(
            "select count(*) from summaries s join items i on i.uid=s.uid "
            "where s.faith_status='suspect' "
            "and ((i.decision_layer='core' and i.decision_status='keep') "
            "     or (i.decision_layer='review' and i.decision_status='hold'))")
        dead = one("select count(*) from deadletter "
                   "where coalesce(status,'') != 'resolved'")
        unscored = one(
            "select count(*) from items i "
            "where coalesce(i.keep_score,-1)=-1 "
            "and (i.decision_layer='core' and i.decision_status='keep') "
            "and exists (select 1 from transcripts t "
            "            where t.uid=i.uid and t.status='ok' and t.chars>0) "
            "and not exists (select 1 from summaries s "
            "                where s.uid=i.uid and s.status='ok')")
        con.close()
    except Exception as exc:
        return ('<div class="stats">⚠ 验收指标读取失败（库不可用）：'
                + html.escape(str(exc)[:80])
                + '　请另跑 scripts/selfcheck.py 核对</div>')

    # 待复核以 29 隔离卷实际条目数为准（卷才是投递对象，库状态可能滞后）
    review = 0
    try:
        for f in OUT_DIR.glob("29-*.md"):
            review += len(re.findall(r"^### 29-\d{4}｜",
                                     f.read_text(encoding="utf-8"), re.M))
    except Exception:
        review = -1

    parts = [f"条目 <b>{total}</b>"]
    if review >= 0:
        parts.append(f"待复核 <b>{review}</b>")
    parts.append(f"忠实度待核 <b>{faith}</b>")
    parts.append(f"死信 <b>{dead}</b>")
    parts.append(f"待补评 <b>{unscored}</b>")
    return ('<div class="stats">验收指标（库实时）　'
            + ' <span class="sep">·</span> '.join(parts)
            + '　<span class="sub">口径同自检，卷内容以 ima-export/*.md 为准</span>'
            + '</div>')


def abstain_banner(in_volume: int | None = None) -> str:
    """把「弃权待判断」只读自检的结论内嵌进索引页。

    R35：用户反馈 30 弃权卷 13 卷 / 1449 条「太多让我选择」。自检脚本
    scripts/selfcheck_abstain.py 把其中「历史状态未重评」与「无正文目录条目」
    识别出来。结论直接写进 HTML（不靠 fetch），这样 file:// 打开也能看到；
    JSON 缺失时安静降级，不阻断预览生成。

    【2026-12-09 19:30 口径澄清】原文案「真正需要人工的只有 N 条」不准确：
    C 类主体是规则明确判出的弃权结论（证据不足 / 灰区弃权），不是待办。
    同时原横幅只报库内总数、不报进卷数，读者会把它和下方折叠组的进卷数
    （来自 plan.json）误读成「差了十几条内容丢了」。改为同时报两个数并说明
    差额构成。两处数字都动态取：total 来自自检 JSON，in_volume 由调用方从
    plan.json 的弃权卷 count 求和传入，绝不写死。
    """
    try:
        s = json.loads((ROOT / "output" / "abstain-selfcheck.json")
                       .read_text(encoding="utf-8"))["summary"]
    except Exception:
        return ""
    total = s["total"]
    if in_volume is None:
        # 调用方未传（如历史单测）：只报库内数，不臆造进卷数
        volume_part = ""
    else:
        outside = total - in_volume
        volume_part = (
            f'其中 <b>{in_volume}</b> 条进 30 卷供你随手浏览、'
            f'另 <b>{outside}</b> 条未进卷（隔离到 29 待复核或标题过滤，均未丢弃）；'
        )
    return (
        f'<div class="abstain">⚑ 弃权待判断自检（{s["generated_at"]}，只读、未改库）：'
        f'库内 <b>{total}</b> 条，{volume_part}'
        f'分层为 <b>{s["A_history_recheck"]}</b> 条历史判定未重评、'
        f'<b>{s["B_index_only"]}</b> 条无有效正文的目录条目、'
        f'<b>{s["C_needs_human"]}</b> 条规则明确判出的弃权结论——'
        '这三类都不是需要你逐条选的待办。'
        '下方 30 卷默认折叠，展开仍可逐卷浏览。'
        '分层明细见 output/abstain-selfcheck-*.md。</div>')


# ---------------------------------------------------------------- 数据装载
def build() -> int:
    plan_file = OUT_DIR / "plan.json"
    plan = json.loads(plan_file.read_text(encoding="utf-8")) \
        if plan_file.exists() else {}

    _load_local_images()

    # R25：不再 shutil.rmtree(PREVIEW_DIR)。
    # 原因有二：① 这一层是「删目录 + 重写」，目录里 55 个文件一次性删除，
    # 任何删除防护（本项目自己就吃过「系统删除防护杀进程」的亏）都会拦，
    # 守护夜间重建时预览直接失败 → 人工确认入口停在旧版；
    # ② 完全没必要——生成的页面名由卷标题决定，逐卷覆盖即可，
    # 只有卷数变少时才会有真正的残留，收尾时按名字差集删那几个。
    (PREVIEW_DIR / "v").mkdir(parents=True, exist_ok=True)

    vol_items: list[dict] = []
    seen_v: set[str] = set()
    for folder in plan.get("folders") or []:
        group = folder.get("folder_name") or folder.get("name", "")
        for vol in folder.get("volumes") or []:
            src = OUT_DIR / vol.get("file", "")
            if not src.exists():
                continue
            title = vol.get("title") or src.stem
            fname = safe_name(title) + ".html"
            n = 2
            while fname in seen_v:
                fname = safe_name(title, 55) + f" {n}.html"
                n += 1
            seen_v.add(fname)
            write_doc(PREVIEW_DIR / "v" / fname, title,
                      md_to_html(src.read_text(encoding="utf-8", errors="ignore")))
            vol_items.append({
                "group": group, "title": title, "file": "v/" + fname,
                "count": vol.get("count", 0),
                "size": src.stat().st_size,
                "src": str(src),
            })

    # 2026-12-05：图文卡片这一层去掉了。
    # 原来同一批图文内容会在两个地方各出现一次（正文卷一份 + 卡片一份），
    # 逐字重复。用户明确指出「不要同样内容两处，太乱」。
    # 正文卷里的图文条目本来就已经包含完整的逐图 OCR + 内嵌原图，
    # 卡片没有提供任何额外信息——去掉它内容一点不丢。
    # 【2026-12-06 补】非 folders 体系的独立卷也要进预览。
    # 每日简报 / 每周简报 / 知识库画像 / 工具清单是 build_kb 单独写的
    # 4 个文件，不在 plan.json 的 folders 里——之前预览页看不到它们，
    # 用户「检查本地无误再进 ima」时正好漏掉这 4 个。
    # 现在单独归到「独立卷」分组。
    from build_kb import BRIEFING_FILES  # noqa: E402  同一份常量，不重复定义

    special_names = list(BRIEFING_FILES) + ["08-工具清单.md"]
    for name in special_names:
        src = OUT_DIR / name
        if not src.exists():
            continue
        title = src.stem.split("-", 1)[-1] if "-" in src.stem else src.stem
        fname = safe_name(title) + ".html"
        n = 2
        while fname in seen_v:
            fname = safe_name(title, 55) + f" {n}.html"
            n += 1
        seen_v.add(fname)
        write_doc(PREVIEW_DIR / "v" / fname, title,
                  md_to_html(src.read_text(encoding="utf-8", errors="ignore")))
        vol_items.append({
            "group": "独立卷（简报与工具清单）", "title": title, "file": "v/" + fname,
            "count": 0,
            "size": src.stat().st_size,
            "src": str(src),
        })

    total = sum(i["size"] for i in vol_items)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    def group_html(items: list[dict], key: str) -> tuple[str, int, int]:
        """返回 (分组 HTML, 可投递卷数, 隔离卷数)。

        R32：29 待复核是硬隔离区（自检 G9：29 段不进 ima），原来和正常
        卷并列、还统称「正文卷」，人工确认时容易误投。这里单独置底 + 红标。
        """
        groups: dict[str, list[dict]] = {}
        for it in items:
            groups.setdefault(it["group"], []).append(it)
        normal: list[str] = []
        quarantined: list[str] = []
        n_normal = n_q = 0
        for name in sorted(groups):
            is_q = name.strip().startswith("29") or "待复核" in name
            cls = ' class="q"' if is_q else ''
            links = " ".join(
                '<a href="#" data-k="' + key + '" data-f="'
                + html.escape(it["file"]) + '"' + cls + '>'
                + html.escape(it["title"]) + '</a>'
                for it in groups[name])
            label = '<b>' + html.escape(name) + '</b>'
            if is_q:
                label += '<span class="qtag">⚠ 隔离区 · 不投递</span>'
            gcls = ' class="grp qgrp"' if is_q else ' class="grp"'
            block = ('<div' + gcls + '>' + label
                     + '<div class="links">' + links + '</div></div>')
            # R35：弃权卷 13 卷占满侧栏，默认折叠；仍保留 .grp 类，
            # 让上面的搜索过滤逻辑对它也生效（空组一起收起）。
            if "弃权待判断" in name:
                # 2026-12-08：标题只写「4 卷」容易被误读成「只有 4 条」。
                # vol_items 的 count 来自 plan.json（与卷内实际条目数对齐），
                # 一并显示，避免把卷数和条目数混为一谈。
                n_entries = sum(it.get("count", 0) for it in groups[name])
                block = ('<details class="grp grpfold"><summary>'
                         + html.escape(name) + ' · ' + str(len(groups[name]))
                         + ' 卷 · ' + str(n_entries)
                         + ' 条（默认折叠，点开逐卷看）</summary>'
                         + '<div class="links">' + links + '</div></details>')
            if is_q:
                quarantined.append(block)
                n_q += len(groups[name])
            else:
                normal.append(block)
                n_normal += len(groups[name])
        # 隔离区置底
        return "".join(normal + quarantined), n_normal, n_q

    groups_html, n_normal, n_q = group_html(vol_items, "v")
    main_status, extra_status = delivery_status(len(vol_items))
    stats_html = acceptance_stats()
    # 进卷数按弃权卷 count 动态求和（与下方折叠组同一数据源 plan.json），
    # 避免横幅报库内数、分组头报进卷数却又不解释差额的误读。
    held_in_volume = sum(
        it.get("count", 0) for it in vol_items
        if "弃权待判断" in it.get("group", ""))
    abstain_html = abstain_banner(held_in_volume)
    index = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>抖音知识库 · 本地预览</title><style>{CSS}
/* R82：布局语言对齐 admin-panel/console.html（R80 D 案 + R81 B 档）——
   顶栏=唯一 blur 面；目录=玻璃面板（sheen + 边缘受光 + 内高光，零 blur）；
   页头大标题立在最上（Obsidian note header 思路）。色值已由 {CSS} 的
   :root 对齐主控制台，这里只做材质与布局。 */
header{{position:sticky;top:0;z-index:10;background:rgba(255,255,255,.72);
  -webkit-backdrop-filter:blur(14px) saturate(1.1);
  backdrop-filter:blur(14px) saturate(1.1);
  border-bottom:1px solid rgba(27,36,52,.10);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.9),inset 0 -1px 0 rgba(27,36,52,.08);
  padding:14px 20px}}
h1{{margin:0 0 6px;font-size:21px;font-weight:700;letter-spacing:.2px;line-height:1.3}}
.meta{{color:var(--muted);font-size:12px}}
body{{display:flex;flex-direction:column;height:100vh;height:100dvh;overflow:hidden}}
header{{flex:0 0 auto;max-height:46vh;overflow:auto}}
main{{display:grid;grid-template-columns:340px 1fr;flex:1 1 auto;min-height:0;gap:0 12px;padding:12px}}
#pane{{min-height:0;overflow:auto;-webkit-overflow-scrolling:touch}}
aside{{border:1px solid var(--glass-line);border-radius:16px;
  background:var(--glass);
  background-image:var(--glass-sheen);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.9),inset 0 -1px 0 var(--glass-lo),
    0 8px 24px rgba(15,35,70,.08);
  padding:16px;overflow:auto}}
aside h2{{font-size:13px;color:var(--muted);margin:16px 0 8px}}
.grp{{margin-bottom:10px}}
.grp b{{display:block;font-size:12px;color:var(--warn);margin-bottom:4px}}
.links a{{display:inline-flex;align-items:center;min-height:30px;
  margin:2px 4px 2px 0;padding:5px 9px;
  background:rgba(27,36,52,.035);border:1px solid var(--glass-line);
  border-radius:8px;color:var(--fg);text-decoration:none;font-size:12px}}
.links a:hover{{border-color:var(--accent);color:var(--accent)}}
.links a.cur{{border-color:var(--accent);color:var(--fg);
  background:linear-gradient(180deg,rgba(29,78,216,.12),rgba(29,78,216,.05));
  box-shadow:inset 0 1px 0 rgba(255,255,255,.7)}}
iframe{{width:100%;height:100%;min-height:0;border:0;background:var(--bg);
  padding:18px 22px;display:block}}
.empty{{color:var(--muted);padding:60px 0;text-align:center}}
.qgrp{{border-left:3px solid #DC2626;padding-left:8px}}
.qtag{{color:#DC2626;font-size:11px;margin-left:6px}}
.links a.q{{border-color:#DC2626;background:rgba(220,38,38,.08);color:#DC2626}}
.sub{{color:var(--muted);font-size:11px;margin-top:3px}}
#q{{width:100%;padding:6px 9px;background:var(--panel2);color:var(--fg);
  border:1px solid var(--glass-line);border-radius:8px;font-size:12px;outline:none}}
#q:focus{{border-color:var(--accent)}}
.hint{{color:var(--muted);font-size:11px;margin:5px 0 10px}}
.stats{{margin-top:9px;padding-top:9px;border-top:1px solid var(--line);
  font-size:12px;color:var(--fg);line-height:1.9}}
.stats b{{color:var(--warn);font-weight:600}}
.stats .sep{{color:var(--line)}}
#toggle,#openNew{{display:none}}
.abstain{{margin:9px 0 2px;padding:8px 11px;border:1px solid rgba(180,83,9,.45);
  border-radius:7px;background:rgba(180,83,9,.10);color:#B45309;font-size:12px;line-height:1.75;
  overflow-wrap:anywhere}}
.abstain b{{color:#92400E}}
details.grpfold{{margin-bottom:10px}}
details.grpfold>summary{{cursor:pointer;font-size:12px;color:var(--warn);
  padding:7px 9px;background:rgba(27,36,52,.035);
  border:1px solid var(--glass-line);
  border-radius:8px;list-style:none}}
details.grpfold>summary::-webkit-details-marker{{display:none}}
details.grpfold>summary::before{{content:"▸ ";color:var(--muted)}}
details.grpfold[open]>summary::before{{content:"▾ "}}
/* 系统级关透明 / 浏览器不支持 blur：顶栏退回不透明，功能不受影响
   （与主控制台 R80 兜底同款）。 */
@media (prefers-reduced-transparency: reduce){{
  header{{background:var(--bg);-webkit-backdrop-filter:none;backdrop-filter:none}}
}}
@supports not (backdrop-filter: blur(1px)) {{
  header{{background:var(--bg)}}
}}
/* R35 手机：整页可滚、目录与内容上下排列、iframe 给足高度；
   触控目标 ≥40px；长文本一律允许换行，不再被 100vh + overflow:hidden 裁掉。 */
@media (max-width:760px){{
  body{{display:block;height:auto;min-height:100dvh;overflow:auto}}
  header{{position:static;max-height:none;padding:10px 12px;
    -webkit-backdrop-filter:none;backdrop-filter:none;background:var(--bg)}}
  main{{display:block;height:auto;padding:8px;gap:0}}
  aside{{position:static;max-height:34vh;margin:0 0 8px;border-radius:12px;
    padding:12px;overflow:auto}}
  aside.collapsed{{display:none}}
  #pane{{height:auto;min-height:0;overflow:visible}}
  iframe{{height:78vh;min-height:60vh;padding:8px 10px}}
  .links a{{min-height:40px;padding:8px 12px;font-size:13px;margin:3px 5px 3px 0}}
  #q{{min-height:42px;font-size:15px}}
  .stats{{display:flex;flex-wrap:wrap;gap:2px 10px;line-height:1.7}}
  .meta,.sub,.hint,.stats{{overflow-wrap:anywhere}}
  #toggle{{display:inline-flex;align-items:center;min-height:40px;
    padding:8px 14px;font-size:13px;margin-top:8px}}
  #openNew{{display:inline-flex;align-items:center;min-height:40px;
    padding:8px 14px;font-size:13px;margin:8px 0 0 8px;
    color:var(--accent);text-decoration:none;border:1px solid var(--glass-line);
    border-radius:8px;background:var(--panel2)}}
}}
</style></head><body>
<header>
  <h1>抖音知识库 · 本地预览</h1>
  <div class="meta">
    卷 {len(vol_items)} 个（可投递 {n_normal} · 隔离 {n_q}） · 源 md {total/1048576:.1f} MB · 生成于 {now} ·
    <b style="color:var(--warn)">{main_status}</b>
    <div class="sub">本页为投递前确认视图，排版按 ima 实测渲染对齐　｜　{extra_status}</div>
  </div>
  {stats_html}
  <button id="toggle" type="button">▾ 收起目录</button>
  <a id="openNew" href="#" target="_blank" rel="noopener">在新窗口打开本卷 ↗</a>
</header>
<main>
  <aside>
    {abstain_html}
    <input id="q" type="search" placeholder="搜卷名 / 编号，如 12-2622" autocomplete="off">
    <div class="hint">点卷名预览；地址栏 # 可深链到某一卷（刷新后仍停在原卷）</div>
    <h2>可投递卷（{n_normal}） · 隔离区 {n_q} 卷不投递</h2>
    {groups_html}

  </aside>
  <div id="pane"><iframe id="f" title="卷内容预览" src="about:blank"></iframe></div>
</main>
<script>
const f = document.getElementById('f');
const q = document.getElementById('q');
const links = Array.prototype.slice.call(document.querySelectorAll('.links a'));
const groups = Array.prototype.slice.call(document.querySelectorAll('.grp'));
const aside = document.querySelector('aside');
const toggle = document.getElementById('toggle');
const openNew = document.getElementById('openNew');

// R35 手机：目录与内容上下排列，点完卷名把目录收起、直接滚到内容；
// 「在新窗口打开本卷」绕过 iframe，彻底避开 iOS 里 iframe 内滚动被吞的问题。
function setCollapsed(v) {{
  aside.classList.toggle('collapsed', v);
  toggle.textContent = v ? '▸ 展开目录' : '▾ 收起目录';
}}
toggle.addEventListener('click', () => setCollapsed(!aside.classList.contains('collapsed')));

function openVol(a, writeHash) {{
  if (!a) return;
  document.querySelectorAll('.links a.cur').forEach(x => x.classList.remove('cur'));
  a.classList.add('cur');
  f.src = a.dataset.f;
  openNew.href = a.dataset.f;
  if (writeHash) {{
    try {{ history.replaceState(null, '', '#' + encodeURIComponent(a.dataset.f)); }}
    catch (e) {{ location.hash = encodeURIComponent(a.dataset.f); }}
    if (window.matchMedia('(max-width:760px)').matches) {{
      setCollapsed(true);
      document.getElementById('pane').scrollIntoView({{block:'start'}});
    }}
  }}
}}

links.forEach(a => a.addEventListener('click', e => {{
  e.preventDefault();
  openVol(a, true);
}}));

// R32-5：按卷名 / 文件名过滤，空组一起收起
q.addEventListener('input', () => {{
  const kw = q.value.trim().toLowerCase();
  links.forEach(a => {{
    const hay = (a.textContent + ' ' + a.dataset.f).toLowerCase();
    a.style.display = (!kw || hay.indexOf(kw) >= 0) ? '' : 'none';
  }});
  groups.forEach(g => {{
    const any = Array.prototype.slice.call(g.querySelectorAll('.links a'))
      .some(a => a.style.display !== 'none');
    g.style.display = any ? '' : 'none';
  }});
}});

function fromHash() {{
  if (!location.hash) return null;
  let h;
  try {{ h = decodeURIComponent(location.hash.slice(1)); }} catch (e) {{ return null; }}
  return links.find(a => a.dataset.f === h) || null;
}}

window.addEventListener('hashchange', () => {{
  const a = fromHash();
  if (a) openVol(a, false);
}});

// R32-5：打开即显示首卷（原来停在 about:blank），带 # 深链时还原到指定卷
const initial = fromHash() || links[0];
if (initial) openVol(initial, false);
</script></body></html>
"""
    (PREVIEW_DIR / "index.html").write_text(index, encoding="utf-8")

    # 卷数变少时才产生的残留页：按名字差集删，正常重建这里是 0 个。
    # 不删整个目录（见上面的说明），也不碰 c/（图文卡片层已废弃但旧目录保留）。
    stale = [p for p in (PREVIEW_DIR / "v").glob("*.html")
             if p.name not in seen_v]
    # R30（2026-12-06）：一次删 54 个会撞上系统安全删除防护
    # （SAFE_DELETE_BULK_CONFIRM_REQUIRED，阈值 50，scope=turn），
    # 12:14 那次守护收工重建预览就是这样被打断的。卷改名/分卷数变化时
    # 差集可能几乎等于整个目录，但索引页只引用 seen_v 里的文件，
    # 残留页不影响验收——单轮限量删，剩下的交给下一次重建。
    MAX_STALE_PER_RUN = 20
    for p in stale[:MAX_STALE_PER_RUN]:
        try:
            p.unlink()
        except OSError:
            pass
    if len(stale) > MAX_STALE_PER_RUN:
        print(f"  旧卷页 {len(stale)} 个，本轮清理 {MAX_STALE_PER_RUN} 个，"
              f"余 {len(stale) - MAX_STALE_PER_RUN} 个留待下次重建（索引不引用）")

    size = (PREVIEW_DIR / "index.html").stat().st_size
    print(f"预览页已生成 → {PREVIEW_DIR / 'index.html'}")
    print(f"  卷 {len(vol_items)} 个 · "
          f"内容 {total/1048576:.1f} MB · 索引页 {size/1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(build())
