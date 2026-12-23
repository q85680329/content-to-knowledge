#!/usr/bin/env python
"""M5：vault 定时体检报告（只读，不改生产库与笔记）。

五项口径（R305 四项 + R306 表格结构）：
  1. 孤立页：复用 scripts/scan_vault_issues.py 的 R214 口径（零入链+零出链）
  2. 重复概念：04-概念/ 中 title/aliases 归一后同名
  3. 定义缺失：概念页无「## 定义」或定义段为空
  4. 来源问题：条目笔记 source 空 / source_url 空 / CDN 图片未本地化 / 双链悬空
  5. 表格结构：复用 scripts/check_vault_tables.py（列数一致/分隔行/表内空行/HTML 闭合）

输出：
  - F:/Obsidian仓库/99-规则/体检报告/最新体检报告.md（固定入口）
  - F:/Obsidian仓库/99-规则/体检报告/YYYY-MM-DD.md（按日快照，同日覆盖）
  - output/vault-health-latest.json（机读摘要，供守卫/控制台）
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import build_obsidian as bo  # noqa: E402
import check_vault_tables as cvt  # noqa: E402  R306 表格结构单一口径

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
OUT = bo.RULES / "体检报告"
LATEST = OUT / "最新体检报告.md"
JSON_OUT = ROOT / "output" / "vault-health-latest.json"
SCAN = ROOT / "scripts" / "scan_vault_issues.py"

TITLE_RE = re.compile(r'^title:\s*(.+)$', re.M)
ALIASES_RE = re.compile(r'^aliases:\s*\[([^\]]*)\]', re.M)
DEF_RE = re.compile(r'^## 定义\s*\n(.*?)(?=^## |\Z)', re.M | re.S)
SOURCE_RE = re.compile(r'^source:\s*(.+)$', re.M)
URL_RE = re.compile(r'^https?://', re.I)
CDN_IMG_RE = re.compile(r'!\[[^\]]*\]\(https?://')
BULLET_RE = re.compile(r'^\s*-\s+\S', re.M)


def norm_key(s: str) -> str:
    return re.sub(r"[\s_\-·・（）()]+", "", s.strip().lower())


def run_scan() -> dict:
    """调用既有只读扫描脚本，复用其 R214 / 悬空 / CDN 口径。"""
    proc = subprocess.run([PY, str(SCAN)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    text = proc.stdout or ""
    def count(label: str) -> int:
        m = re.search(rf"== {re.escape(label)}: (\d+)", text)
        return int(m.group(1)) if m else 0
    return {
        "rc": proc.returncode,
        "isolated": count("R214 孤立笔记(零入链+零出链)"),
        "dangling": count("双链悬空 no"),
        "cdn_images": count("CDN 图片未本地化"),
        "first_screen_empty": count("第一屏空白(无任何展开章节)"),
        "raw": text,
    }


def check_concepts() -> dict:
    names: dict[str, list[str]] = defaultdict(list)
    missing_def: list[str] = []
    total = 0
    for p in sorted(bo.CONCEPTS.glob("*.md")):
        total += 1
        t = p.read_text(encoding="utf-8", errors="replace")
        rel = str(p.relative_to(bo.VAULT))
        m = TITLE_RE.search(t)
        key = norm_key(m.group(1).strip('"\' ') if m else p.stem)
        names[key].append(rel)
        am = ALIASES_RE.search(t)
        if am:
            for a in am.group(1).split(","):
                a = a.strip().strip('"\' ')
                if a:
                    names[norm_key(a)].append(rel)
        dm = DEF_RE.search(t)
        body = (dm.group(1) if dm else "").strip()
        if not body or not BULLET_RE.search(body):
            missing_def.append(rel)
    dup = {k: v for k, v in names.items() if len(set(v)) > 1}
    return {"total": total, "dup_count": len(dup), "dup": dup,
            "missing_def_count": len(missing_def), "missing_def": missing_def}


def check_sources() -> dict:
    """条目笔记的 source 字段即来源链接（无 source_url 字段，R305 口径）。"""
    bad_source: list[str] = []
    total = 0
    for base in (bo.COLLECT, bo.PENDING, bo.ARCHIVE):
        for p in base.rglob("*.md"):
            t = p.read_text(encoding="utf-8", errors="replace")
            if bo.AUTO_BEGIN not in t:
                continue
            total += 1
            rel = str(p.relative_to(bo.VAULT))
            sm = SOURCE_RE.search(t)
            val = sm.group(1).strip().strip('"\'') if sm else ""
            if not val or not URL_RE.match(val):
                bad_source.append(rel)
    return {"total": total, "bad_source": bad_source}


def render(now: str, scan: dict, concepts: dict, sources: dict,
           tables: dict | None = None) -> str:
    tables = tables or {"files": 0, "tables": 0, "issues": []}
    lines = [
        "# Obsidian 知识库体检报告",
        "",
        f"- 生成时间：{now}（只读体检，不改任何笔记或生产库）",
        f"- 条目笔记 / 概念页：{sources['total']} / {concepts['total']}",
        "",
        "## 五项核心指标",
        "",
        "| 维度 | 数量 | 口径 |",
        "|---|---:|---|",
        f"| 孤立页 | {scan['isolated']} | 零入链+零出链（R214，含概念页入链） |",
        f"| 重复概念 | {concepts['dup_count']} | 04-概念/ 的 title / aliases 归一后同名 |",
        f"| 定义缺失 | {concepts['missing_def_count']} | 概念页无「## 定义」或定义段无条目 |",
        f"| 来源问题 | {len(sources['bad_source']) + scan['cdn_images'] + scan['dangling']} | source 缺失或非链接 / CDN 图未本地化 / 双链悬空 |",
        f"| 表格结构 | {len(tables['issues'])} | 全库 {tables['tables']} 张表格：列数一致/分隔行/表内空行/HTML 闭合（R306） |",
        "",
        "## 明细（抽样）",
        "",
    ]
    if concepts["dup"]:
        lines.append("### 重复概念")
        for k, v in list(concepts["dup"].items())[:15]:
            lines.append(f"- `{k}`：{' / '.join(sorted(set(v)))}")
        lines.append("")
    if concepts["missing_def"]:
        lines.append("### 定义缺失")
        lines.extend(f"- `{x}`" for x in concepts["missing_def"][:15])
        lines.append("")
    lines.append("### 来源问题")
    lines.append(f"- source 缺失或非链接：{len(sources['bad_source'])} 条")
    lines.append(f"- CDN 图片未本地化：{scan['cdn_images']} 篇；双链悬空 no：{scan['dangling']} 个")
    lines.append("")
    lines.append("### 孤立页")
    m = re.search(r"== R214 孤立笔记\(零入链\+零出链\): \d+ 条 ==\n((?:  .*\n)*)", scan["raw"])
    if m and m.group(1).strip():
        lines.extend("- " + s.strip() for s in m.group(1).strip().splitlines()[:15])
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("### 表格结构（R306）")
    if tables["issues"]:
        lines.extend(f"- `{x['file']}:{x['line']}` [{x['kind']}] {x['detail']}"
                     for x in tables["issues"][:15])
    else:
        lines.append(f"- 无（{tables['files']} 篇 md / {tables['tables']} 张表格结构合法）")
    lines.append("")
    lines.append("> 维护口径见 [[索引与日志协议]] · [[排版规范]]；本报告由 `scripts/vault_health_report.py` 生成，可每日定时刷新。")
    return "\n".join(lines) + "\n"


def main() -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    scan = run_scan()
    concepts = check_concepts()
    sources = check_sources()
    tables = cvt.scan_vault()
    md = render(now, scan, concepts, sources, tables)
    OUT.mkdir(parents=True, exist_ok=True)
    LATEST.write_text(md, encoding="utf-8")
    (OUT / f"{now[:10]}.md").write_text(md, encoding="utf-8")
    summary = {
        "generated_at": now,
        "isolated": scan["isolated"],
        "dangling": scan["dangling"],
        "cdn_images": scan["cdn_images"],
        "dup_concepts": concepts["dup_count"],
        "missing_definitions": concepts["missing_def_count"],
        "bad_source": len(sources["bad_source"]),
        "tables": tables["tables"],
        "table_issues": len(tables["issues"]),
        "notes": sources["total"],
        "concepts": concepts["total"],
    }
    JSON_OUT.parent.mkdir(parents=True, exist_ok=True)
    JSON_OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"体检完成：孤立 {summary['isolated']}｜重复概念 {summary['dup_concepts']}｜"
          f"定义缺失 {summary['missing_definitions']}｜来源问题 "
          f"{summary['bad_source'] + summary['cdn_images'] + summary['dangling']}｜"
          f"表格结构 {summary['table_issues']}/{summary['tables']}")
    print(f"报告：{LATEST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
