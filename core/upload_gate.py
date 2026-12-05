#!/usr/bin/env python
"""ima 投递闸门。

为什么要两个开关
----------------
ima **没有删除接口**：投进去的条目只能改名、不能删除；投错目录、投错内容、
重复投递，都是永久污染（唯一出路是人工在客户端删，而批量投递几百条时
人工也救不回来）。

所以「真投递」必须同时满足两个条件：

1. ``--apply``——声明意图；
2. ``--confirm-upload``（或环境变量 ``IMA_UPLOAD_CONFIRM=1``）——声明
   **本地卷已经人工检查过**。

只加 ``--apply`` 会被本闸门拦下并打印提示。这不是形式主义：它是把
「本地修好 → 人工确认 → 再进 ima」这条用户明确要求的链路，写进代码里，
而不是靠执行者记性。
"""
from __future__ import annotations

import os
import sys


def require_confirm(script: str, applied: bool, confirmed: bool = False) -> bool:
    """返回 True 表示可以继续投递。"""
    if not applied:
        return True
    if confirmed or os.environ.get("IMA_UPLOAD_CONFIRM") == "1":
        return True
    print(
        "⛔ 投递闸门：ima 没有删除接口，投进去只能改名不能删除。\n"
        f"   {script} --apply 单独使用会被拦下，因为「本地已人工检查」这一关\n"
        "   没有被确认。确认本地卷/卡片无误后，加 --confirm-upload 重跑：\n"
        f"       python scripts/{script} --apply --confirm-upload\n"
        "   （守护进程调用可设环境变量 IMA_UPLOAD_CONFIRM=1）",
        file=sys.stderr,
    )
    return False
