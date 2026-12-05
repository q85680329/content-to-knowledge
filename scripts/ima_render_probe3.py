"""ima markdown 渲染探针 3（2026-12-05）：折叠（details/summary）。

用户要求「口播原文要折叠，可行的情况下」。

**必须实测**：ima 走的是自己的 markdown 转换器，不确定支不支持
HTML 的 `<details>`/`<summary>`（折叠块）。如果不支持，`<details>`
会变成裸标签或被整段剥掉——那就是把正文搞砸了。

用法：python scripts/ima_render_probe3.py --apply
然后用 MCP 语义检索查「探针3」读 chunk。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

PROBE = """# 探针3：折叠块

## 一、details/summary 折叠

<details>
<summary>口播原文（点击展开）</summary>

这是折叠块里的第一段内容。这是一段比较长的口播文字，用来测试折叠块里的内容是否会被正常索引和渲染。

这是第二段。折叠块如果不生效，这两段就会直接暴露在正文里。

</details>

## 二、details 里带 markdown 表格

<details>
<summary>工具表格（点击展开）</summary>

| 工具 | 用途 |
|---|---|
| 豆包 | 润色改写 |
| Gemini | 中文写作 |

</details>

## 三、折叠后的普通段落（对照）

这段不在折叠块里，应该正常显示。

探针3结束。
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="ima markdown 渲染探针 3（折叠）")
    ap.add_argument("--apply", action="store_true", help="真投递到「99 测试」夹")
    ap.add_argument("--title", default="探针3：折叠块 details")
    args = ap.parse_args()

    out = ROOT / "config" / "tmp" / "render_probe3.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(PROBE, encoding="utf-8")
    print(f"探针内容已写：{out}")

    if not args.apply:
        print("（未投递。加 --apply 投到「99 测试」夹）")
        return 0

    import ima_openapi as ima
    from core.ima_target import kb_id

    kb = kb_id()
    folders = ima.list_folders(kb)
    target = "99 测试"
    folder_id = folders.get(target) or ima.ensure_folder(kb, target, folders)
    media_id = ima.upload_markdown(
        kb, out, folder_id=folder_id, title=args.title, dedupe=False
    )
    print(f"已投递：media_id={media_id}")
    print("下一步：MCP 检索「探针3」，看 details 是否被保留。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
