#!/usr/bin/env python
"""R210e:全库排版/内容问题扫描(只读,输出统计与抽样)。

扫描维度:
1. 条目形态分布(media/platform/faith/weak/no_verifiable)
2. 第一屏空白:正文区(AUTO 内)无任何 ## 章节且无内联内容的笔记
3. 相关条目双链悬空:[[no|title]] 的 no 不在 vault 全体编号集
4. 图片 CDN 残留:![](https://...) 未本地化
5. frontmatter 空字段统计(evidence/faith/collected)
6. 超长文字墙:口播/OCR > 5000 字
7. 标题形态:纯标签串 H1、超长标题(>60 字)
8. R214 孤立笔记:零入链+零出链(两遍扫描;单条目的概念/领域孤岛)
"""
from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_obsidian as bo  # noqa: E402

# R305（2026-12-23）：frontmatter 标量现在多为无引号写法（实测 no 无引号 3769 /
# 带引号 27），正则须引号可选，否则 all_nos 漏收 → 孤立/悬空/形态统计全失真。
NO_RE = re.compile(r'^no:\s*"?(\d+-\d+)"?\s*$', re.M)
MEDIA_RE = re.compile(r'^media:\s*"?([^"\n]*)"?\s*$', re.M)
FAITH_RE = re.compile(r'^faith:\s*"?([^"\n]*)"?\s*$', re.M)
STATUS_RE = re.compile(r'^status:\s*"?([^"\n]*)"?\s*$', re.M)
EVIDENCE_RE = re.compile(r'^evidence:\s*"?([^"\n]*)"?\s*$', re.M)
COLLECTED_RE = re.compile(r'^collected:\s*"?([^"\n]*)"?\s*$', re.M)
PLATFORM_RE = re.compile(r'^platform:\s*(\w+)', re.M)
TITLE_RE = re.compile(r'^title:\s*"?(.*?)"?\s*$', re.M)
LINK_RE = re.compile(r'\[\[(\d{2}-\d{4})\|')
CDN_IMG_RE = re.compile(r'!\[[^\]]*\]\(https?://')
H1_RE = re.compile(r'^# (.+)$', re.M)
SECT_RE = re.compile(r'^## ', re.M)

stats: Counter = Counter()
first_screen_empty: list[str] = []
dangling: Counter = Counter()
cdn_images: list[str] = []
empty_fields: Counter = Counter()
wall_notes: list[str] = []
pure_tag_h1: list[str] = []
long_title: list[str] = []
all_nos: set[str] = set()
notes: list[dict] = []

# 【R257 2026-12-18 修】两遍法：第一遍只收集全体编号与笔记内容，
# 双链悬空判定挪到编号收齐之后（与下方 R214 孤立笔记同款）。
# 旧实现边收集边判断：先遍历到的笔记引用后遍历到的笔记时，目标编号还没
# 进 all_nos → 误报。实测旧口径 1733 个悬空 / 4719 处，收齐后真实悬空 0。
notes_for_links: list[tuple[str, str]] = []
for base in (bo.COLLECT, bo.PENDING, bo.ARCHIVE):
    for p in base.rglob("*.md"):
        try:
            t = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if bo.AUTO_BEGIN not in t:
            continue
        m = NO_RE.search(t)
        no = m.group(1) if m else "?"
        all_nos.add(no)
        media = (MEDIA_RE.search(t) or [None, ""])[1] if MEDIA_RE.search(t) else ""
        faith = (FAITH_RE.search(t).group(1) if FAITH_RE.search(t) else "")
        status = (STATUS_RE.search(t).group(1) if STATUS_RE.search(t) else "")
        evid = (EVIDENCE_RE.search(t).group(1) if EVIDENCE_RE.search(t) else "")
        coll = (COLLECTED_RE.search(t).group(1) if COLLECTED_RE.search(t) else "")
        plat = (PLATFORM_RE.search(t).group(1) if PLATFORM_RE.search(t) else "")
        title = (TITLE_RE.search(t).group(1) if TITLE_RE.search(t) else "")
        rel = str(p.relative_to(bo.VAULT))

        stats[f"media={media or '空'}"] += 1
        stats[f"platform={plat or '空'}"] += 1
        stats[f"status={status or '空'}"] += 1
        stats[f"faith={faith or '空'}"] += 1
        if not evid:
            empty_fields["evidence空"] += 1
        if not coll:
            empty_fields["collected空"] += 1

        auto = t.split(bo.AUTO_BEGIN, 1)[1].split(bo.AUTO_END, 1)[0]
        # 双链悬空：只登记待判链接，判定统一放到编号收齐之后（见下方第二遍）
        notes_for_links.append((no, auto))
        # CDN 图片残留(折叠区内也可能)
        if CDN_IMG_RE.search(auto):
            cdn_images.append(rel)
        # 文字墙
        m_quote = re.search(r'> \[!quote\]- 口播原文（(\d+) 字', auto)
        if m_quote and int(m_quote.group(1)) > 5000:
            wall_notes.append(f"{no} 口播 {m_quote.group(1)} 字")
        m_ocr = re.search(r'> \[!note\]- 画面文字（(\d+) 字', auto)
        if m_ocr and int(m_ocr.group(1)) > 5000:
            wall_notes.append(f"{no} 画面 {m_ocr.group(1)} 字")
        # H1 形态
        h1 = H1_RE.search(auto)
        if h1:
            txt = h1.group(1)
            toks = [x for x in txt.split() if x]
            if toks and all(x.startswith("#") for x in toks):
                pure_tag_h1.append(f"{no} {txt[:40]}")
            if len(txt) > 60:
                long_title.append(f"{no} {txt[:50]}...({len(txt)}字)")
        # 第一屏空白:AUTO 区没有展开的内容章节。图文类「## 图片」是图片
        # 本体即内容(R208),不算空白;「## 画面文字」内联(R210d/e)同理
        inline_sections = [s for s in re.findall(r'^## (.+)$', auto, re.M)
                           if s not in ("相关条目",)]
        if "## 画面文字" in auto or "## 图片" in auto:
            pass
        elif not inline_sections:
            first_screen_empty.append(f"{no} [{media or '?'}|{faith or '?'}] {rel}")

