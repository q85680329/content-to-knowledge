#!/usr/bin/env python
"""收藏笔记 Markdown 规范化器（幂等）。

规范见 docs/note-typography.md。这里只做**排版**，不碰内容：
标题、正文、标签一个字都不改，只调整换行、空白、空行、小节名、键序。

为什么必须用脚本而不是手工改 3000 个文件
----------------------------------------
1. 幂等可验证：连跑两次，第二次必须 0 改动。手工改没法证明这一点。
2. 只动可判定的东西：行尾空白、CRLF、空行数、`## Source` 这些有唯一
   正确答案；标题里该不该保留 `#标签` 没有唯一答案，所以只报告不修改。
3. 下次采集还能用：生成器在 Windows 上按文本模式写盘，CRLF 会再生，
   规范化器是收尾工序，不是一次性补丁。

用法：
  python scripts/normalize_notes.py           # 只报告
  python scripts/normalize_notes.py --fix     # 落盘（先备份）
  python scripts/normalize_notes.py --check   # 有违规即退出码 1
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
KB_DIR = ROOT / "douyin-kb"
OUT_DIR = ROOT / "output"

# front matter 的规范键序。未知键按字母序排在 source 之后，
# 这样新增字段不会因为生成器改动而反复抖动。
KEY_ORDER = [
    "aweme_id", "title", "author", "source_url", "observed_at", "tags", "source",
    "transcript_source", "transcript_status", "transcript_chars",
    "media_kind", "screen_transcript", "image_urls",
]

# 小节名归一：右值统一为中文规范名
SECTION_RENAME = {
    "Source": "来源",
    "Transcription": "原始口播",
    "Transcript": "原始口播",
}

EMPTY_MATERIAL_NOTE = "采集时没有拿到这条的描述与语音转录，只有标题和作者。"

H1_RE = re.compile(r"^#\s+(.*)$")
H2_RE = re.compile(r"^##\s+(.*)$")
H3_RE = re.compile(r"^###\s+(.*)$")


def split_front(text: str) -> tuple[list[str], str]:
    """拆出 front matter 行与正文。没有 front matter 就返回空列表。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return [], text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i], "\n".join(lines[i + 1:])
    return [], text


def norm_front(front: list[str]) -> list[str]:
    """键按规范序重排，值去行尾空白；无法解析的行原样保留在末尾。"""
    pairs: dict[str, str] = {}
    leftovers: list[str] = []
    for raw in front:
        line = raw.rstrip()
        if not line:
            continue
        if ":" not in line:
            leftovers.append(line)
            continue
        key, _, value = line.partition(":")
        pairs[key.strip()] = value.strip()
    ordered = [k for k in KEY_ORDER if k in pairs]
    ordered += sorted(k for k in pairs if k not in KEY_ORDER)
    out = [f"{k}: {pairs[k]}" for k in ordered]
    return out + leftovers


def norm_body(body: str) -> tuple[str, list[str]]:
    """规范化正文结构，返回 (新正文, 内容层问题列表)。

    保守策略：只按 `#`/`##`/`###` 切块，块内文本逐行 rstrip 后原样保留。
    出现无法归类的结构（连续两个 H1、H3 出现在 H2 之前）不硬改，
    记进 issues 交给人看。
    """
    issues: list[str] = []
    lines = [ln.rstrip() for ln in body.split("\n")]

    # 切成 (level, 标题, 内容行)
    blocks: list[tuple[int, str, list[str]]] = []
    for line in lines:
        m1 = H1_RE.match(line)
        m3 = H3_RE.match(line)
        m2 = H2_RE.match(line)
        if m1:
            blocks.append((1, m1.group(1).strip(), []))
        elif m2:
            blocks.append((2, m2.group(1).strip(), []))
        elif m3:
            blocks.append((3, m3.group(1).strip(), []))
        else:
            if blocks:
                blocks[-1][2].append(line)
            elif line.strip():
                # H1 之前有正文：不正常，但没有安全的自动修法
                issues.append("正文内容出现在第一个标题之前")

    if not blocks:
        return "", issues

    h1s = [b for b in blocks if b[0] == 1]
    if len(h1s) > 1:
        issues.append(f"出现 {len(h1s)} 个 H1（应为 1 个）")

    # 小节名归一 + 层级检查
    fixed: list[tuple[int, str, list[str]]] = []
    for level, title, content in blocks:
        if level == 2:
            title = SECTION_RENAME.get(title, title)
        if level == 3 and not any(lv == 2 for lv, _t, _c in fixed):
            issues.append(f"### {title} 出现在任何 ## 之前")
        fixed.append((level, title, [c.rstrip() for c in content]))

    # 空素材：有 H1、有来源、但没有原始材料 → 补小节 + 说明
    has_material = any(lv == 2 and t == "原始材料" for lv, t, _c in fixed)
    if not has_material and any(lv == 2 and t == "来源" for lv, t, _c in fixed):
        fixed.insert(1, (2, "原始材料", ["", EMPTY_MATERIAL_NOTE, ""]))

    # 来源小节必须最后
    src_idx = [i for i, (lv, t, _c) in enumerate(fixed) if lv == 2 and t == "来源"]
    if len(src_idx) == 2 or (src_idx and src_idx[0] != len(fixed) - 1
                             and any(lv == 2 for lv, _t, _c in fixed[src_idx[0] + 1:])):
        # 只把「来源」提到最后；若它后面还有别的 H2，说明顺序错了
        src = [b for b in fixed if b[0] == 2 and b[1] == "来源"]
        rest = [b for b in fixed if not (b[0] == 2 and b[1] == "来源")]
        fixed = rest[:1] + [b for b in rest[1:]] + src

    # 组装：块与块之间恰好一个空行，块内去掉首尾空行
    out: list[str] = []
    for level, title, content in fixed:
        body_lines = list(content)
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        if out:
            out.append("")
        out.append(f"{'#' * level} {title}")
        if body_lines:
            out.append("")
            out.extend(body_lines)
    return "\n".join(out), issues


