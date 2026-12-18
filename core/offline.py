"""Q64（2026-12-05）：离线开关统一到一处。

**问题**：`HF_HUB_OFFLINE=1` 此前散在 3 个脚本里（ab_test_models /
pipeline_daemon / refresh_new_favorites），各写各的。漏一处就可能触发
一次 HuggingFace 联网请求——本机没有稳定的 HF 通路，那一步会挂起几十秒
再超时，把流水线拖慢。

**改法**：统一从 `core.offline` 取。新增脚本要设离线开关时调
`apply_offline()`，不要再各自写环境变量。

**注意**：这个开关只影响 **HuggingFace Hub**（模型/分词器下载）。
ollama 是本地服务，不需要它；抖音采集是浏览器自动化，也不需要。
"""

from __future__ import annotations

import os

# HuggingFace 相关的环境变量（不止 HF_HUB_OFFLINE 一个会触发联网）
_HF_ENV = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "HF_DATASETS_OFFLINE": "1",
}


def apply_offline(enabled: bool = True) -> dict[str, str]:
    """设置（或清除）离线开关。返回实际生效的环境变量。

    用 `setdefault` 语义：外部已经显式设过的不覆盖——
    允许用户在环境里临时关掉离线（比如调试模型下载）。
    """
    if not enabled:
        for key in _HF_ENV:
            os.environ.pop(key, None)
        return {}
    applied: dict[str, str] = {}
    for key, value in _HF_ENV.items():
        if key not in os.environ:
            os.environ[key] = value
            applied[key] = value
        else:
            applied[key] = os.environ[key]
    return applied


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=离线判定旧入口；真相源 apply_offline()
def is_offline() -> bool:
    """当前是否处于离线模式。"""
    return os.environ.get("HF_HUB_OFFLINE", "") == "1"
