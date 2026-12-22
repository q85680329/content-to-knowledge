# -*- coding: utf-8 -*-
"""R282：主题归属不要给「无正文/纯占位」条目白烧 LLM。

2026-12-20 实测：topic_grow.assign 每 5 分钟跑一次，3 条「图片收藏 /
无效链接」条目既无正文也无 OCR，LLM 每次都空返 → 每轮白烧 3 次推理，
日志永远停在「未归属 3」。本测试钉住跳过规则，避免回潮。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import topic_grow as tg  # noqa: E402


class _Result:
    def fetchall(self):
        return []

    def __iter__(self):
        return iter([])


class _FakeConn:
    def execute(self, _sql, *_args):
        return _Result()

    def commit(self):
        return None


def _item(title: str, tags: str = "", summary: str = "", ocr: str = "") -> dict:
    return {"uid": "u1", "title": title, "tags": tags,
            "summary": summary, "ocr": ocr}


def test_placeholder_signals_are_not_assignable():
    assert tg.has_assignable_signal(_item("")) is False
    assert tg.has_assignable_signal(_item("https://mp.weixin.qq.com/s?abc")) is False
    assert tg.has_assignable_signal(_item(
        "图片收藏", "图片占位|无效转录",
        "该转录内容仅包含一张图片的占位符，未提取到任何口播文字")) is False


def test_real_text_signal_is_assignable():
    assert tg.has_assignable_signal(_item(
        "Gemini 设置全局 Prompt 技巧", "AI工具|提示词", "讲解全局提示词配置")) is True
    # 标题是占位的，但 OCR 有真内容 → 仍可判
    assert tg.has_assignable_signal(_item("图片收藏", ocr="左上角写着周末特惠 9 折")) is True


def test_assign_does_not_call_llm_for_contentless_item(monkeypatch):
    monkeypatch.setattr(tg, "load_topics", lambda _c: [])
    monkeypatch.setattr(tg, "load_items", lambda _c: [_item(
        "图片收藏", "图片占位|无效转录",
        "该转录内容仅包含一张图片的占位符，未提取到任何口播文字")])
    monkeypatch.setattr(tg, "purge_dropped", lambda _c: 0)
    monkeypatch.setattr(tg, "baseline_topic", lambda _i, _t: (None, 0.0))

    def _boom(*_a, **_k):
        raise AssertionError("无文本信号条目不应送 LLM")

    monkeypatch.setattr(tg, "call_llm", _boom)
    stats = tg.assign(_FakeConn(), use_llm=True)
    assert stats["unassigned"] == 1
    assert stats["llm"] == 0
    assert stats["failed"] == 0


def test_assign_still_calls_llm_for_real_item(monkeypatch):
    calls = []

    def _fake_llm(*_a, **_k):
        calls.append(1)
        return {"topics": [], "score": 0}

    monkeypatch.setattr(tg, "load_topics", lambda _c: [])
    monkeypatch.setattr(tg, "load_items", lambda _c: [_item(
        "Gemini 设置全局 Prompt 技巧", "AI工具|提示词", "讲解全局提示词配置")])
    monkeypatch.setattr(tg, "purge_dropped", lambda _c: 0)
    monkeypatch.setattr(tg, "baseline_topic", lambda _i, _t: (None, 0.0))
    monkeypatch.setattr(tg, "call_llm", _fake_llm)

    tg.assign(_FakeConn(), use_llm=True)
    assert calls == [1]
