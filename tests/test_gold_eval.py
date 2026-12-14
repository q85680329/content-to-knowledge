"""R37 金标准评测脚本口径回归（2026-12-11）。

bug：eval_gold.recompute_machine_volumes 给 model_tags 传空串，而生产
build_kb.load_content 传 summaries.tags。结果靠摘要模型标签兜底归卷的条目
在评测里假判「未判出」，生产里其实归对了——评测器错怪分类器。
本测试用生产库真实条目锁住「评测取数 == 生产取数」这一条。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.eval_gold import recompute_machine_volumes  # noqa: E402

# 生产库里这两条靠 summaries.tags 兜底归卷（title/desc/tags 三路均判不出）。
# 修复前 recompute 给 model_tags 传空串 → domains=[] → 假「未判出」。
SUMMARIES_TAG_FALLBACK = {
    "douyin:7677561411970616576": "AI与效率",   # 纸雕动画Skill
    "douyin:7502718812522499385": "音乐乐器",    # 第57次取消发送
}


def test_recompute_uses_summaries_tags_fallback():
    """靠摘要标签兜底的条目，评测重算必须给出与生产一致的卷名。"""
    got = recompute_machine_volumes(list(SUMMARIES_TAG_FALLBACK))
    for uid, expected in SUMMARIES_TAG_FALLBACK.items():
        assert got[uid] == expected, f"{uid}: 期望 {expected}，实得 {got[uid]!r}"


def test_recompute_shape():
    """返回 dict 键为 uid、值为卷名字符串（含未判出的空串）。"""
    uid = next(iter(SUMMARIES_TAG_FALLBACK))
    got = recompute_machine_volumes([uid])
    assert list(got) == [uid]
    assert isinstance(got[uid], str)
