#!/usr/bin/env python3
"""把编目库导出为 Obsidian vault（2026-12-08）。

设计要点
--------
1. **口径不重造**：分类/编号/证据判定全部复用 build_kb 的 load_rows /
   load_content / plan，避免「ima 一套、Obsidian 另一套」的静默分叉。
2. **一条一笔记**：2943 条各自成 md，带 frontmatter，可被 Bases 查询、
   可被 [[双链]] 关联；原来的「600 条一卷」只保留为阅读视图。
3. **增量安全**：--incremental 只重写 AUTO 区与 frontmatter，用户在
   「我的笔记」区手写的内容永远保留；内容 hash 相同则整篇跳过。
4. **本地优先**：图片清单写到 99-附件/image-manifest.json，由
   download_obsidian_images.py 下载 CDn 图到本地（CDN 2026-12-17 到期）。

用法
----
    python scripts/build_obsidian.py                 # 全量生成
    python scripts/build_obsidian.py --incremental   # 增量（守护增量后调用）
    python scripts/build_obsidian.py --limit 8       # 小样验证
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import urllib.parse
import re
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_kb as bk  # noqa: E402  复用唯一分类/证据口径

# R203：vault 根目录单一来源 = config.json inputs.vault（默认 F:\Obsidian仓库）。
# 环境变量 OBSIDIAN_VAULT 仅作临时覆盖（测试/老用法）；再退回项目内 obsidian-vault。
# 生成器只写自己的镜像区与首页/Bases，绝不碰用户输入区（00-收件箱）与 .obsidian 用户配置。
def resolve_vault() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env)
    try:
        cfg = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        vault = (cfg.get("inputs") or {}).get("vault")
        if vault:
            return Path(vault)
    except (OSError, ValueError):
        pass
    return ROOT / "obsidian-vault"


VAULT = resolve_vault()
# R200 骨架：00-收件箱（用户写）/ 10-知识库（程序镜像）/ 90-模板 / 99-附件。
# 镜像内容全部落 10-知识库/，与用户输入区物理隔离。
MIRROR = VAULT / "10-知识库"
COLLECT = MIRROR / "01-收藏"
PENDING = MIRROR / "02-待判断"
NAV = MIRROR / "00-导航"
BRIEF = MIRROR / "03-简报"
ARCHIVE = MIRROR / "98-已归档"
GONE_DIR = ARCHIVE / "失效收藏"   # R210：原内容已失效但有正文的收藏
RULES = MIRROR / "99-规则"        # R210：知识库自身说明与维护规则
ATTACH = VAULT / "99-附件"

AUTO_BEGIN = "<!-- AUTO: BEGIN · 由 build_obsidian.py 生成，请勿手改 -->"
AUTO_END = "<!-- AUTO: END -->"
USER_BEGIN = "<!-- USER NOTES: BEGIN · 这里的内容不会被覆盖 -->"
USER_END = "<!-- USER NOTES: END -->"
USER_DEFAULT = "\n\n## 我的笔记\n\n"

# 「待归类/待复核/弃权待判断」是决策状态，不是知识领域。
# 它们与 12 个真实领域平铺会让 Obsidian 文件浏览器里最大的一块变成待处理队列，
# 因此在 vault 里单独放一层；frontmatter 的 domain 与编号都不变，Bases 照常可筛。
STATUS_SLOTS = {21, 29, 30}

# 文件名非法字符（Windows + Obsidian 通用）
# # 和 ^ 在 Obsidian 的 [[链接]] 里分别是标题锚点与块引用分隔符，
# 文件名里留着会让双链断掉；[] 同理。
_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\r\n\t]+')


def safe_name(text: str, limit: int = 44) -> str:
    s = _BAD.sub(" ", text or "").strip()
    s = re.sub(r"\s+", " ", s)
    return (s[:limit] or "无标题").strip()


# R206：标题尾部的话题标签/账号提及（#xxx、@xxx，可紧贴汉字）是人读噪音，
# 从文件名与大标题剥离；仅剥尾部，开头 #（如「#这个杀手不太冷」）是正文保留。
# 两个分支：\s[#@]…（空白分隔）与 [#@]…（紧贴汉字）；纯词（加油～）绝不剥。
# R210d：抖音中文话题标签常见「#表达#」带尾部 # 的形态（R206 正则要求
# 标签以非 # 字符结尾，连续标签串「#A#B#C#」一个都剥不掉——相关条目
# label 实测残留整串标签）。允许可选的尾部 #，while 循环逐个剥。
_TRAILING_TAG_RE = re.compile(r"\s[#@][^\s#@]+#?$|[#@][^\s#@]+#?$")


def clean_title(title: str) -> str:
    """剥离标题尾部的 #话题标签 与 @账号提及，返回干净标题。

    全部被剥光时（如整条标题就是一串标签「#fifa23」）兜底返回原标题。
    """
    s = (title or "").strip()
    while True:
        m = _TRAILING_TAG_RE.search(s)
        if not m:
            break
        s = s[: m.start()].rstrip()
    return s or (title or "").strip() or "无标题"


def display_title(title: str) -> str:
    """R208：H1 显示层净化——clean_title 之后若整条仍是标签串（每个非空白
    token 都以 # 开头，如「#A#B #C」），转成「A · B · C」可读形式。
    文件名不走这里（safe_name(clean_title) 已够读，改动会引发大规模重命名）；
    frontmatter title 也不走这里（保留原始标题，搜索语义不变）。
    """
    s = clean_title(title)
    tokens = [t for t in s.split() if t]
    if tokens and all(t.startswith("#") for t in tokens):
        parts = re.findall(r"#([^\s#]+)", s)
        if parts:
            return " · ".join(parts)
    return s


def unique_filename(fname: str, no: str, used: set[str]) -> str:
    """R206：文件名去序号后，重名标题追加 (编号) 后缀消歧，保持 vault 全局唯一。"""
    if fname not in used:
        used.add(fname)
        return fname
    dedup = safe_name(f"{fname[:-3]} ({no})", limit=60) + ".md"
    used.add(dedup)
    return dedup


def image_ext_of(url: str) -> str:
    """与 download_obsidian_images.py 同源的扩展名推断（用于本地化判断）。"""
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".webp", ".jpg", ".jpeg", ".png", ".gif", ".bmp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".webp"


def local_image_of(url: str) -> Path:
    return ATTACH / "images" / (
        f"img_{hashlib.md5(url.encode()).hexdigest()[:12]}{image_ext_of(url)}")


# 内容指纹要把「同一张图的两种表示」视为同一内容：
# 下载前是 ![图 N](https://cdn...)，下载后是 ![[images/xxx.webp]]。
# 若按原文算 hash，图片本地化一次就会让全库增量都误判为变化。
_IMG_LINK_RE = re.compile(
    r"!\[\[images/[^\]]+\]\]|!\[[^\]]*\]\(https?://[^)]+\)")


def content_fingerprint(auto: str) -> str:
    return hashlib.md5(
        _IMG_LINK_RE.sub("![IMAGE]", auto).encode("utf-8")).hexdigest()[:12]


def tagify(text: str) -> str:
    """领域/标签 → Obsidian 层级标签片段（无空格、无斜杠歧义）。"""
    s = re.sub(r"\s+", "", text or "")
    return _BAD.sub("", s) or "未分类"


def yq(value) -> str:
    """JSON 是 YAML 子集：用 json.dumps 保证 frontmatter 转义安全。"""
    return json.dumps(value, ensure_ascii=False)


def md_quote(text: str, prefix: str = "> ") -> str:
    lines = (text or "").splitlines() or [""]
    return "\n".join(prefix + ln if ln else prefix.rstrip() for ln in lines)


def _title_bigrams(title: str) -> set[str]:
    """标题 → 2-gram 集合（CJK/字母数字连续对）。纯函数，pytest 覆盖。"""
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", title or "").lower()
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else set()


def isolated_fallback_links(
        planned: list[tuple], max_links: int = 2) -> dict[str, list[dict]]:
    """R215：plan 未算出 related 的条目 → 标题重叠（同卷）+ 同卷相邻兜底。

    返回 {no: [{"no": 目标编号, "title": 目标标题}]}，只给本来就要写
    「相关条目」区渲染的形态（no/title 字段与 bk.plan 的 related 同构）。
    规则：
      1. 候选 = extra["related"] 为空的条目；
      2. 强信号：同卷标题 bigram 重叠 ≥2 → 取重叠最大的前 max_links 条；
      3. 弱兜底：强信号为空时，取同卷编号相邻（seq±1，采集流上下文）1 条；
      4. 都没有 → 保持孤立（诚实残余，不硬凑噪声链接）。
    纯函数（只读 planned，不改 extra），pytest 覆盖。
    """
    metas = []
    for folder, row, extra, no in planned:
        metas.append({
            "no": no, "folder": folder, "seq": int(row["seq"]),
            "title": row.get("title") or "",
            "grams": _title_bigrams(row.get("title") or ""),
            "has_related": bool(extra.get("related")),
        })
    by_folder: dict[object, list[dict]] = {}
    for m in metas:
        by_folder.setdefault(m["folder"], []).append(m)

    out: dict[str, list[dict]] = {}
    for m in metas:
        if m["has_related"]:
            continue
        # 强信号：同卷 bigram 重叠 ≥2
        scored: list[tuple[int, str, str]] = []
        for o in by_folder[m["folder"]]:
            if o["no"] == m["no"]:
                continue
            overlap = m["grams"] & o["grams"]
            if len(overlap) >= 2:
                scored.append((len(overlap), o["no"], o["title"]))
        scored.sort(key=lambda x: -x[0])
        picked = [{"no": n, "title": t} for _, n, t in scored[:max_links]]
        # 弱兜底：同卷相邻编号（前一条优先，缺失再后一条）
        if not picked:
            sibs = sorted(by_folder[m["folder"]], key=lambda x: x["seq"])
            idx = next(i for i, x in enumerate(sibs) if x["no"] == m["no"])
            for j in (idx - 1, idx + 1):
                if 0 <= j < len(sibs) and sibs[j]["no"] != m["no"]:
                    picked = [{"no": sibs[j]["no"], "title": sibs[j]["title"]}]
                    break
        if picked:
            out[m["no"]] = picked
    return out


def build_note(row: dict, extra: dict, no: str, domain: str,
               link_index: dict[str, str], faith: str) -> tuple[str, str, list[str]]:
    """返回 (文件名, 完整正文, 图片 URL 列表)。"""
    title = (row.get("title") or "").strip() or "无标题"
    clean = clean_title(title)
    show_derived = not extra.get("no_verifiable_body")
    media = row.get("media_kind") or ""
    # R210：失效收藏（原视频/图文已被平台删除，正文为本地抢救留存）
    gone_at = (extra.get("gone_at") or "").strip()
    status = ("已失效" if gone_at else
              "待复核" if no.startswith("29-") else
              "弃权待判断" if no.startswith("30-") else "已入库")

    raw_tags = list(row.get("tags") or [])
    # 2026-12-13 B站 / R203 微信收藏接入：load_rows 不带 platform 字段，
    # 按 uid 前缀判平台（采集侧固定：douyin: / bilibili: / wechatfav:）。
    # R203 前微信 315 条会被默认分支误标成「收藏/抖音」，平台视图全错。
    _uid = str(row.get("uid") or "")
    platform_tag = ("收藏/B站" if _uid.startswith("bilibili:") else
                    "收藏/微信" if _uid.startswith("wechatfav:") else
                    "收藏/抖音")
    # R210：platform 字段化（Bases 按字段过滤/排序；tag 保留兼容旧视图）
    platform_val = ("bilibili" if _uid.startswith("bilibili:") else
                    "wechatfav" if _uid.startswith("wechatfav:") else
                    "douyin")
    tags = [platform_tag, f"领域/{tagify(domain)}", f"状态/{tagify(status)}"]
    for t in raw_tags[:12]:
        cleaned = tagify(t)
        if cleaned and len(cleaned) <= 24 and cleaned not in tags:
            tags.append(f"主题/{cleaned}")

    fm = [
        "---",
        f"title: {yq(title)}",
        f"aliases: {json.dumps([no], ensure_ascii=False)}",
        "tags:",
    ] + [f"  - {yq(t)}" for t in tags] + [
        f"author: {yq(row.get('author') or '')}",
        f"source: {yq(row.get('source_url') or '')}",
        f"domain: {yq(domain)}",
        f"no: {yq(no)}",
        f"seq: {row.get('seq') or 0}",
        f"media: {yq(media)}",
        f"platform: {platform_val}",
        f"layer: {yq((row.get('decision_layer') or '') + '/' + (row.get('decision_status') or ''))}",
        f"faith: {yq(faith or '')}",
        f"status: {yq(status)}",
    ] + ([f"失效日期: {yq(gone_at[:10])}"] if gone_at else []) + [
        f"collected: {yq(row.get('collected') or row.get('first_seen') or '')}",
        f"evidence: {yq(extra.get('evidence') or '')}",
        "type: 收藏",
        "content_hash: PLACEHOLDER",
        "---",
        "",
    ]

    body: list[str] = [f"# {display_title(title)}", ""]
    lead = (extra.get("summary") or "").strip()
    # R210（2026-12-15）：删掉「> [!abstract] 一句话」——用户指出后抽查 300
    # 条，297 条与「## 讲了什么」逐字相同（同用 lead 变量），纯重复零增益。
    # R210c（2026-12-15）：参照开源 vault 惯例（kepano vault / Quartz 数字
    # 花园 / Obsidian 官方 callout 指南）整体重排——
    #   a) 删「> [!info] 速览」：元数据唯一出处是 frontmatter 属性面板
    #      （author/media/no 字段都在），字数并入折叠标题「口播原文（N 字）」；
    #   b) 「> [!note] 模型归纳」改斜体一行：免责说明不是视觉强调；
    #   c) 删尾部标签行：tags 已在 frontmatter，属性面板/标签面板双可见；
    #   d) 结论先行：讲了什么 → 要点 → 可能问到 → 适合谁。
    # callout 收敛 4 种、各有唯一职责：warning=风险提示（仅命中时），
    # quote-=口播原文折叠，note-=画面文字折叠，example-=视频原图折叠。

    # 折叠标题里的字数统计（原速览块遗留的唯一依赖）
    chars = extra.get("chars") or 0
    ocr = (extra.get("ocr") or "").strip()
    # R210e：微信采集占位句防御剥离——「> 未取得文章正文，已保留原链接…」
    # 混进口播原文尾部，读起来像内容实际是采集失败说明（DB 74 条已清，
    # 此处防新采集回写 vault）。剥离后空壳不渲染 quote。
    text = re.sub(r"\n*>{0,2}\s*未取得文章正文[^\n]*$",
                  "", (extra.get("text") or "")).strip()
    # 无有效口播（无原文/纯占位壳/无有效口播标记）：画面文字是正文主体。
    # 图文类（media=image）除外——R208 定版图片本体已内联在第一屏，OCR
    # 维持折叠，内联反而把文字墙提到图片前面。
    no_speech = bool((extra.get("weak_speech")
                      or extra.get("no_verifiable_body") or not text)
                     and row.get("media_kind") != "image")

    # 第一屏风险提示（失效/核对）紧贴标题，读者第一时间看到
    hints = []
    if extra.get("no_verifiable_body"):
        hints.append("本条无可核验正文（无有效口播，画面文字也不足以还原内容），仅保留标题与画面文字，不宜当事实引用")
    elif extra.get("weak_speech"):
        hints.append("本条无有效口播，内容以画面文字为准，摘要仅供参考")
    if show_derived and extra.get("summary_warn"):
        hints.append(extra["summary_warn"])
    if extra.get("number_warn"):
        hints.append(extra["number_warn"])
    if gone_at:
        body += ["> [!warning] 原内容已失效",
                 f"> 原视频/图文已被平台删除或作者撤下（消失于 {gone_at[:10]}），"
                 "原文链接大概率无法打开；本篇正文与摘要是失效前本地抢救留存的内容。",
                 ""]
    if hints:
        body += ["> [!warning] 核对提示", *md_quote("；".join(hints)).splitlines(), ""]

    if show_derived:
        if lead:
            body += ["## 讲了什么", "", lead, ""]
        # R210d/e：无有效口播的条目，画面文字就是正文主体——内联展开不折叠
        # （此前折叠在文末，打开笔记第一屏只有一条核对提示，正文藏起来看不见，
        # 用户验收指出）。有口播的正常条目维持文末折叠不变。
        if ocr and no_speech:
            body += ["## 画面文字", "", ocr, ""]
        # 与 build_kb.render_entry 同源：points 用 "|" 分隔（不是 "·"）
        pts = [re.sub(r"^[-·]\s*", "", p.strip())
               for p in (extra.get("points") or "").split("|") if p.strip()]
        if pts:
            body += ["## 要点", ""] + [f"- {p}" for p in pts] + [""]
        qs = [q for q in (extra.get("questions") or [])
              if q.strip()]
        if qs:
            body += ["## 可能问到", ""] + [f"- {q.strip()}" for q in qs] + [""]
        value = (extra.get("value") or "").strip()
        if value:
            body += ["## 适合谁", "", value, "", "*以上为模型归纳，原文未必直说*", ""]
        concepts = extra.get("concepts") or []
        concept_lines = [
            f"- {c.get('term')}：{c.get('def')}"
            for c in concepts
            if isinstance(c, dict) and c.get("term") and c.get("def")
        ]
        if concept_lines:
            body += ["## 概念", ""] + concept_lines + [""]
        tools = extra.get("tools") or []
        if tools:
            body += ["## 提到的工具", "", "| 工具 | 在这条里用它做什么 |", "|---|---|"]
            for t in tools:
                if isinstance(t, dict):
                    name = t.get("name") or t.get("tool") or ""
                    use = t.get("use") or t.get("desc") or ""
                else:
                    name, use = str(t), ""
                body.append(f"| {name} | {use} |")
            body.append("")

    # load_content 的 images 只放 image_urls；封面在 cover_url。ima 卷里
    # 两者都会出现，vault 也要一起带上，否则弃权图文条目只剩一堆 OCR 文字。
    images = list(extra.get("images") or [])
    cover = (extra.get("cover_url") or "").strip()
    if cover and cover not in images:
        images.insert(0, cover)

    def image_block(uncollapsed: bool) -> list[str]:
        # 本地化前先保留原 URL；download_obsidian_images.py 会替换为 ![[...]]
        lines = ["## 图片", ""] if uncollapsed else \
            [f"> [!example]- 原图（{len(images)} 张，点击展开）"]
        for i, url in enumerate(images, 1):
            local = local_image_of(url)
            # 已本地化就写 Obsidian 原生链接；否则保留 CDN URL，等下载脚本替换。
            # 这样增量重跑不会把本地链接改回过期 CDN。
            lines.append(f"![[images/{local.name}]]" if local.exists()
                         else f"![图 {i}]({url})")
        lines.append("")
        return lines

    # R208：图文类（media_kind=image）的图片本体就是内容，内联不折叠、
    # 放在 OCR 文字墙之前；视频/文章维持折叠原图在文末，不占版面。
    is_gallery = row.get("media_kind") == "image"
    if is_gallery and images:
        body += image_block(True)

    # no_verifiable_body 条目 show_derived=False（互斥：hints 分支 elif），
    # 画面文字是唯一内容，在外层补内联渲染
    if ocr and no_speech and not show_derived:
        body += ["## 画面文字", "", ocr, ""]

    # 口播原文：折叠 callout，默认不占版面，需要时点开；R210e 剥离后
    # 空壳（纯占位句）不渲染
    if text:
        body += [f"> [!quote]- 口播原文（{chars or len(text)} 字，点击展开）",
                 *md_quote(text).splitlines(), ""]
    if ocr and not no_speech:
        body += [f"> [!note]- 画面文字（{len(ocr)} 字，点击展开）",
                 *md_quote(ocr).splitlines(), ""]

    if not is_gallery and images:
        body += image_block(False)

    # bk.plan() 已把相关条目按稳定编号注入 extra["related"]（每项带 no/title）
    related = extra.get("related") or []
    if related:
        links = []
        for rel in related[:6]:
            ref = str(rel.get("no") or "")
            target = link_index.get(ref)
            if not target:
                continue
            # R210d：label 走 display_title——剥尾部话题标签、纯标签串转
            # 「A · B · C」；再清一次链接保留字，防止 [[ ]] 破坏双链语法
            label = re.sub(r"[\[\]|]", " ",
                           display_title(str(rel.get("title") or ref))).strip()
            links.append(f"- [[{target}|{label}]]")
        if links:
            body += ["## 相关条目", ""] + links + [""]

    # R210c：删尾部标签行——tags 已在 frontmatter，属性面板/标签面板双可见，
    # 正文重复一遍只在 Obsidian 正文里多一串噪声标签。

    auto = "\n".join(body).strip() + "\n"
    digest = content_fingerprint(auto)
    head = "\n".join(fm).replace("content_hash: PLACEHOLDER",
                                 f"content_hash: {digest}")
    # R206：文件名不带序号——编号锚点放 frontmatter aliases 与 no/seq 属性，
    # 双链 [[编号|标题]] 靠 alias 解析，标题重名由 unique_filename 消歧。
    filename = safe_name(clean) + ".md"
    full = f"{head}\n{AUTO_BEGIN}\n{auto}\n{AUTO_END}\n{USER_BEGIN}{USER_DEFAULT}{USER_END}\n"
    return filename, full, images


def write_user_preserved(path: Path, full: str) -> bool:
    """保留用户手写区；返回 True=写入，False=内容未变跳过。"""
    auto_new = full.split(AUTO_BEGIN, 1)[1].split(AUTO_END, 1)[0].strip()
    hash_new = re.search(r"^content_hash:\s*(\S+)", full, re.M).group(1)
    if path.exists():
        old = path.read_text(encoding="utf-8", errors="ignore")
        m_hash = re.search(r"^content_hash:\s*(\S+)", old, re.M)
        if m_hash and m_hash.group(1) == hash_new and AUTO_BEGIN in old:
            return False
        m_user = re.search(
            re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END), old, re.S)
        if m_user:
            user = m_user.group(1)
            if user.strip() and user != USER_DEFAULT:
                full = full.replace(USER_DEFAULT, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(full, encoding="utf-8")
    return True


def load_gone_keep(conn: sqlite3.Connection) -> list[dict]:
    """R210：失效但值得留存的条目。

    口径（设计稿 §五）：gone_at 非空（原内容已消失）+ core/keep 判定 +
    有可用正文（transcripts ok 且 chars>0）。正文与摘要来自 bk.load_content()
    ——它按 native_id 关联 transcripts/summaries，且这两张表不滤 gone，
    所以失效条目的正文/摘要本来就装得出来，只是 load_rows 把条目挡了。
    """
    conn.row_factory = sqlite3.Row
    items = conn.execute(
        "select uid, native_id, title, author, bucket, source_url, seq,"
        " media_kind, decision_layer, decision_status, gone_at, first_seen,"
        " note_path"
        " from items"
        " where gone_at is not null and gone_at != ''"
        " and decision_layer='core' and decision_status='keep'"
        " and exists (select 1 from transcripts t where t.uid=items.uid"
        "             and t.status='ok' and coalesce(t.chars,0) > 0)"
        " order by seq"
    ).fetchall()
    rows: list[dict] = []
    for it in items:
        # 与 load_rows 同口径：从旧笔记读 desc 提升分类质量
        # （失效条目 note_path 仍指向旧目录，旧文件还在，读得到正文）
        note_path = Path(it["note_path"]) if it["note_path"] else None
        title = (it["title"] or "").strip()
        desc = bk._read_desc(note_path) if note_path else ""
        rows.append({
            "uid": it["uid"], "seq": it["seq"],
            "native_id": str(it["native_id"]),
            "title": title,
            "author": it["author"] or "",
            "desc": desc or title,
            "tags": bk._extract_tags(title, desc or title),
            "bucket": it["bucket"] or "",
            "source_url": it["source_url"] or "",
            "media_kind": it["media_kind"] or "",
            "decision_layer": it["decision_layer"] or "",
            "decision_status": it["decision_status"] or "",
            "collected": (it["first_seen"] or "")[:7],
            "gone_at": it["gone_at"] or "",
        })
    return rows


RULE_FILES: dict[str, str] = {
    "收录标准.md": """\
