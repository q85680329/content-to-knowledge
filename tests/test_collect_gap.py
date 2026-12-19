"""R267：采集缺口清单（browser_collector.last_gap + cli._write_collect_gap）。

【背景】借鉴 douyin-favorites-organizer 的「缺口清单」（fetch_gap.py）：
抓取时记录**缺口**（哪些没拿到），后续可单独补抓，不重跑全量。

本项目原本**静默丢缺口**：
  · `has_more=False` → 直接 break，剩下的没抓到就结束了；
  · 分页不推进 → raise，但**已抓到的部分也没告诉调用方**；
  · `_source_item` 返回 None（aweme_id 不合法）→ `continue`，条目被跳过。
→ 调用方只知道「拿到 N 条」，不知道该拿多少、少了什么、在哪断的。

【不改变返回契约】`collect_browser_favorites` 仍返回 `list[dict]`，
改用**模块级状态**记录缺口，由 CLI 落盘。理由：改返回类型会破坏 11 个调用点。

【与 gone 的关系】两者互补，不重复：
  · gone：抓到过、后来失效 → 只标不删；
  · gap：**根本没抓到** → 本清单。
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SUB_SRC = ROOT / "douyin-favorites-to-knowledge" / "src"
sys.path.insert(0, str(SUB_SRC))
sys.path.insert(0, str(ROOT))


@pytest.fixture
def bc():
    """导入子项目的 browser_collector。"""
    import douyin_favorites_knowledge.browser_collector as mod
    return mod


# ---------- ① last_gap 的字段契约 ----------

def test_last_gap_has_all_fields(bc):
    """缺口台账必须有固定字段（宿主/报告按这些字段读）。"""
    bc._reset_gap(300, "collection")
    gap = bc.last_gap()
    for field in ("requested", "collected", "skipped", "has_more",
                  "cursor", "stop_reason", "error", "at", "source"):
        assert field in gap, f"缺字段 {field}"


def test_reset_gap_initialises_counters(bc):
    bc._reset_gap(50, "like")
    gap = bc.last_gap()
    assert gap["requested"] == 50
    assert gap["source"] == "like"
    assert gap["collected"] == 0
    assert gap["skipped"] == 0
    assert gap["stop_reason"] == "unknown"


def test_last_gap_returns_copy(bc):
    """返回的是快照，改它不影响内部状态（防外部误改）。"""
    bc._reset_gap(10, "collection")
    snap = bc.last_gap()
    snap["collected"] = 999
    assert bc.last_gap()["collected"] == 0, "返回的不是副本，外部改动会污染内部状态"


def test_reset_clears_previous_state(bc):
    """新一轮采集要清掉上一轮的计数（否则缺口会累加）。"""
    bc._reset_gap(10, "collection")
    bc._GAP_STATE["collected"] = 500
    bc._GAP_STATE["skipped"] = 7
    bc._reset_gap(10, "collection")
    assert bc.last_gap()["collected"] == 0
    assert bc.last_gap()["skipped"] == 0


# ---------- ② 采集循环确实在记录 ----------

def test_collect_loop_records_gap(bc, monkeypatch):
    """★ 端到端（不打真浏览器）：伪造一次分页，验证缺口被记录。

    这是防自证循环的关键——只测 _reset_gap 不够，要验证**采集循环里
    真的在更新计数**。
    """
    calls = {"n": 0}

    class FakeCollector:
        def __init__(self, **kw):
            pass

        async def open(self, headless=True):
            pass

        async def navigate(self):
            pass

        async def authenticated(self):
            return True

        async def close(self):
            pass

        async def fetch_page(self, cursor, count):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "has_more": True, "cursor": 20,
                        "items": [{"aweme_id": "7120526789444783374", "title": "a"},
                                  {"aweme_id": "", "title": "bad-id"},
                                  "not-a-dict"]}
            # 第二页：has_more=False → 到底
            return {"ok": True, "has_more": False, "cursor": 40,
                    "items": [{"aweme_id": "7120526789444783375", "title": "b"}]}

    async def fake_refresh(collector, items):
        pass

    async def fake_cookies(collector):
        pass

    monkeypatch.setattr(bc, "BrowserCollector", FakeCollector)
    monkeypatch.setattr(bc, "_refresh_video_urls", fake_refresh)
    monkeypatch.setattr(bc, "_remember_cdn_cookies", fake_cookies)
    monkeypatch.setenv("DOUYIN_PAGE_DELAY", "0")

    items = bc.asyncio.run(bc._collect(
        max_items=10, interactive_login=False, headed=False,
        channel=None, source="collection"))

    gap = bc.last_gap()
    assert len(items) == 2, f"应抓到 2 条，实际 {len(items)}"
    assert gap["collected"] == 2
    # 一条空 aweme_id + 一条非 dict → skipped=2
    assert gap["skipped"] == 2, f"skipped 应为 2，实际 {gap['skipped']}"
    assert gap["stop_reason"] == "exhausted"
    assert gap["has_more"] is False


def test_collect_records_pagination_stall(bc, monkeypatch):
    """分页不推进 → stop_reason=pagination_stalled（不再静默）。"""
    class FakeCollector:
        def __init__(self, **kw):
            pass

        async def open(self, headless=True):
            pass

        async def navigate(self):
            pass

        async def authenticated(self):
            return True

        async def close(self):
            pass

        async def fetch_page(self, cursor, count):
            # 永远返回同一个 cursor → 卡住
            return {"ok": True, "has_more": True, "cursor": 0,
                    "items": [{"aweme_id": "7120526789444783374", "title": "a"}]}

    async def fake_refresh(collector, items):
        pass

    async def fake_cookies(collector):
        pass

    monkeypatch.setattr(bc, "BrowserCollector", FakeCollector)
    monkeypatch.setattr(bc, "_refresh_video_urls", fake_refresh)
    monkeypatch.setattr(bc, "_remember_cdn_cookies", fake_cookies)
    monkeypatch.setenv("DOUYIN_PAGE_DELAY", "0")

    with pytest.raises(ValueError):
        bc.asyncio.run(bc._collect(
            max_items=10, interactive_login=False, headed=False,
            channel=None, source="collection"))

    gap = bc.last_gap()
    assert gap["stop_reason"] == "pagination_stalled"
    assert gap["error"], "分页卡住要记原因"


# ---------- ③ CLI 落盘 ----------

def test_cli_write_collect_gap_creates_file(tmp_path, monkeypatch):
    """CLI 把缺口写到 ledger 同目录的 collect_gap.json。"""
    import douyin_favorites_knowledge.browser_collector as bc
    from douyin_favorites_knowledge import cli

    ledger = tmp_path / "ledger.sqlite3"
    ledger.write_bytes(b"")

    class FakeConfig:
        ledger_path = ledger

    bc._reset_gap(77, "collection")
    bc._GAP_STATE["collected"] = 70
    bc._GAP_STATE["skipped"] = 3
    bc._GAP_STATE["stop_reason"] = "exhausted"

    path = cli._write_collect_gap(FakeConfig(), "collection")
    assert path == tmp_path / "collect_gap.json"
    assert path.is_file()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["requested"] == 77
    assert data["collected"] == 70
    assert data["skipped"] == 3
    assert data["stop_reason"] == "exhausted"


def test_cli_write_collect_gap_is_atomic_json(tmp_path):
    """台账必须是合法 JSON（能被宿主直接读）。"""
    import douyin_favorites_knowledge.browser_collector as bc
    from douyin_favorites_knowledge import cli

    ledger = tmp_path / "ledger.sqlite3"
    ledger.write_bytes(b"")

    class FakeConfig:
        ledger_path = ledger

    bc._reset_gap(10, "like")
    path = cli._write_collect_gap(FakeConfig(), "like")
    json.loads(path.read_text(encoding="utf-8"))  # 不抛即合法
    assert path.name == "collect_gap.json"


def test_cli_gap_does_not_break_sync_on_write_failure(tmp_path, monkeypatch):
    """台账写失败**不该**让整个 sync 失败（它是观测数据，不是业务数据）。"""
    import douyin_favorites_knowledge.browser_collector as bc
    from douyin_favorites_knowledge import cli

    ledger = tmp_path / "ledger.sqlite3"
    ledger.write_bytes(b"")

    class FakeConfig:
        ledger_path = ledger

    def boom(*a, **k):
        raise OSError("磁盘满")

    monkeypatch.setattr(cli, "atomic_write_json", boom)
    bc._reset_gap(10, "collection")
    # 不抛异常 = 符合预期
    cli._write_collect_gap(FakeConfig(), "collection")
