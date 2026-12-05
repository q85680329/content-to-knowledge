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
import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "ima-export"
CARD_DIR = ROOT / "ima-export-cards"
PREVIEW_DIR = ROOT / "docs" / "kb-preview"


# ---------------------------------------------------------------- 极简 markdown
def _inline(text: str) -> str:
    """行内元素。先转义，再套标签——顺序不能反，否则标签会被转义掉。"""
    out = html.escape(text, quote=False)
    out = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)",
                 r'<img alt="\1" loading="lazy" src="\2">', out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                 r'<a href="\2" target="_blank" rel="noopener">\1</a>', out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    return out


def md_to_html(text: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_list = False
    in_quote = False
    in_code = False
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

    for raw in lines:
        line = raw.rstrip()

        if line.strip().startswith("```"):
            if in_code:
                out.append("<pre><code>" + html.escape("\n".join(code_buf))
                           + "</code></pre>")
                code_buf = []
                in_code = False
            else:
                close_list()
                close_quote()
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue

        if not line.strip():
            close_list()
            close_quote()
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            close_list()
            close_quote()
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
            out.append(f"<li>{_inline(re.sub(r'^\s*[-*]\s+', '', line))}</li>")
            continue

        if re.match(r"^\s*\d+\.\s+", line):
            close_quote()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(re.sub(r'^\s*\d+\.\s+', '', line))}</li>")
            continue

        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", line):
            close_list()
            close_quote()
            out.append("<hr>")
            continue

        close_list()
        close_quote()
        out.append(f"<p>{_inline(line)}</p>")

    close_list()
    close_quote()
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
"""

DOC_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>{css}</style></head>
<body><div class="doc">
"""

DOC_TAIL = """</div></body></html>
"""


def write_doc(path: Path, title: str, body_html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        DOC_HEAD.replace("{title}", html.escape(title))
        .replace("{css}", CSS) + body_html + DOC_TAIL,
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

    if PREVIEW_DIR.exists():
        shutil.rmtree(PREVIEW_DIR)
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

    card_items: list[dict] = []
    seen_c: set[str] = set()
    for p in sorted(CARD_DIR.rglob("*.md")):
        text = p.read_text(encoding="utf-8", errors="ignore")
        first = next((ln[2:].strip() for ln in text.split("\n")
                      if ln.startswith("# ")), p.stem)
        rel = p.relative_to(CARD_DIR)
        fname = safe_name(first) + ".html"
        n = 2
        while fname in seen_c:
            fname = safe_name(first, 55) + f" {n}.html"
            n += 1
        seen_c.add(fname)
        write_doc(PREVIEW_DIR / "c" / fname, first, md_to_html(text))
        card_items.append({
            "group": rel.parent.name, "title": first,
            "file": "c/" + fname,
            "count": 0, "size": p.stat().st_size, "src": str(p),
        })

    total = sum(i["size"] for i in vol_items + card_items)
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
    卷 {len(vol_items)} 个 · 图文卡片 {len(card_items)} 张 ·
    合计 {total/1048576:.1f} MB · 生成于 {now} ·
    <b style="color:var(--warn)">未投递 ima</b>
  </div>
</header>
<main>
  <aside>
    <h2>正文卷（{len(vol_items)}）</h2>
    {group_html(vol_items, "v")}
    <h2>图文卡片（{len(card_items)}）</h2>
    {group_html(card_items, "c")}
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

    size = (PREVIEW_DIR / "index.html").stat().st_size
    print(f"预览页已生成 → {PREVIEW_DIR / 'index.html'}")
    print(f"  卷 {len(vol_items)} 个 · 卡片 {len(card_items)} 张 · "
          f"内容 {total/1048576:.1f} MB · 索引页 {size/1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(build())
