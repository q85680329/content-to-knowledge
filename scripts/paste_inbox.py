#!/usr/bin/env python
"""粘贴盒：把手机复制来的正文，按分隔线拆条 → 写收件箱 → 走既有入库链。

【为什么需要这个】
用户从手机补正文的真实痛点不是「发过来」，而是**发过来的那一步太麻烦**：
  · 每条都要新建一个文件、起名、存盘（seed 按相对路径，同名只入库第一条）
  · 微信 PC 版的「文件传输助手」只能手动复制粘贴
  → 于是「从手机补正文」在实践中几乎没被真正执行过（清单挂了 5 天）。

粘贴盒把这件事压成**一个固定文件**：
    F:\\Obsidian仓库\\00-收件箱\\_粘贴盒.txt
用户每次**覆盖粘贴**即可；本脚本按内容哈希判断是否已处理，
按分隔线拆成多条，写成 `wx-<hash8>.md`（带 frontmatter 的 id/title/source），
再调用既有入库链（ingest_sources.py）落库。

【为什么这样是安全的】
  · **不新建机制**：落库仍走 ingest_sources.py 这一条既有入口（R193 收件箱通道）；
  · **幂等**：文件名 = 正文内容的 sha256 前 8 位 → 同一份正文重复粘贴只会入库一次；
  · **可回滚**：入库前的库备份由 ingest_sources 自身负责；本脚本另存每条的原文；
  · **默认 dry-run**：不加 --apply 只打印将要做什么，不写文件、不写库；
  · **不动生产逻辑**：不碰四态 / 摘要 / ima / 主题，只新增条目。

【分隔线格式】
用一行 `---` 分隔多条（也接受 `===` 与空行连续分隔）。
最省事的用法：**一条正文粘一次**（不分隔也行，单条时按整份处理）。

【用法】
    python scripts/paste_inbox.py                 # dry-run：看会入库什么
    python scripts/paste_inbox.py --apply         # 真写：拆条 + 入库
    python scripts/paste_inbox.py --file <路径>   # 换一个粘贴文件
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_PASTE = Path(r"F:\Obsidian仓库\00-收件箱\_粘贴盒.txt")
INBOX_DIR = Path(r"F:\Obsidian仓库\00-收件箱")
PY = sys.executable

# 分隔线：独占一行的 --- / === / ***（Markdown 里 --- 是分隔线，
# 但收件箱笔记的正文里少见独行 ---，且用户粘贴的是纯正文，取它当分隔最自然）
SEP_RE = re.compile(r"^\s*(?:-{3,}|={3,}|\*{3,})\s*$", re.M)


def split_blocks(text: str) -> list[str]:
    """按分隔线拆条；没有分隔线时整份当一条。"""
    parts = [p.strip("\n\r \t") for p in SEP_RE.split(text)]
    return [p for p in parts if p.strip()]


def title_of(body: str, fallback: str) -> str:
    """取正文第一行当标题（去掉 markdown 标题符号与常见前缀）。"""
    for line in body.splitlines():
        s = line.strip().lstrip("#").strip()
        if not s:
            continue
        s = re.sub(r"^\s*[【\[][^】\]]{0,30}[】\]]\s*", "", s)   # 去掉【】前缀
        s = re.sub(r"^\s*https?://\S+\s*", "", s).strip()        # 去掉开头的链接
        if len(s) >= 2:
            return s[:70]
        break
    return fallback


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=str(DEFAULT_PASTE), help="粘贴盒文件路径")
    ap.add_argument("--apply", action="store_true", help="真写（拆条 + 入库）；默认只预览")
    ap.add_argument("--title", default="", help="单条粘贴时用这个标题")
    args = ap.parse_args()

    src = Path(args.file)
    if not src.is_file():
        print(f"[提示] 粘贴盒还不存在：{src}")
        print("       在电脑上新建这个文件，把手机复制来的正文粘进去保存即可。")
        return 0
    raw = src.read_text(encoding="utf-8", errors="replace")
    blocks = split_blocks(raw)
    if not blocks:
        print("[提示] 粘贴盒是空的（还没有正文）")
        return 0

    print(f"粘贴盒：{src}")
    print(f"读到 {len(blocks)} 条\n")
    entries = []
    for i, body in enumerate(blocks, 1):
        h = hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]
        fname = f"wx-{h}.md"
        title = title_of(body, args.title or f"手机补正文 {i}")
        print(f"  {i}. [{h}] {title}  （{len(body)} 字）")
        entries.append({"hash": h, "file": fname, "title": title,
                        "chars": len(body), "body": body})

    if not args.apply:
        print("\n(dry-run) 加 --apply 会写入收件箱并入库")
        return 0

    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    manifest = []
    for e in entries:
        dst = INBOX_DIR / e["file"]
        if dst.exists():
            print(f"  跳过（已入库过）: {e['file']}")
            continue
        # frontmatter：id 用内容哈希 → 同一份正文重复粘贴不会产生第二条
        fm = (f"---\nid: wx-{e['hash']}\ntitle: {e['title']}\n"
              f"tags: 微信收藏补正文\n---\n\n{e['body']}\n")
        dst.write_text(fm, encoding="utf-8")
        print(f"  已写: {dst}")
        manifest.append({"kind": "obsidian", "target": str(dst)})

    if not manifest:
        print("\n没有新内容需要入库")
        return 0

    mf = ROOT / "config" / "state" / "paste-inbox-manifest.json"
    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                  encoding="utf-8")
    print(f"\n清单已写: {mf}")
    print("--- 调用 ingest_sources 入库 ---")
    cmd = [PY, str(ROOT / "scripts" / "ingest_sources.py"), str(mf),
           "--db", str(ROOT / "config" / "state" / "catalog.sqlite3"),
           "--note-dir", str(ROOT / "generic-kb"),
           # 刚抓的正文已是完整正文，禁用自动补抓（避免再被微信验证页拦一次）
           "--no-enrich"]
    r = subprocess.run(cmd, cwd=str(ROOT))
    print(f"ingest_sources 退出码: {r.returncode}")
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())
