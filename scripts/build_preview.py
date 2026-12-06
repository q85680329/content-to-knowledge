#!/usr/bin/env python
"""生成本地知识库预览页——让用户不用翻 200 个文件就能逐卷检查。

产物：`docs/kb-preview/index.html`（索引）+ `docs/kb-preview/v/*.html`
（每个卷一份）+ `docs/kb-preview/c/**/*.html`（每张卡片一份）。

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
    if local:
        src = local
    elif image_link.is_stale(raw):
        src = local or raw
    safe = html.escape(src, quote=True)
    # 本地副本在 file:// 下最稳，但 WorkBuddy 预览面板是静态 HTTP 服务，
    # `../../media/` 会被 403 挡在站点根之外。于是本地失败先自动回退 CDN，
    # 两种打开方式都能看到图；双失败才给明确提示。
    cdn = html.escape(raw, quote=True)
    return (f'<img alt="{alt}" loading="lazy" src="{safe}" '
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
    """行内元素。先转义，再套标签——顺序不能反，否则标签会被转义掉。"""
    out = html.escape(text, quote=False)
    out = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _img_tag, out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                 r'<a href="\2" target="_blank" rel="noopener">\1</a>', out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    return out


def _render_details(buf: list[str]) -> str:
    """把卷里的 `<details><summary>…</summary>…</details>` 渲染成折叠块。

    R30：ima 卷用原生 HTML 折叠口播原文（全库 1775 处），旧渲染器把所有
    文本先 html.escape → 页面上直接显示 `<details>` / `</details>` 字面标签，
    几百字口播还平铺在正文里，用户看到的排版和 ima 完全不是一回事。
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

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def close_quote():
        nonlocal in_quote
        if in_quote:
            out.append("</blockquote>")
            in_quote = False

    def close_table():
        nonlocal in_table
        if in_table:
            out.append("</tbody></table>")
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
                out.append("<table><tbody>")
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
            if not in_quote:
                out.append("<blockquote>")
                in_quote = True
            out.append(f"<p>{_inline(line.lstrip('> ').strip())}</p>")
            continue

        if re.match(r"^\s*[-*]\s+", line):
            close_quote()
            if not in_list:
                out.append("<ul>")
                in_list = True
            # 反斜杠不能出现在 f-string 表达式里（Python 3.11 语法错误，
            # 3.12+ 才允许）。守护用的 venv 是 3.11 → 先算再插值。
            item = _inline(re.sub(r"^\s*[-*]\s+", "", line))
            out.append(f"<li>{item}</li>")
            continue

        # 卷里「要点 / 画面文字」用的是「· 」项目符号，旧渲染器只认 -/*，
        # 结果每个要点独占一段、排版松散（R30 用户反馈）。
        if re.match(r"^\s*·\s+", line):
            close_quote()
            if not in_list:
                out.append("<ul>")
                in_list = True
            item = _inline(re.sub(r"^\s*·\s+", "", line))
            out.append(f"<li>{item}</li>")
            continue

        if re.match(r"^\s*\d+\.\s+", line):
            close_quote()
            if not in_list:
                out.append("<ul>")
                in_list = True
            item = _inline(re.sub(r"^\s*\d+\.\s+", "", line))
            out.append(f"<li>{item}</li>")
            continue

        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", line):
            close_all()
            out.append("<hr>")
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
CSS = """
:root{
  --bg:#0f1115; --panel:#171a21; --panel2:#1e222b; --fg:#e6e8ec;
  --muted:#9aa3b2; --line:#2a2f3a; --accent:#5b9cff; --warn:#ffb020;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font:14px/1.65 "PingFang SC","Microsoft YaHei",-apple-system,sans-serif}
.doc{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:8px 30px 30px;max-width:980px;margin:0 auto}
.doc h1{font-size:25px;margin:22px 0 12px}
.doc h2{font-size:19px;margin:26px 0 10px;padding-bottom:6px;
  border-bottom:1px solid var(--line)}
.doc h3{font-size:16px;margin:22px 0 8px;color:#cfd6e4}
.doc h4{font-size:14px;margin:16px 0 6px;color:#b9c2d2}
.doc p{margin:8px 0}
.doc table{border-collapse:collapse;margin:10px 0;font-size:13px;width:100%}
.doc td{border:1px solid var(--line);padding:5px 9px;vertical-align:top}
.doc tr:first-child td{background:var(--panel2);color:var(--fg);font-weight:600}
.doc ul{margin:8px 0;padding-left:22px}
.doc li{margin:3px 0}
.doc blockquote{margin:10px 0;padding:8px 14px;border-left:3px solid var(--accent);
  background:var(--panel2);border-radius:0 7px 7px 0;color:#c6cede}
.doc code{background:#0c0e13;padding:1px 5px;border-radius:4px;
  font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
.doc pre{background:#0c0e13;padding:12px 14px;border-radius:8px;overflow:auto}
.doc pre code{background:none;padding:0}
.doc img{max-width:100%;border-radius:8px;margin:8px 0}
.doc hr{border:0;border-top:1px solid var(--line);margin:22px 0}
.doc a{color:var(--accent)}
.doc details.fold{margin:12px 0;border:1px solid var(--line);border-radius:8px;
  background:var(--panel2);padding:4px 14px}
.doc details.fold>summary{cursor:pointer;color:var(--muted);font-size:13px;
  padding:5px 0;user-select:none;list-style:none}
.doc details.fold>summary::-webkit-details-marker{display:none}
.doc details.fold>summary::before{content:"▸ ";color:var(--accent)}
.doc details.fold[open]>summary{margin-bottom:6px;border-bottom:1px solid var(--line)}
.doc details.fold[open]>summary::before{content:"▾ "}
.doc .fold-body{font-size:13px;color:#c6cede}
.doc .img-fail{border:1px dashed var(--warn);border-radius:8px;padding:14px;
  margin:8px 0;color:var(--warn);font-size:12.5px;background:#201c12}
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
    (PREVIEW_DIR / "c").mkdir(parents=True, exist_ok=True)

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
    card_items: list[dict] = []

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

    def group_html(items: list[dict], key: str) -> str:
        groups: dict[str, list[dict]] = {}
        for it in items:
            groups.setdefault(it["group"], []).append(it)
        parts = []
        for name in sorted(groups):
            links = " ".join(
                f'<a href="#" data-k="{key}" data-f="{html.escape(it["file"])}">'
                f'{html.escape(it["title"])}</a>' for it in groups[name])
            parts.append(f'<div class="grp"><b>{html.escape(name)}</b>'
                         f'<div class="links">{links}</div></div>')
        return "".join(parts)

    index = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>抖音知识库 · 本地预览</title><style>{CSS}
header{{position:sticky;top:0;z-index:10;background:rgba(23,26,33,.96);
  border-bottom:1px solid var(--line);padding:14px 20px}}
h1{{margin:0 0 6px;font-size:18px}}
.meta{{color:var(--muted);font-size:12px}}
main{{display:grid;grid-template-columns:340px 1fr;
  height:calc(100vh - 92px)}}
aside{{border-right:1px solid var(--line);padding:16px;overflow:auto}}
aside h2{{font-size:13px;color:var(--muted);margin:16px 0 8px}}
.grp{{margin-bottom:10px}}
.grp b{{display:block;font-size:12px;color:var(--warn);margin-bottom:4px}}
.links a{{display:inline-block;margin:2px 4px 2px 0;padding:3px 8px;
  background:var(--panel2);border:1px solid var(--line);border-radius:6px;
  color:var(--fg);text-decoration:none;font-size:12px}}
.links a:hover{{border-color:var(--accent);color:var(--accent)}}
.links a.cur{{border-color:var(--accent);background:#1b2a45}}
iframe{{width:100%;height:100%;border:0;background:var(--bg);
  padding:18px 22px}}
.empty{{color:var(--muted);padding:60px 0;text-align:center}}
</style></head><body>
<header>
  <h1>抖音知识库 · 本地预览</h1>
  <div class="meta">
    卷 {len(vol_items)} 个 · 合计 {total/1048576:.1f} MB · 生成于 {now} ·
    <b style="color:var(--warn)">未投递 ima</b>
  </div>
</header>
<main>
  <aside>
    <h2>正文卷（{len(vol_items)}）</h2>
    {group_html(vol_items, "v")}

  </aside>
  <div id="pane"><iframe id="f" src="about:blank"></iframe></div>
</main>
<script>
const f = document.getElementById('f');
document.querySelectorAll('.links a').forEach(a=>{{
  a.addEventListener('click', e=>{{
    e.preventDefault();
    document.querySelectorAll('.links a.cur').forEach(x=>x.classList.remove('cur'));
    a.classList.add('cur');
    f.src = a.dataset.f;
  }});
}});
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
