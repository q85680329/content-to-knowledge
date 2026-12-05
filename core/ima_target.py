"""Q90（2026-12-05）：ima 目标位置 —— 知识库 ID 与平台夹的唯一读取点。

此前 `ima_kb_TZadH1yS` 硬编码在 7 个脚本里。换库要改 7 处，漏一处就把内容
投进错误的库——而 ima **没有删除接口**，投错的代价不可逆（只能改名或移动）。

本模块只做一件事：把「投到哪儿」这个口径收到一处，配置在 config/settings.py
（`ima.kb_id` / `ima.platform_folder`），可用 `knowledge.cmd config --set` 改。

用法::

    from core.ima_target import kb_id, platform_folder
    kb = kb_id()
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import load_settings  # noqa: E402


def kb_id(default: str = "") -> str:
    """目标知识库 ID。

    优先级：环境变量 IMA_KB_ID > config/settings.py 的 ima.kb_id > default。
    环境变量放最前是为了让「一次性投到别的库试投」不用改配置文件。
    """
    env = os.environ.get("IMA_KB_ID", "").strip()
    if env:
        return env
    try:
        value = (load_settings().ima_kb_id or "").strip()
    except Exception:      # noqa: BLE001  配置损坏不该让投递脚本崩
        value = ""
    return value or default


def platform_folder(default: str = "抖音") -> str:
    """一级平台夹名（各分类卷的父夹）。"""
    env = os.environ.get("IMA_PLATFORM_FOLDER", "").strip()
    if env:
        return env
    try:
        value = (load_settings().ima_platform_folder or "").strip()
    except Exception:      # noqa: BLE001
        value = ""
    return value or default


# ---------------------------------------------------------------- 禁碰区
#
# ima 的知识库「我的知识库」是**用户本人的混合库**：里面既有抖音收藏卷，
# 也有用户自己的工作报告、证件、生意素材（实测「工作 / 图片素材」下 287 张
# 露露素材与养生水素材）。
#
# ima **没有删除接口**（只能改名或移动），所以任何写到这些名字上的动作
# 都可能永久毁掉用户资料。这里的禁碰清单是代码级保险：脚本宁可报错，
# 也不能往这些名字上写。
#
# 规则：禁碰项按**顶层夹名**匹配；命中即抛错，不做「大概是用户的东西」
# 这种猜测——猜错一次就是不可逆的损失。

PROTECTED_ROOT_FOLDERS: frozenset[str] = frozenset({
    "工作",          # 用户的个人工作资料（年报/证件/生意素材）
    "个人证件与资料",
    "图片素材",
})


class ProtectedFolderError(RuntimeError):
    """试图写入用户自有资料夹。"""


def assert_not_protected(name: str) -> None:
    """名字命中禁碰清单就抛错。空名与我们的平台夹不受影响。"""
    clean = (name or "").strip()
    if not clean:
        return
    # 只看第一段（顶层夹名）。「工作 / 2025」这种带路径的也要拦。
    top = clean.split("/")[0].strip()
    if top in PROTECTED_ROOT_FOLDERS:
        raise ProtectedFolderError(
            f"「{clean}」是用户自有资料夹（禁碰清单："
            f"{'、'.join(sorted(PROTECTED_ROOT_FOLDERS))}）。"
            f"ima 没有删除接口，写错不可逆——换个名字或换个位置。"
        )