# 收录标准

> 本页由 build_obsidian.py 生成维护，内容以 `output/项目问题汇总与路线图.md` 为准。

- **01-收藏/**：`core/keep` 判定条目——内容有实效、判定为值得长期保留的收藏。
- **02-待判断/待复核/**：`review/hold` 判定——证据不足或存疑，由你人工过目。
- **02-待判断/待归类/**：内容有价值但领域判不出，暂存待补领域词重判。
- **02-待判断/弃权待判断/**：明确排除（`excluded/drop`），进 ima 供你自行复核。
- **98-已归档/失效收藏/**：原内容已被平台删除，但正文与摘要已本地抢救，保留价值仍在。
- **99-附件/**：本地化图片与清单，笔记一律用 `![[images/…]]` 引用。
""",
    "领域定义.md": """\
# 领域定义（12 领域速查）

| 编号 | 领域 | 边界 | 典型主题词 |
|---|---|---|---|
| 11 | AI与效率 | AI 工具、提示词、工作流、大模型动态 | ai、提示词、deepseek、comfyui |
| 12 | 音乐与乐器 | 器乐教学、混音制作、声乐、乐理 | 吉他、混音、编曲、solo |
| 13 | 数码与工具 | 硬件、软件、装机、系统技巧 | 电脑、手机、显示器、软件 |
| 14 | 设计与影像 | UI/平面设计、摄影、视频制作技法 | ui设计、摄影、剪辑、aigc |
| 15 | 生活与形象 | 穿搭、文玩、日常好物、个人形象 | 穿搭、文玩、好物 |
| 16 | 设计与影像（素材）| —— 见 14 | —— |
| 17 | 购物与种草 | 开箱、选购指南、比价、家居改造 | 开箱、推荐、装修 |
| 18 | 影视与读书 | 影视解说、书摘、观影指南 | 电影、读书、剧 |
| 19 | 体育与竞技 | 运动教学、赛事、健身 | 健身、球类、跑步 |
| 22 | 健康与育儿 | 健康、养生、育儿、科普 | 健康、睡眠、育儿 |
| 23 | 家居维修 | 维修、DIY、家电保养 | 维修、diy、安装 |
| 24 | 商业与职场 | 商业思维、职场技能、营销 | 职场、营销、生意 |

> 分类由模型按标题/标签/领域词判（`core/model_classify.py`），判不出的进 02-待判断/待归类。
""",
    "命名与编号.md": """\
# 命名与编号

- **编号** = `领域号-seq`（如 `11-1895`）：领域号来自卷组槽位，seq 是稳定序号（只增不改）。
- **文件名**：不含序号（R206 定版），尾部话题标签会被剥离，纯词保留；重名自动加 ` (编号)` 消歧。
- **编号锚点**存于 frontmatter `aliases`，双链写 `[[编号|标题]]` 即可解析。
- **失效收藏**沿用原编号原领域，仅位置移到 `98-已归档/失效收藏/<领域>/`，`status: 已失效`。
""",
    "排版规范.md": """\
# 排版规范

R210c（2026-12-15）定版，参照开源 vault 惯例（kepano vault / Quartz 数字花园 /
Obsidian 官方 callout 指南）。每篇笔记自上而下：

1. **frontmatter**：元数据唯一出处——title/aliases/tags/author/source/domain/
   no/seq/media/platform/layer/faith/status/collected/evidence/type/content_hash
   （失效条目另加 失效日期）。作者/平台/编号/字数等元信息只看属性面板，正文不再重复。
2. `> [!warning]` 核对提示 / 失效提示（仅命中时出现，紧贴标题第一屏）
3. `## 讲了什么`（一句话概括，结论先行）
4. `## 要点` / `## 可能问到` / `## 适合谁`（其后一行斜体 *模型归纳，原文未必直说*）
5. `## 提到的工具`（表格）/ `## 概念`
6. `## 图片`（图文类内联不折叠；视频类折叠在文末）
7. `> [!quote]-` 口播原文（折叠，标题含字数）
8. `> [!note]-` 画面文字 OCR（折叠）
9. `> [!example]-` 原图（视频类折叠；图文类见第 6 条）
10. `## 相关条目`（双链最多 6 条）
11. 「我的笔记」手写区（生成器永不覆盖）

**callout 收敛 4 种、各有唯一职责**（正文流不出现装饰性 callout）：

| callout | 职责 | 出现时机 |
|---|---|---|
| `[!warning]` | 风险提示 | 仅失效/无可核验正文/摘要存疑时 |
| `[!quote]-` | 口播原文折叠 | 有口播正文时 |
| `[!note]-` | 画面文字折叠 | 有 OCR 时 |
| `[!example]-` | 视频原图折叠 | 有图的视频条目 |

已移除：`[!abstract]` 一句话（R210，与「讲了什么」重复）、`[!info]` 速览（R210c，
元数据归属性面板）、`[!note]` 模型归纳（R210c，改斜体一行）、尾部标签行（R210c，
tags 在 frontmatter）。

**概念层（R211）**：条目层之外，`04-概念/` 存放概念页（type: concept），
`00-导航/概念索引.md` 是目录先行入口。问答先查索引 → 概念页 → 来源笔记。
**共现门槛**：≥2 条笔记共同出现才立页，单次概念留在条目内「## 概念」区。
""",
    "AI协作入口.md": """\
# AI 协作入口

> 给 AI 助手（WorkBuddy / Claude 等）看的工作规则。人不用读。

- 本 vault 的 `10-知识库/` 是**程序镜像区**：由 `scripts/build_obsidian.py` 从生产库
  （`config/state/catalog.sqlite3`）生成，`<!-- AUTO -->` 区与 frontmatter 请勿手改。
- 手写内容写在每篇末尾「我的笔记」区或 `00-收件箱/`，生成器增量重跑时原样保留。
- 查数据口径先读 `99-规则/` 五份文件；改结构先改生成器，不要手改镜像文件。
- 唯一台账在项目仓库 `output/项目问题汇总与路线图.md`；本 vault 内的文档只是引用。
- Bases 视图过滤依赖 frontmatter 字段（platform/status/domain），新增字段需同步
  `build_obsidian.py` 与 `scripts/selfcheck.py` 守卫。
""",
}


def write_rules() -> None:
    """R210：生成 99-规则区五份文件；已存在不覆盖（用户可自行完善）。"""
    RULES.mkdir(parents=True, exist_ok=True)
    for name, body in RULE_FILES.items():
        p = RULES / name
        if not p.exists():
            p.write_text(body, encoding="utf-8")


def write_bases(folder_stats: Counter) -> None:
    NAV.mkdir(parents=True, exist_ok=True)
    # 2026-12-13：「全部收藏」原过滤只认抖音，B站 接入后名不副实。
    # 2026-12-15 R210：平台视图迁移到 platform 字段口径（tag 兜底并存，
    # 旧笔记 frontmatter 尚无 platform 字段时仍能被 tag 命中——迁移期不空窗）。
    filters = ('filters:\n  or:\n'
               '    - \'platform == "douyin"\'\n'
               '    - \'platform == "bilibili"\'\n'
               '    - \'platform == "wechatfav"\'\n'
               '    - \'file.hasTag("收藏/抖音")\'\n'
               '    - \'file.hasTag("收藏/B站")\'\n'
               '    - \'file.hasTag("收藏/微信")\'\n')
    douyin_filter = ('filters:\n  or:\n'
                     '    - \'platform == "douyin"\'\n'
                     '    - \'file.hasTag("收藏/抖音")\'\n')
    bili_filter = ('filters:\n  or:\n'
                   '    - \'platform == "bilibili"\'\n'
                   '    - \'file.hasTag("收藏/B站")\'\n')
    wx_filter = ('filters:\n  or:\n'
                 '    - \'platform == "wechatfav"\'\n'
                 '    - \'file.hasTag("收藏/微信")\'\n')
    gone_filter = 'filters:\n  and:\n    - \'status == "已失效"\'\n'
    common = (
        "properties:\n"
        "  domain:\n    displayName: 领域\n"
        "  author:\n    displayName: 作者\n"
        "  status:\n    displayName: 状态\n"
        "  platform:\n    displayName: 平台\n"
        "  失效日期:\n    displayName: 失效于\n"
        "  faith:\n    displayName: 忠实度\n"
        "  collected:\n    displayName: 收藏于\n"
        "  no:\n    displayName: 编号\n"
        "  seq:\n    displayName: 序号\n"
    )
    (NAV / "全部收藏.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 全部收藏\n"
        "    order: [seq, domain, author, status, faith, collected, no]\n"
        "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "待复核.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 待复核\n"
        "    filters:\n      and:\n        - 'status == \"待复核\"'\n"
        "    order: [seq, domain, author, faith, no]\n",
        encoding="utf-8")
    (NAV / "弃权待判断.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 弃权待判断\n"
        "    filters:\n      and:\n        - 'status == \"弃权待判断\"'\n"
        "    order: [seq, domain, author, faith, no]\n",
        encoding="utf-8")
    (NAV / "抖音收藏.base").write_text(
        douyin_filter + common + "views:\n"
        "  - type: table\n    name: 抖音收藏\n"
        "    order: [seq, domain, author, status, faith, collected, no]\n"
        "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "B站收藏.base").write_text(
        bili_filter + common + "views:\n"
        "  - type: table\n    name: B站收藏\n"
        "    order: [seq, domain, author, status, faith, collected, no]\n"
        "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "微信收藏.base").write_text(
        wx_filter + common + "views:\n"
        "  - type: table\n    name: 微信收藏\n"
        "    order: [seq, domain, author, status, faith, collected, no]\n"
        "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    # R210：失效收藏全局视图（跨领域一屏列全，防"进了存档区就被遗忘"）
    (NAV / "失效收藏.base").write_text(
        gone_filter + common + "views:\n"
        "  - type: table\n    name: 失效收藏\n"
        "    order: [失效日期, seq, domain, author, no]\n"
        "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")

    domains = "\n".join(
        f"- {d}（{n} 条）" for d, n in sorted(folder_stats.items()))
    (NAV / "首页.md").write_text(
        "# 收藏知识库\n\n> [!tip] 从哪开始\n"
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}　共 {sum(folder_stats.values())} 条\n\n"
        "- [[全部收藏.base|全部收藏]] · [[待复核.base|待复核]] · "
        "[[弃权待判断.base|弃权待判断]] · [[失效收藏.base|失效收藏]]\n"
        "- 按平台：[[抖音收藏.base|抖音]] · [[B站收藏.base|B站]] · [[微信收藏.base|微信]]\n"
        "- 概念层：[[概念索引]]（04-概念/，≥2 条笔记共现才立页）\n"
        "- 规则与口径速查：[[收录标准]] · [[领域定义]] · [[命名与编号]] · [[排版规范]]（99-规则/）\n"
        "- 每条笔记顶部的「我的笔记」区不会被程序覆盖，放心手写。\n\n"
        "## 领域\n" + (domains or "- （暂无）") + "\n\n"
        "## 使用约定\n"
        "- 文件夹只做粗分类（领域）；主题靠标签，关联靠 [[双链]]。\n"
        "- 摘要由模型生成，有出入以「口播原文」为准。\n"
        "- 图片会下载到 `99-附件`，避免 CDN 到期后集体失效。\n",
        encoding="utf-8")


def write_obsidian_config() -> None:
    """只在用户 vault 缺少配置时补一份默认，绝不覆盖已存在的主题/布局设置。

    R203 前这里无条件写三个 json，会把用户选的 Blue Topaz 主题、workspace、
    core-plugins 全冲掉——vault 是用户的个人空间，程序只能新增不能改。
    """
    cfg = VAULT / ".obsidian"
    cfg.mkdir(parents=True, exist_ok=True)
    defaults = {
        "app.json": {
            "attachmentFolderPath": "99-附件",
            "newLinkFormat": "relative",
            "useMarkdownLinks": False,
            "alwaysUpdateLinks": True,
            "showUnsupportedFiles": False,
        },
        "core-plugins.json": {
            "file-explorer": True, "global-search": True, "switcher": True,
            "graph": True, "backlink": True, "outgoing-link": True,
            "tag-pane": True, "properties": True, "page-preview": True,
            "note-composer": True, "command-palette": True, "editor-status": True,
            "bases": True, "bookmarks": True, "outline": True, "word-count": True,
        },
        "appearance.json": {
            "accentColor": "", "theme": "obsidian", "showInlineTitle": False,
            "readableLineLength": True,
        },
    }
    for name, payload in defaults.items():
        path = cfg / name
        if path.exists():
            continue  # 用户已有配置（主题/工作区/插件开关）——原样保留
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def copy_briefings() -> None:
    BRIEF.mkdir(parents=True, exist_ok=True)
    for name in ["01-每日简报.md", "02-每周简报.md",
                 "03-知识库画像.md", "08-工具清单.md"]:
        src = ROOT / "ima-export" / name
        if src.exists():
            shutil.copy2(src, BRIEF / name)


def sweep_orphans(valid_nos: set[str], gone_nos: set[str] = frozenset(),
                  ) -> tuple[int, list[str]]:
    """R210c：清理分类迁移留下的孤儿笔记。

    生成器只写不删——R210b 修正层把条目重判到新领域卷后（如 PPT 工具
    ai→design），新文件写进新卷，旧卷文件残留成孤儿（实测 92 组同 seq
    双文件，且旧文件永远停在旧排版）。判定口径：
    - no 不在 planned 全集（主卷+待判断+失效）→ 孤儿；
    - no 属于失效条目（编号沿用原槽位）：旧主卷文件（COLLECT/PENDING 下）
      也是孤儿——条目已失效，只应存在于 98-已归档/失效收藏。
    「我的笔记」区有手写内容的孤儿不删，报告里列出交人工处置。
    返回 (删除数, 保留的手写孤儿列表)。
    """
    deleted = kept = 0
    kept_manual: list[str] = []
    for base in (COLLECT, PENDING, ARCHIVE):
        for p in base.rglob("*.md"):
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if AUTO_BEGIN not in text:
                continue            # 规则区/简报/手写笔记不归生成器管
            m = re.search(r'^no:\s*"(\d+-\d+)"', text, re.M)
            if not m:
                continue
            no = m.group(1)
            if no in valid_nos:
                continue
            if no in gone_nos and base == ARCHIVE:
                continue            # 失效区里 no 匹配是正主
            m_user = re.search(
                re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
                text, re.S)
            if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
                kept += 1
                kept_manual.append(str(p))
                continue
            p.unlink()
            deleted += 1
    return deleted, kept_manual


# ---- R211：wiki 概念层（目录先行，12-15 拍板） ----
# 借鉴 Karpathy LLM Wiki 与 FrankyPaipai「会思考的收藏夹」#3 问答 V3：
# 问答走「目录 → 概念 → 条目」链路，不逐条翻原文（V3 实测首轮 token
# 31.5万→21万、引用 11→17 篇）。全库 summaries.concepts 去重 1038 词，
# 953 个只出现 1 次——单次词是条目内词汇（条目页「## 概念」已展示），
# 只有 ≥2 条笔记共现的概念才立页（借同系列 #2 坑二「新词先由人打勾」
# 的门：词频不达标不进概念层，等后续批任务/人工补充）。
CONCEPTS = MIRROR / "04-概念"
CONCEPT_MIN = 2          # 共现条目数门槛：低于此不立页
CONCEPT_LIST_MAX = 30    # 「出现在」最多列出的条目数
# 同义归并 V1：观测到的重复对。新增对时补一行（raw 词 → 规范词）。
CONCEPT_ALIASES = {
    "智能体": "Agent", "AI 智能体": "Agent", "AI Agent": "Agent",
    "EQ 均衡器": "EQ", "Decay Time": "Decay", "衰减时间": "Decay",
}


def concept_key(term: str) -> str:
    """聚合键：纯 ASCII 词大小写不敏感（Agent/agent 同键），其余原样。"""
    t = (term or "").strip()
    return t.lower() if t.isascii() else t


def aggregate_concepts(hits: list[dict]) -> dict[str, dict]:
    """把概念命中聚合成 {key: {display, defs, entries, neighbors}}。

    hits: [{term, def, uid, no, domain, title}]，纯函数（pytest 覆盖）。
    同义别名先经 CONCEPT_ALIASES 归并再计数。
    """
    agg: dict[str, dict] = {}
    display_by_key: dict[str, str] = {}
    for r in hits:
        raw = (r.get("term") or "").strip()
        if not raw:
            continue
        disp = CONCEPT_ALIASES.get(raw, raw)
        key = concept_key(disp)
        display_by_key.setdefault(key, disp)
        a = agg.setdefault(key, {
            "term": disp, "defs": [], "seen_defs": set(),
            "entries": [], "seen_uids": set(), "neighbors": Counter(),
        })
        d = (r.get("def") or "").strip()
        if d and d not in a["seen_defs"]:
            a["seen_defs"].add(d)
            a["defs"].append(d)
        uid = r.get("uid") or ""
        if uid and uid not in a["seen_uids"]:
            a["seen_uids"].add(uid)
            a["entries"].append({
                "uid": uid, "no": r.get("no") or "",
                "domain": r.get("domain") or "",
                "title": r.get("title") or "",
            })
    # 相邻概念 = 同一条目里共现的其他概念
    by_uid: dict[str, list[str]] = {}
    for key, a in agg.items():
        for e in a["entries"]:
            by_uid.setdefault(e["uid"], []).append(key)
    for keys in by_uid.values():
        for k1 in keys:
            for k2 in keys:
                if k1 != k2:
                    agg[k1]["neighbors"][k2] += 1
    for key, a in agg.items():
        a["display"] = display_by_key.get(key, a["term"])
    return agg


def render_concept_page(display: str, agg: dict,
                        linked: set[str]) -> tuple[str, str]:
    """概念页渲染。返回 (文件名, 完整正文)；linked=有概念页的词集
    （相邻概念只双链有页的，防悬空诱导 Obsidian 建 0 字节文件）。"""
    safe = safe_name(display)
    if not safe:
        return "", ""
    dom_cnt = Counter(e["domain"] for e in agg["entries"])
    domains = [d for d, _ in dom_cnt.most_common()]
    fm = [
        "---",
        f"title: {yq(display)}",
        "aliases: []",
        "tags:",
        "  - 概念",
        f"entries: {len(agg['entries'])}",
        f"domains: {json.dumps(domains, ensure_ascii=False)}",
        "type: concept",
        "content_hash: PLACEHOLDER",
        "---",
        "",
    ]
    body = [
        f"# {display}", "",
        f"概念页：由 {len(agg['entries'])} 条笔记共同出现的概念聚合而成"
        "（目录先行层，R211）。定义摘自来源笔记的模型摘要，有出入以"
        "「口播原文」为准。", "",
    ]
    if agg["defs"]:
        body += ["## 定义", ""]
        for d in agg["defs"][:6]:
            body.append(f"- {d}")
        if len(agg["defs"]) > 6:
            body.append(f"- …另有 {len(agg['defs']) - 6} 条表述，见下方来源笔记")
        body += [""]
    body += ["## 出现在", ""]
    for e in agg["entries"][:CONCEPT_LIST_MAX]:
        label = display_title(e["title"])
        if len(label) > 40:
            label = label[:40] + "…"   # 源标题常是「标题+正文开头」长串
        body.append(
            f"- [[{e['no']}|{label}]]（{e['domain']}）")
    if len(agg["entries"]) > CONCEPT_LIST_MAX:
        body.append(
            f"- …另有 {len(agg['entries']) - CONCEPT_LIST_MAX} 条，用全局搜索找")
    body += [""]
    near = [(nk, n) for nk, n in agg["neighbors"].most_common(8)
            if nk in linked]
    if near:
        body += ["## 相邻概念", "",
                 " · ".join(f"[[{nk}]] ×{n}" for nk, n in near), ""]
    auto = "\n".join(body).strip() + "\n"
    digest = content_fingerprint(auto)
    head = "\n".join(fm).replace(
        "content_hash: PLACEHOLDER", f"content_hash: {digest}")
    full = (f"{head}\n{AUTO_BEGIN}\n{auto}\n{AUTO_END}\n"
            f"{USER_BEGIN}{USER_DEFAULT}{USER_END}\n")
    return f"{safe}.md", full


def build_concept_layer(entry_index: dict[str, dict]) -> dict:
    """R211 主流程：读 DB 概念 → 聚合 → 写概念页 + 概念索引。

    entry_index: uid -> {no, domain, title}（main 从 planned+gone_planned
    构建——概念页的条目双链只指向本轮实际生成的笔记，小样模式不进本层）。
    返回统计 {pages, stale, total_terms, singletons}。
    """
    CONCEPTS.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro",
        uri=True)
    conn.row_factory = sqlite3.Row
    hits: list[dict] = []
    total_terms = 0
    for r in conn.execute(
            "select uid, concepts from summaries"
            " where concepts is not null and concepts != ''"
            " and needs_rewrite = 0"):
        uid = r["uid"]
        meta = entry_index.get(uid)
        if not meta:
            continue        # 不在本轮 planned 全集（弃权/收件箱等）
        try:
            cs = json.loads(r["concepts"])
        except (ValueError, TypeError):
            continue
        if not isinstance(cs, list):
            continue
        for c in cs:
            if not (isinstance(c, dict) and c.get("term")):
                continue
            total_terms += 1
            hits.append({"term": c["term"], "def": c.get("def") or "",
                         "uid": uid, **meta})
    conn.close()

    agg = aggregate_concepts(hits)
    pages = {k: a for k, a in agg.items() if len(a["entries"]) >= CONCEPT_MIN}
    singletons = len(agg) - len(pages)
    linked = {a["display"] for a in pages.values()}

    written = skipped = 0
    for key, a in sorted(pages.items()):
        fname, full = render_concept_page(a["display"], a, linked)
        if not fname:
            continue
        path = CONCEPTS / fname
        if not write_user_preserved(path, full):
            skipped += 1
        else:
            written += 1

    # 过期概念页清理：词掉到门槛下/被别名归并后，旧页成孤儿
    stale = 0
    valid_names = {safe_name(a["display"]) + ".md"
                   for a in pages.values()}
    for p in CONCEPTS.glob("*.md"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        if AUTO_BEGIN not in text:
            continue            # 手写概念页不动
        m_user = re.search(
            re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
            text, re.S)
        if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
            continue            # 有手写内容的过期页保留，交人工
        if p.name not in valid_names:
            p.unlink()
            stale += 1

    write_concept_index(pages, total_terms, singletons)
    return {"pages": len(pages), "written": written, "skipped": skipped,
            "stale": stale, "total_terms": total_terms,
            "singletons": singletons}


def write_concept_index(pages: dict, total_terms: int,
                        singletons: int) -> None:
    """00-导航/概念索引.md：按主领域分组的目录先行入口（每次全量重写）。"""
    by_domain: dict[str, list[tuple[str, int]]] = {}
    for a in pages.values():
        dom_cnt = Counter(e["domain"] for e in a["entries"])
        dom = dom_cnt.most_common(1)[0][0] if dom_cnt else "其他"
        by_domain.setdefault(dom, []).append((a["display"],
                                              len(a["entries"])))
    lines = [
        "# 概念索引", "",
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}　"
        f"概念页 {len(pages)} 个（≥{CONCEPT_MIN} 条笔记共现）；"
        f"另有 {singletons} 个单次概念留在各自笔记的「## 概念」区，"
        f"词频达标后再立页。", "",
        "问答先查这里，再进概念页，最后进来源笔记（目录先行，不逐条翻原文）。", "",
    ]
    for dom in sorted(by_domain, key=lambda d: -len(by_domain[d])):
        items = sorted(by_domain[dom], key=lambda x: (-x[1], x[0]))
        lines.append(f"## {dom}（{len(items)} 个）")
        lines.append("")
        lines.append(" · ".join(f"[[{t}]] ×{n}" for t, n in items))
        lines.append("")
    (NAV / "概念索引.md").write_text(
        "\n".join(lines).strip() + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 Obsidian vault")
    ap.add_argument("--incremental", action="store_true", help="只写变化条目")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（验证用）")
    ap.add_argument("--gone-limit", type=int, default=0,
                    help="失效收藏只处理前 N 条（小样验证用；0=全部）")
    args = ap.parse_args()

    write_obsidian_config()
    VAULT.mkdir(parents=True, exist_ok=True)
    COLLECT.mkdir(parents=True, exist_ok=True)
    PENDING.mkdir(parents=True, exist_ok=True)
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    ATTACH.mkdir(parents=True, exist_ok=True)
    write_rules()
    copy_briefings()

    rows = bk.load_rows()
    content = bk.load_content()

    # 与 build_kb.main 同口径的分类准备。注意：这里刻意不调
    # _write_intent_source —— Obsidian 导出是只读动作，不写编目库。
    if len({r["collected"] for r in rows}) <= 1:
        for row in rows:
            row["collected"] = ""
    for row in rows:
        bk.clean_row(row)
        extra_tags = bk.model_tags(
            (content.get(row.get("native_id") or "") or {}).get("tags") or "",
            row.get("media_kind") or "",
        )
        row["_cls"] = bk.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra_tags, media_kind=row.get("media_kind") or "",
            uid=row.get("uid") or "",
        )
    folders, _inbox, _junk = bk.plan(rows, content)

    conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro",
        uri=True)
    faith_map = {uid: (fs or "") for uid, fs in conn.execute(
        "select uid, coalesce(faith_status,'') from summaries")}
    conn.close()

    # R206：先确定本轮实际会写入的条目（--limit 生效），双链只指向这些，
    # 小样模式不再产生指向未生成笔记的悬空链接（此前会诱使 Obsidian 在
    # vault 根目录创建 0 字节空文件）。
    planned: list[tuple] = []
    for folder in folders:
        for row, extra in folder.entries:
            if args.limit and len(planned) >= args.limit:
                break
            no = f"{folder.slot:02d}-{row['seq']:04d}"
            planned.append((folder, row, extra, no))

    # R206：双链目标 = 编号（frontmatter aliases 解析），不再拼「编号 标题」文件名。
    link_index: dict[str, str] = {}
    for _folder, _row, _extra, no in planned:
        link_index[no] = no

    # R215（12-15 用户拍板「加双链」）：孤立笔记兜底互链。bk.plan 的
    # related_map 只认夹内特异性标签重叠，实测 474 条零双链全是「无共同
    # 标签」的漏网——用标题 bigram 重叠（同卷，≥2 个）+ 同卷相邻编号
    # （采集流上下文）二级兜底，注入既有「相关条目」区，零改动渲染层。
    fb_links = isolated_fallback_links(planned)
    n_fb = 0
    for folder, row, extra, no in planned:
        extra_links = fb_links.get(no)
        if extra_links and not extra.get("related"):
            extra["related"] = extra_links
            n_fb += 1
    if n_fb:
        print(f"R215 孤立兜底：{n_fb} 条补相关条目双链")

    stats: Counter = Counter()
    used: set[str] = set()
    manifest: list[dict] = []
    created = updated = skipped = 0
    for folder, row, extra, no in planned:
        domain = folder.title
        base = PENDING if folder.slot in STATUS_SLOTS else COLLECT
        dest_dir = base / tagify(domain)
        fname, full, images = build_note(
            row, extra, no, domain, link_index, faith_map.get(row["uid"], ""))
        fname = unique_filename(fname, no, used)
        path = dest_dir / fname
        if args.incremental and path.exists():
            old = path.read_text(encoding="utf-8", errors="ignore")
            h = re.search(r"^content_hash:\s*(\S+)", old, re.M)
            new_h = re.search(r"^content_hash:\s*(\S+)", full, re.M)
            if h and new_h and h.group(1) == new_h.group(1):
                skipped += 1
                stats[domain] += 1
                continue
        was = path.exists()
        changed = write_user_preserved(path, full)
        if not changed:
            skipped += 1
        elif was:
            updated += 1
        else:
            created += 1
        stats[domain] += 1
        if images:
            manifest.append({
                "note": str(path.relative_to(VAULT)).replace("\\", "/"),
                "no": no,
                "urls": images,
            })

    # ---- R210：失效收藏（原内容已消失、正文已本地抢救）----
    # 口径：gone_at 非空 + core/keep + 有正文。分类/编号复用 bk.plan 同一
    # 口径（编号沿用原领域槽位），仅落点改为 98-已归档/失效收藏/<领域>/。
    gone_conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro", uri=True)
    gone_rows = load_gone_keep(gone_conn)
    gone_conn.close()
    # 与主流程同口径的分类准备（clean_row → 模型标签 → 分类回退）
    for row in gone_rows:
        bk.clean_row(row)
        extra_tags = bk.model_tags(
            (content.get(row.get("native_id") or "") or {}).get("tags") or "",
            row.get("media_kind") or "",
        )
        row["_cls"] = bk.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra_tags, media_kind=row.get("media_kind") or "",
            uid=row.get("uid") or "",
        )

    # R210 修正：不走 bk.plan()——plan 的「小组并进 20」门槛按传入子集计数，
    # 失效子集里小领域（如 AI 失效约 20 条 < 25）会被误降级进「其他」。
    # 直接按分类结果映射领域卷，编号沿用原领域槽位，与主卷编号体系一致。
    def _gone_target(row: dict) -> tuple[str, str]:
        cls = row.get("_cls") or {}
        domains = cls.get("domains") or []
        group = bk.DOMAIN_GROUP.get(domains[0], "其他") if domains else "其他"
        slot = bk.GROUP_SLOT.get(group)
        title = bk.GROUP_TITLE.get(group, group) if slot else "其他"
        return title, f"{(slot or 20):02d}-{row['seq']:04d}"

    gone_entries: list[tuple] = []   # (领域标题, 编号, row)
    for row in gone_rows:
        if bk.junk_reason(row):
            continue
        title, no = _gone_target(row)
        gone_entries.append((title, no, row))

    # 小样取样：--gone-limit 时跨领域轮选（round-robin），保证样张覆盖多领域
    gone_planned: list[tuple] = []
    if args.gone_limit:
        by_title: dict[str, list] = {}
        for title, no, row in gone_entries:
            by_title.setdefault(title, []).append((title, no, row))
        queues = list(by_title.values())
        picked = 0
        while picked < args.gone_limit and any(queues):
            for q in queues:
                if q and picked < args.gone_limit:
                    gone_planned.append(q.pop(0))
                    picked += 1
    else:
        gone_planned = gone_entries

    gone_link_index = dict(link_index)
    gone_link_index.update({no: no for _t, no, _r in gone_planned})
    gone_stats: Counter = Counter()
    gone_inbox_n = sum(1 for r in gone_rows if bk.junk_reason(r))
    for title, no, row in gone_planned:
        extra = dict(content.get(row.get("native_id") or "")
                     or {"source_url": "", "text": "", "chars": 0})
        extra["gone_at"] = row.get("gone_at") or ""
        domain = title
        dest_dir = GONE_DIR / tagify(domain)
        fname, full, images = build_note(
            row, extra, no, domain, gone_link_index,
            faith_map.get(row["uid"], ""))
        fname = unique_filename(fname, no, used)
        path = dest_dir / fname
        write_user_preserved(path, full)
        gone_stats[domain] += 1
        if images:
            manifest.append({
                "note": str(path.relative_to(VAULT)).replace("\\", "/"),
                "no": no,
                "urls": images,
            })

    # R210c：分类迁移会留孤儿（只写不删），清理 no 不在本轮全集的 AUTO 笔记
    valid_nos = {no for _f, _r, _e, no in planned}
    gone_nos = {no for _t, no, _r in gone_planned}
    n_orphans, orphans_manual = sweep_orphans(valid_nos, gone_nos)

    # R211：wiki 概念层。只在全量模式跑——小样（--limit/--gone-limit）
    # 只生成部分笔记，概念页的条目双链会大量悬空。entry_index 覆盖
    # planned + gone_planned 两个全集。
    concept_stats: dict = {}
    if not args.limit and not args.gone_limit:
        entry_index: dict[str, dict] = {}
        for _folder, row, _extra, no in planned:
            entry_index[row["uid"]] = {
                "no": no, "domain": _folder.title,
                "title": row.get("title") or ""}
        for title, no, row in gone_planned:
            entry_index.setdefault(row["uid"], {
                "no": no, "domain": title, "title": row.get("title") or ""})
        concept_stats = build_concept_layer(entry_index)

    # manifest 必须以「vault 实际引用的图」为准。扫 ima-export 会漏掉
    # 被 MAX_EMBED 截掉的图、也会带进不在 vault 里的图；扫刚生成的笔记最准。
    # 以进卷条目的 image_urls + cover_url 为准。图片本地化后 vault 里不再有
    # CDN URL，扫笔记会把清单清空；扫库才是稳定的图片全集来源。
    all_urls: set[str] = set()
    img_db = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro", uri=True)
    INV_SQL = ("(decision_layer='core' and decision_status='keep') "
               "or (decision_layer='review' and decision_status='hold')")
    for (image_urls, cover_url) in img_db.execute(
            f"select coalesce(image_urls,''), coalesce(cover_url,'') "
            f"from items where {INV_SQL}"):
        all_urls.update(bk.parse_images(image_urls))
        if cover_url.strip():
            all_urls.add(cover_url.strip())
    img_db.close()
    (ATTACH / "image-manifest.json").write_text(
        json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"),
                    "notes": manifest,
                    "all_urls": sorted(all_urls)}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    write_bases(stats)

    print(f"vault={VAULT}")
    print(f"条目 {sum(stats.values())}｜新建 {created}｜更新 {updated}｜未变 {skipped}")
    if n_orphans:
        print(f"孤儿清理 {n_orphans} 条（分类迁移残留的旧位置 AUTO 笔记）")
        for p in orphans_manual:
            print(f"  [孤儿含手写，保留待人工] {p}")
    if gone_stats:
        print(f"失效收藏 {sum(gone_stats.values())} 条"
              f"（未分类入库 {gone_inbox_n}）")
        for d, n in sorted(gone_stats.items()):
            print(f"  [失效] {d}: {n}")
    if concept_stats:
        print(f"概念层 {concept_stats['pages']} 页"
              f"（新建 {concept_stats['written']}｜未变 "
              f"{concept_stats['skipped']}｜过期清理 {concept_stats['stale']}）"
              f"｜全库概念词 {concept_stats['total_terms']} 词次，"
              f"{concept_stats['singletons']} 个单次词不立页")
    print(f"待本地化图片 {sum(len(m['urls']) for m in manifest)} 张，见 99-附件/image-manifest.json")
    for d, n in sorted(stats.items()):
        print(f"  {d}: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
