"""ima markdown 渲染探针 2（2026-12-05）：表格细节 / 图片尺寸 / 段落结构。

探针 1 已经测出大方向（表格可用、列表符号会消失、粗体会被剥掉）。
这一轮测**设计排版真正需要的细节**：

1. 表格单元格里的 `<br>` 能不能换行？（决定「要点」能不能进表格）
2. 表格能不能用空表头？（决定元信息表长什么样）
3. **图片能不能限宽**（用户明确要求「图片的大小你也要合理设计」）：
   - markdown `![](url)` → 转成 `<img src=...>`，那 HTML 写法呢？
   - `<img src="..." width="600">` 会不会被保留？
   - 有没有别的限宽手段？
4. 引用块多行的实际表现（前面测到「多行合并」，要确认到底几行）
5. 段落之间空行是不是必需（不空行会被切碎）

用法：python scripts/ima_render_probe2.py --apply
然后用 MCP 语义检索查「探针2」读 chunk。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

IMG = ("https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c000-ce/"
       "o0F4GeELBI8OIKsdeAUgLFFxEJ72AAceBJVAjN~tplv-dy-aweme-images-v2:"
       "1844:1440:q75.webp")

PROBE = """# 探针2：表格细节与图片尺寸

## 一、表格里的换行

| 项目 | 内容 |
|---|---|
| 讲了什么 | 第一行<br>第二行 |
| 要点 | 要点甲<br>要点乙<br>要点丙 |

## 二、空表头

| | |
|---|---|
| 作者 | 李开学 |
| 收录 | 2026-12 |

## 三、三列表格

| 编号 | 标题 | 类型 |
|---|---|---|
| 12-3456 | 示例标题 | 视频 |
| 12-3457 | 另一条 | 图文 |

## 四、图片限宽（markdown 写法）

![宽图A](IMGURL)

## 五、图片限宽（HTML 写法带 width）

<img src="IMGURL" width="600" />

## 六、图片限宽（HTML 带 style）

<img src="IMGURL" style="max-width:600px" />

## 七、引用块多行

> 作者：李开学
> 收录：2026-12
> 来源：抖音

## 八、段落空行测试

这一段后面紧跟下一段，没有空行。
这一段和上一段应该会被粘连。

这一段前面有空行。

## 九、要点并列（独立段落 + 中点前缀）

· 要点甲的完整内容

· 要点乙的完整内容

· 要点丙的完整内容

探针2结束。
""".replace("IMGURL", IMG)


def main() -> int:
    ap = argparse.ArgumentParser(description="ima markdown 渲染探针 2")
    ap.add_argument("--apply", action="store_true", help="真投递到「99 测试」夹")
    ap.add_argument("--title", default="探针2：表格细节与图片尺寸")
    args = ap.parse_args()

    out = ROOT / "config" / "tmp" / "render_probe2.md"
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
    if target not in folders:
        folder_id = ima.ensure_folder(kb, target, folders)
    else:
        folder_id = folders[target]
    media_id = ima.upload_markdown(
        kb, out, folder_id=folder_id, title=args.title, dedupe=False
    )
    print(f"已投递：media_id={media_id}")
    print("下一步：MCP 检索「探针2」，读 chunk 看表格/图片怎么变。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
