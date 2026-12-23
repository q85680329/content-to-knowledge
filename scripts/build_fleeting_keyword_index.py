#!/usr/bin/env python3
"""随笔关键词关联索引（R309，方案 A）：只读建议，不改随笔原文与生产库。

借鉴 Obsidian 原生双链/Bases 与社区 Auto Linker 的词典驱动思路，
与本项目 core.vault_links.protect_technical_spans 输出层保护同口径：

- 词典：config/state/fleeting_keywords.json（人工维护，精确词 + 白名单别名，禁自动分词）
- 输入：01-随笔/*.md（手写区，不进生产库、不 OCR、不投 ima）
- 输出：10-知识库/00-导航/随笔关键词索引.md（只生成「建议关联」，不回写随笔）
- 关联目标：04-概念/ 概念页、01-收藏/<领域>/ 收藏笔记（按 seq DESC）、工作资料原件

用法：python scripts/build_fleeting_keyword_index.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.vault_links import protect_technical_spans  # noqa: E402

VAULT = Path(json.loads((ROOT / "config" / "config.json").read_text(
    encoding="utf-8"))["inputs"]["vault"])
LEXICON = ROOT / "config" / "state" / "fleeting_keywords.json"
OUT = VAULT / "10-知识库" / "00-导航" / "随笔关键词索引.md"
COLLECT = VAULT / "10-知识库" / "01-收藏"
CONCEPTS = VAULT / "10-知识库" / "04-概念"
SEQ_RE = re.compile(r"^seq:\s*\"?(\d+)\"?\s*$", re.M)


def body_of(md: str) -> str:
    """去 frontmatter，并保护代码/URL/数学片段避免误命中。"""
    text = md.split("---", 2)[-1] if md.startswith("---") else md
    masked, _ = protect_technical_spans(text)
    return masked


def hit_keywords(body: str, lexicon: dict) -> list[str]:
    """精确词 + 白名单别名命中；按词长降序，避免短别名抢占。"""
    terms: list[tuple[str, str]] = []
    for kw, cfg in lexicon.items():
        if kw.startswith("_") or not isinstance(cfg, dict):
            continue
        terms.append((kw, kw))
        for alias in cfg.get("aliases") or []:
            terms.append((alias, kw))
    hits: list[str] = []
    for term, kw in sorted(terms, key=lambda x: -len(x[0])):
        if re.search(re.escape(term), body) and kw not in hits:
            hits.append(kw)
    return hits


def note_seq(path: Path) -> int:
    m = SEQ_RE.search(path.read_text(encoding="utf-8", errors="ignore")[:1200])
    return int(m.group(1)) if m else 0


def related_notes(keyword: str, cfg: dict, limit: int = 8) -> list[Path]:
    """在对应领域目录中按标题关键词找收藏笔记，按 seq DESC 取前 N 篇。"""
    domain = cfg.get("domain") or ""
    base = COLLECT / domain
    if not base.is_dir():
        return []
    terms = cfg.get("title_terms") or [keyword]
    found = [p for p in base.glob("*.md")
             if any(t in p.stem for t in terms)]
    return sorted(found, key=lambda p: (-note_seq(p), p.name))[:limit]


def related_concepts(hits: list[str]) -> list[Path]:
    """概念页文件名与命中词完全一致时关联。"""
    if not CONCEPTS.is_dir():
        return []
    names = {p.stem for p in CONCEPTS.glob("*.md")}
    return [CONCEPTS / h for h in hits if h in names]


def _link(path: Path, label: str | None = None) -> str:
    rel = path.relative_to(VAULT).as_posix()
    stem = rel[:-3] if rel.endswith(".md") else rel
    return f"[[{stem}|{label or path.stem}]]"


def build(lexicon: dict) -> str:
    journals = sorted((VAULT / "01-随笔").glob("*.md"))
    lines = [
        "<!-- AUTO: BEGIN · 由 scripts/build_fleeting_keyword_index.py 生成，请勿手改 -->",
        "# 随笔关键词索引",
        "",
        "> 只读建议：按 `config/state/fleeting_keywords.json` 精确词 + 白名单别名匹配，",
        "> 不自动改写随笔、不进生产库、不投 ima。新增词条请编辑词典后重跑生成脚本。",
        "",
    ]
    if not journals:
        lines.append("（暂无随笔）")
    summary: dict[str, int] = {}
    blocks: list[str] = []
    for j in journals:
        hits = hit_keywords(body_of(j.read_text(encoding="utf-8", errors="ignore")), lexicon)
        for h in hits:
            summary[h] = summary.get(h, 0) + 1
        concepts = related_concepts(hits)
        blocks.append(f"## {j.stem}\n")
        blocks.append("- 命中关键词：" + ("、".join(hits) if hits else "（无）"))
        blocks.append("- 关联概念：" + ("、".join(_link(p) for p in concepts) if concepts else "（无）"))
        blocks.append(f"- 原文：{_link(j)}\n")
        for h in hits:
            cfg = lexicon.get(h, {})
            notes = related_notes(h, cfg, limit=5)
            docs = [VAULT / rel for rel in (cfg.get("workdocs") or []) if (VAULT / rel).is_file()]
            blocks.append(f"### {h}\n")
            blocks.append("- 关联收藏：" + ("、".join(_link(p) for p in notes) if notes else "（无）"))
            if docs:
                blocks.append("- 关联工作资料：" + "、".join(_link(p) for p in docs))
            blocks.append("")
    lines.append("## 关键词总览\n")
    lines.append("| 关键词 | 命中随笔数 | 词典领域 |")
    lines.append("|---|---:|---|")
    for kw, cfg in lexicon.items():
        if kw.startswith("_") or not isinstance(cfg, dict):
            continue
        lines.append(f"| {kw} | {summary.get(kw, 0)} | {cfg.get('domain', '')} |")
    lines.append("")
    lines.extend(blocks)
    lines.append("<!-- AUTO: END -->")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="生成随笔关键词关联索引（只读建议）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    lexicon = json.loads(LEXICON.read_text(encoding="utf-8"))
    text = build(lexicon)
    if args.dry_run:
        print(f"（dry-run：将写 {OUT.relative_to(VAULT)}，{len(text)} 字符）")
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"已生成 {OUT.relative_to(VAULT)}：{len(text)} 字符")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
