"""A18 人工分类覆盖层（方案 A「先裁定后应用」的应用产物之一）。

背景：``build_kb.py`` 归卷不看 ``items.bucket``——它每条实时调
``plan_structure.classify_item_with_fallback()`` 得到 ``domains[0]``，
再经 ``DOMAIN_GROUP`` 映射成卷。所以只在控制台改 ``bucket`` 是**假纠正**：
标签变了、卷里位置不变。人工纠正必须落进分类链路本身。

优先级设计：人工 > 规则 > 模型标签 > 模型兜底缓存。
文件不存在 / 为空 / 损坏 → 返回空字典，``human_domain()`` 恒为空串，
``classify_item_with_fallback`` 的新分支不会进入，**对存量行为零影响**。

写入方只有 ``scripts/apply_decisions.py``（双开关确认后）。
控制台只把意图记进 ``human_decisions`` 表（applied=0），不碰本文件。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
HUMAN_CLASSIFY_PATH = ROOT / "config" / "state" / "human_classify.json"

# (mtime_ns, data)：按文件时间戳失效，应用脚本写完下一轮自动生效。
_CACHE: tuple[int, dict[str, dict]] | None = None


def load_human_classify() -> dict[str, dict]:
    """读人工覆盖表。坏文件按空处理（fail-safe，绝不因脏数据中断归卷）。"""
    global _CACHE
    try:
        mtime = HUMAN_CLASSIFY_PATH.stat().st_mtime_ns
    except OSError:
        return {}
    if _CACHE is not None and _CACHE[0] == mtime:
        return _CACHE[1]
    try:
        raw: Any = json.loads(HUMAN_CLASSIFY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return {}
    data = {str(k): v for k, v in items.items() if isinstance(v, dict)}
    _CACHE = (mtime, data)
    return data


def human_domain(uid: str) -> str:
    """返回该 uid 的人工指定领域 key；无覆盖返回空串。"""
    if not uid:
        return ""
    return str(load_human_classify().get(uid, {}).get("domain") or "").strip()


def clear_cache() -> None:
    """应用脚本写入后显式失效（同进程内立即生效）。"""
    global _CACHE
    _CACHE = None