def normalize(text: str) -> tuple[str, list[str]]:
    """把一份 md 规范化为目标形态。纯函数，便于测试。"""
    flat = text.replace("\r\n", "\n").replace("\r", "\n")
    front, body = split_front(flat)
    body_new, issues = norm_body(body)
    parts: list[str] = []
    if front:
        parts.append("---")
        parts.extend(norm_front(front))
        parts.append("---")
        parts.append("")
    parts.append(body_new.rstrip("\n"))
    result = "\n".join(parts).rstrip("\n") + "\n"
    return result, issues


def content_issues(name: str, text: str) -> list[str]:
    """内容层问题：只报告，不改（改了就是篡改原文）。"""
    issues: list[str] = []
    front, _body = split_front(text)
    meta = {}
    for line in front:
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip().strip('"')
    title = meta.get("title", "")
    if title.startswith("Douyin favorite "):
        issues.append("标题是占位符（Douyin favorite <id>），需人工补")
    if "#" in title:
        issues.append("标题含 #标签，渲染进正文")
    return issues


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fix", action="store_true", help="真的落盘")
    ap.add_argument("--check", action="store_true", help="有违规即退出码 1")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件")
    args = ap.parse_args()

    files = sorted(KB_DIR.glob("*.md"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"没有找到 md：{KB_DIR}")
        return 1

    changed: list[tuple[Path, str, str]] = []
    structure_problems: dict[str, list[str]] = {}
    content_problems: dict[str, list[str]] = {}
    for path in files:
        try:
            # 必须按字节读：Path.read_text 会做通用换行转换（CRLF → LF），
            # 于是「只错在 CRLF」的文件被判定为无需修改，--fix 就漏写，
            # 而 write_text 只对 changed 生效——这类文件会永远停在 CRLF。
            raw = path.read_bytes()
            original = raw.decode("utf-8", "replace")
        except OSError as exc:
            print(f"  读取失败 {path.name}: {exc}")
            continue
        fixed, issues = normalize(original)
        if issues:
            structure_problems[path.name] = issues
        ci = content_issues(path.name, original)
        if ci:
            content_problems[path.name] = ci
        if fixed != original:
            changed.append((path, original, fixed))

    print(f"扫描 {len(files)} 个文件，需规范化 {len(changed)} 个"
          f"（{len(changed) / len(files):.1%}）")
    if structure_problems:
        print(f"\n结构问题（已自动修正或无法安全修正）：{len(structure_problems)} 个文件")
        for name, issues in list(structure_problems.items())[:8]:
            print(f"  {name}: {'；'.join(issues)}")
    if content_problems:
        by_kind: dict[str, int] = {}
        for issues in content_problems.values():
            for i in issues:
                by_kind[i] = by_kind.get(i, 0) + 1
        print(f"\n内容问题（只报告，不修改）：{len(content_problems)} 个文件")
        for kind, n in sorted(by_kind.items(), key=lambda x: -x[1]):
            print(f"  {kind}: {n}")

    if not changed:
        print("\n全部符合规范")
        return 0

    # 采样展示改动形态
    print("\n改动样例（前 3 个）：")
    for path, before, after in changed[:3]:
        b = before.replace("\r\n", "\n")
        print(f"  {path.name}: {len(before)} → {len(after)} 字符，"
              f"CRLF={'是' if chr(13) in before else '否'}")

    if args.check:
        print("\n[--check] 存在不符合规范的文件")
        return 1

    if not args.fix:
        print("\n[DRY-RUN] 未写盘，加 --fix 生效")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = OUT_DIR / f"md-backup-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for path, before, _after in changed:
        shutil.copy2(path, backup_dir / path.name)
    print(f"\n备份 {len(changed)} 个原文件：{backup_dir}")

    for path, _before, after in changed:
        path.write_text(after, encoding="utf-8", newline="\n")

    manifest = OUT_DIR / f"md-normalize-{stamp}.json"
    manifest.write_text(json.dumps(
        {"changed": len(changed), "total": len(files),
         "files": [p.name for p, _b, _a in changed],
         "structure": structure_problems, "content": content_problems},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已规范化 {len(changed)} 个文件；清单：{manifest}")

    # 幂等自证：立刻按同一规则复算一遍
    again = 0
    for path, _b, after in changed:
        now = path.read_text(encoding="utf-8")
        if normalize(now)[0] != now:
            again += 1
    print(f"幂等自检：复算仍有 {again} 个文件会被改动"
          + ("（应为 0，说明规则不自洽）" if again else "（符合预期）"))
    return 0 if again == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
