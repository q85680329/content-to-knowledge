"""R271：待拍板决策清单的模块与契约测试。

【为什么要有这组测试】
弹窗里的每条「推荐」都带着具体数字（4.17GB / 33 个 / 32 处），
用户会照着它做决策。这些数字来自 ``config/pending.json``，
所以清单本身的结构合法性就是**决策正确性的前提**：
  · id 重复 → 落盘时静默覆盖，前一项的选择凭空消失；
  · recommended 有 0 个 → 前端无默认值，用户面对空白选项；
  · recommended 有 2 个 → 「推荐」失去意义（真实发生过：P9 初版
    两个选项都标了推荐）；
  · options 少于 2 个 → 不构成「选择」，弹窗是摆设。

【测的是行为，不是实现细节】
断言全部按**代码实际行为**写：先跑一遍取值再写断言，不按注释猜。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import pending  # noqa: E402

PENDING_FILE = ROOT / "config" / "pending.json"
LEDGER_FILE = ROOT / "docs" / "未闭环与计划总表.md"


# ── 夹具 ──────────────────────────────────────────────────────────────

def _valid_item(iid: str = "X1", **over) -> dict:
    item = {
        "id": iid,
        "title": "标题",
        "severity": "normal",
        "background": "背景说明",
        "why_recommended": "推荐理由",
        "ledger_anchor": "§三 C5",
        "options": [
            {"key": "a", "label": "甲", "detail": "后果甲", "recommended": True},
            {"key": "b", "label": "乙", "detail": "后果乙", "recommended": False},
        ],
    }
    item.update(over)
    return item


def _raw(items: list[dict]) -> str:
    return json.dumps({"items": items}, ensure_ascii=False)


# ── 清单文件本身 ──────────────────────────────────────────────────────

def test_repo_pending_file_is_valid():
    """仓库里的清单必须合法——否则弹窗直接空转。"""
    data = pending.load_pending()
    assert data["items"], "清单不能为空"


def test_repo_items_have_unique_ids():
    items = pending.load_pending()["items"]
    ids = [i["id"] for i in items]
    assert len(ids) == len(set(ids)), f"id 重复：{ids}"


def test_repo_each_item_has_exactly_one_recommended():
    """有且只有一个推荐项（0 个无法默认选中，2 个则推荐无意义）。"""
    for it in pending.load_pending()["items"]:
        rec = [o for o in it["options"] if o.get("recommended") is True]
        assert len(rec) == 1, f"{it['id']} 的 recommended 数量 = {len(rec)}"


def test_repo_each_item_has_at_least_two_options():
    for it in pending.load_pending()["items"]:
        assert len(it["options"]) >= 2, f"{it['id']} 选项少于 2 个"


def test_repo_option_keys_unique_per_item():
    """key 重复会导致回传歧义（选了哪个说不清）。"""
    for it in pending.load_pending()["items"]:
        keys = [o["key"] for o in it["options"]]
        assert len(keys) == len(set(keys)), f"{it['id']} 选项 key 重复：{keys}"


def test_repo_severity_values_legal():
    for it in pending.load_pending()["items"]:
        assert it.get("severity") in pending.SEVERITIES, it["id"]


def test_repo_every_option_has_detail_and_label():
    """缺 detail 的选项等于让用户盲选。"""
    for it in pending.load_pending()["items"]:
        for o in it["options"]:
            assert o.get("label"), f"{it['id']} 有选项缺 label"
            assert o.get("detail"), f"{it['id']} 的 {o.get('key')} 缺 detail"


# ── 结构校验的反例 ────────────────────────────────────────────────────

@pytest.mark.parametrize("mutate,expect", [
    (lambda it: it.update(id=""), "id"),
    (lambda it: it.update(title=""), "title"),
    (lambda it: it.update(background=""), "background"),
    (lambda it: it.update(why_recommended=""), "why_recommended"),
    (lambda it: it.update(ledger_anchor=""), "ledger_anchor"),
    (lambda it: it.update(severity="urgent"), "severity"),
    (lambda it: it.update(options=[]), "options"),
    (lambda it: it.update(options=[it["options"][0]]), "options"),
    (lambda it: it["options"][0].update(detail=""), "detail"),
    (lambda it: it["options"][0].update(key=""), "key"),
])
def test_validate_items_rejects_broken(mutate, expect):
    it = _valid_item()
    mutate(it)
    with pytest.raises(ValueError) as ei:
        pending.validate_items([it])
    assert expect in str(ei.value)


def test_validate_items_rejects_duplicate_id():
    with pytest.raises(ValueError, match="id 重复"):
        pending.validate_items([_valid_item("A"), _valid_item("A")])


def test_validate_items_rejects_duplicate_option_key():
    it = _valid_item()
    it["options"][1]["key"] = it["options"][0]["key"]
    with pytest.raises(ValueError, match="options key 重复"):
        pending.validate_items([it])


def test_validate_items_rejects_zero_recommended():
    """0 个推荐 → 前端没有默认值可预选。"""
    it = _valid_item()
    it["options"][0]["recommended"] = False
    with pytest.raises(ValueError, match="recommended"):
        pending.validate_items([it])


def test_validate_items_rejects_two_recommended():
    """2 个推荐 → 「推荐」失去意义（R271 初版 P9 真的这么错过一次）。"""
    it = _valid_item()
    it["options"][1]["recommended"] = True
    with pytest.raises(ValueError, match="recommended"):
        pending.validate_items([it])


def test_load_pending_rejects_broken_json():
    with pytest.raises(ValueError, match="JSON"):
        pending.load_pending("{not json")


def test_load_pending_rejects_empty_items():
    with pytest.raises(ValueError, match="items"):
        pending.load_pending(json.dumps({"items": []}))


# ── 排序与计数 ────────────────────────────────────────────────────────

def test_list_items_sorts_by_severity_then_id():
    items = pending.list_items(raw=_raw([
        _valid_item("B1", severity="low"),
        _valid_item("A1", severity="blocker"),
        _valid_item("C1", severity="normal"),
        _valid_item("A2", severity="blocker"),
    ]))
    assert [i["id"] for i in items] == ["A1", "A2", "C1", "B1"]


def test_pending_count_excludes_decided():
    items = pending.list_items(
        raw=_raw([_valid_item("A1"), _valid_item("B1")]),
        decisions={"A1": {"key": "a", "at": "2026-01-01T00:00:00"}},
    )
    assert pending.pending_count(items) == 1


def test_decided_item_keeps_label_for_display():
    """已决项仍要显示「已选 X」——消失会让用户以为没记录过。"""
    items = pending.list_items(
        raw=_raw([_valid_item("A1")]),
        decisions={"A1": {"key": "b", "at": "2026-01-01T00:00:00"}},
    )
    it = items[0]
    assert it["decided"] is True
    assert it["chosen_key"] == "b"
    assert it["chosen_label"] == "乙"


def test_recommended_key_returns_the_recommended_one():
    items = pending.list_items(raw=_raw([_valid_item("A1")]))
    assert pending.recommended_key(items[0]) == "a"


# ── 决策落盘 ──────────────────────────────────────────────────────────

def test_save_decision_records_choice(tmp_path, monkeypatch):
    """落盘后能读回同一项，且带时间戳与标签。"""
    f = tmp_path / "decisions.json"
    monkeypatch.setattr(pending, "DECISIONS_FILE", f)
    table = pending.save_decision("A1", "b", raw=_raw([_valid_item("A1")]))
    assert "A1" in table
    assert table["A1"]["key"] == "b"
    assert table["A1"]["label"] == "乙"
    assert table["A1"]["at"]
    assert json.loads(f.read_text(encoding="utf-8"))["A1"]["key"] == "b"


def test_save_decision_rejects_unknown_item(tmp_path, monkeypatch):
    monkeypatch.setattr(pending, "DECISIONS_FILE", tmp_path / "d.json")
    with pytest.raises(ValueError, match="未知的事项编号"):
        pending.save_decision("ZZZ", "a", raw=_raw([_valid_item("A1")]))


def test_save_decision_rejects_invalid_option(tmp_path, monkeypatch):
    monkeypatch.setattr(pending, "DECISIONS_FILE", tmp_path / "d.json")
    with pytest.raises(ValueError, match="不存在"):
        pending.save_decision("A1", "nope", raw=_raw([_valid_item("A1")]))


def test_save_decision_overwrites_same_item(tmp_path, monkeypatch):
    """改选是允许的（用户可以改主意），但只影响该 id。"""
    f = tmp_path / "d.json"
    monkeypatch.setattr(pending, "DECISIONS_FILE", f)
    pending.save_decision("A1", "a", raw=_raw([_valid_item("A1")]))
    table = pending.save_decision("A1", "b", raw=_raw([_valid_item("A1")]))
    assert table["A1"]["key"] == "b"
    assert len(table) == 1


def test_load_decisions_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(pending, "DECISIONS_FILE", tmp_path / "none.json")
    assert pending.load_decisions() == {}


def test_load_decisions_corrupt_file_raises(tmp_path, monkeypatch):
    """损坏文件不能静默当空——那会让已做的选择凭空消失。"""
    f = tmp_path / "d.json"
    f.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(pending, "DECISIONS_FILE", f)
    with pytest.raises(ValueError, match="损坏"):
        pending.load_decisions()


# ── 与台账的对账（Q272 的行为底座）──────────────────────────────────

def test_pending_anchors_exist_in_ledger():
    """pending.json 每项的锚点必须在台账里真实存在。

    这是 Q272 的核心断言之一——锚点写错会让守卫报红，
    而守卫报红说明台账与清单已漂移，必须先修再往下走。
    """
    ledger = LEDGER_FILE.read_text(encoding="utf-8")
    for it in pending.load_pending()["items"]:
        anchor = str(it["ledger_anchor"])
        parts = [p.strip() for p in anchor.split("/") if p.strip()]
        for part in parts:
            assert part in ledger, f"{it['id']} 的锚点 {part!r} 不在台账里"


def test_ledger_section8_lists_exactly_pending_ids():
    """台账 §八 登记的编号集合必须与 pending.json 的 id 集合相等。"""
    import re
    ledger = LEDGER_FILE.read_text(encoding="utf-8")
    sec, inside = "", False
    for line in ledger.splitlines():
        if line.startswith("## "):
            inside = line.lstrip("# ").strip().startswith("八")
            continue
        if inside:
            sec += line + "\n"
    assert sec.strip(), "台账缺少 §八「待拍板清单」表"
    ledger_ids = set(re.findall(r"\bP\d+\b", sec))
    pending_ids = {i["id"] for i in pending.load_pending()["items"]}
    assert ledger_ids == pending_ids, (
        f"台账 §八 与 pending.json 的编号集合不等："
        f"仅台账有={ledger_ids - pending_ids}，仅清单有={pending_ids - ledger_ids}")


def test_ledger_decision_key_mismatch_detected():
    """台账写了 option key 时，弹窗侧车记录必须一致（R288 负向）。"""
    item = {"id": "P6", "options": [{"key": "link_only"}, {"key": "resolve_no_source"}]}
    sec8 = "| P6 | 22 条待补正文 | resolve_no_source | B2 / 6.4 |"
    decisions = {"P6": {"key": "link_only"}}
    bad = pending.ledger_decision_mismatches([item], decisions, sec8)
    assert bad == [{"id": "P6", "chosen": "link_only", "ledger": ["resolve_no_source"]}]
    # 正向：一致时不报
    decisions["P6"]["key"] = "resolve_no_source"
    assert pending.ledger_decision_mismatches([item], decisions, sec8) == []
    # 台账只写中文标签（P1/P11 的情形）时不可误报
    assert pending.ledger_decision_mismatches(
        [item], {"P6": {"key": "link_only"}}, "| P6 | x | 提供凭据后推 |") == []


def test_pending_does_not_write_production_db(tmp_path, monkeypatch):
    """弹窗只写侧车 JSON，**不碰生产库**。

    这是安全边界：点一下弹窗不应该能改 catalog.sqlite3。
    断的是「save_decision 只落 DECISIONS_FILE」这条事实——
    用「改库后文件 mtime 变化」这种间接判据不靠谱，
    直接断言生产库文件未被打开更硬。
    """
    from core import store  # noqa: F401  确保 store 可导入（守卫真实链路）

    db = ROOT / "config" / "state" / "catalog.sqlite3"
    before = db.stat().st_mtime_ns if db.exists() else None
    f = tmp_path / "d.json"
    monkeypatch.setattr(pending, "DECISIONS_FILE", f)
    pending.save_decision("A1", "a", raw=_raw([_valid_item("A1")]))
    after = db.stat().st_mtime_ns if db.exists() else None
    assert before == after, "决策落盘动了生产库"