# 【R257】第二遍：全体编号已收齐，此时判双链悬空才是真口径。
for no, auto in notes_for_links:
    for lk in LINK_RE.findall(auto):
        if lk != no and lk not in all_nos:
            dangling[lk] += 1

# R214 孤立笔记:第三遍扫描(全部 nos 集齐后才能判定入链)。
# 概念页(04-概念/)指向条目的双链也是入链,一并计入,否则高估孤立数
link_re_any = re.compile(r'\[\[(\d{2}-\d{4})')
inbound: set[str] = set()
outbound: dict[str, set[str]] = {}
_bases = [b for b in (bo.COLLECT, bo.PENDING, bo.ARCHIVE,
                      getattr(bo, "CONCEPTS", None)) if b]
for base in _bases:
    for p in base.rglob("*.md"):
        try:
            t = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if bo.AUTO_BEGIN not in t:
            continue
        m = NO_RE.search(t)
        src = m.group(1) if m else None   # 概念页无 no,只贡献出链
        auto = t.split(bo.AUTO_BEGIN, 1)[1].split(bo.AUTO_END, 1)[0]
        outs = {lk for lk in link_re_any.findall(auto)
                if not src or lk != src}
        if src:
            outbound[src] = outs
        inbound |= outs
isolated = [no for no, outs in outbound.items()
            if no in all_nos and not outs and no not in inbound]

print("== 形态分布 ==")
for k, v in sorted(stats.items()):
    print(f"  {k}: {v}")
print(f"== 空字段 == {dict(empty_fields)}")
print(f"== 第一屏空白(无任何展开章节): {len(first_screen_empty)} 条 ==")
for x in first_screen_empty[:15]:
    print(f"  {x}")
print(f"== 双链悬空 no: {len(dangling)} 个 ==")
for k, v in list(sorted(dangling.items()))[:10]:
    print(f"  {k}: {v} 处")
print(f"== CDN 图片未本地化: {len(cdn_images)} 篇 ==")
for x in cdn_images[:5]:
    print(f"  {x}")
print(f"== 超长文字墙(>5000字): {len(wall_notes)} 篇 ==")
for x in wall_notes[:8]:
    print(f"  {x}")
print(f"== 纯标签 H1: {len(pure_tag_h1)} 篇 ==")
for x in pure_tag_h1[:5]:
    print(f"  {x}")
print(f"== 超长标题(>60字): {len(long_title)} 篇 ==")
for x in long_title[:5]:
    print(f"  {x}")
print(f"== R214 孤立笔记(零入链+零出链): {len(isolated)} 条 ==")
for x in sorted(isolated)[:15]:
    print(f"  {x}")
