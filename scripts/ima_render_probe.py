"""实测 ima 对 markdown 元素的渲染规则（2026-12-05）。

为什么必须实测：此前文档里写「ima 不渲染 markdown 表格（无证据）」，
「无证据」的意思是**从来没验证过**——只是因为怕表格不渲染会变成一堆竖线，
就保守地全改成引用块了。用户指出「ima 可插入的那些设计选择你可以使用」，
那就该把这件事查清楚，而不是继续凭猜测。

怎么测：造一份**每种 markdown 元素各一段**的探针笔记，投到「99 测试」夹，
再用 MCP 的语义检索把它的 chunk 读回来——ima 返回的 chunk 是**转换后的
HTML**（实测：`# 标题` → `<h1>`、`![](url)` → `<img src=...>`），
于是能直接看出每种元素被转成了什么。

这个脚本只生成探针内容并（可选）投递；判定结果由人读 chunk 后写进
docs/ima-markdown-rendering.md。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

PROBE = """# 渲染探针：标题层级

## 二级标题 H2

### 三级标题 H3

#### 四级标题 H4

正文段落，中间有**粗体**、*斜体*、~~删除线~~、`行内代码`、[链接文本](https://example.com)。

## 列表

- 无序列表项一
- 无序列表项二
  - 嵌套子项
- 无序列表项三

1. 有序列表项一
2. 有序列表项二
3. 有序列表项三

- [ ] 未完成任务
- [x] 已完成任务

## 引用

> 引用块第一行
> 引用块第二行

## 代码块

行内代码已在上方。这里是代码块：

```python
def hello(name):
    return f"你好，{name}"
```

## 分隔线

上面与下面之间是分隔线：

---

## 表格

| 字段 | 含义 | 取值 |
|---|---|---|
| 编号 | 条目稳定号 | 12-3456 |
| 类型 | 内容类型 | 视频/图文 |
| 分数 | 价值分 | 0-10 |

## 图片

![探针图片](https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c000-ce/o0F4GeELBI8OIKsdeAUgLFFxEJ72AAceBJVAjN~tplv-dy-aweme-images-v2:1844:1440:q75.webp)

## 高亮与提示

**加粗小标题**

> 这是引用块，用来放元信息。

探针结束。
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="ima markdown 渲染探针")
    ap.add_argument("--apply", action="store_true", help="真投递到「99 测试」夹")
    ap.add_argument("--title", default="渲染探针：markdown 元素对照")
    args = ap.parse_args()

    out = ROOT / "config" / "tmp" / "render_probe.md"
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
        print(f"「{target}」夹不存在，先建")
        folder_id = ima.ensure_folder(kb, target, folders)
    else:
        folder_id = folders[target]
    media_id = ima.upload_markdown(
        kb, out, folder_id=folder_id, title=args.title, dedupe=False
    )
    print(f"已投递：media_id={media_id}")
    print("下一步：用 MCP 语义检索查「渲染探针」，读 chunk 里的 HTML。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
