"""R281：待归类看板 uid 映射与批量处置回归。

负向测试必须覆盖「判不出领域不硬塞」「uid 不存在不写库」「非法 action 报错」——
这三件事正是旧版按钮全失效、且可能误伤库的根因。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


def test_unclassified_page_exposes_uid(tmp_path, monkeypatch):
    """frontmatter 的 uid 必须出现在 API 行里，否则对照/批量必然失败。"""
    note = tmp_path / "10-知识库" / "02-待判断" / "待归类" / "sample.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        '---\ntitle: "样本"\nno: "21-0001"\n'
        'uid: "douyin:123"\nsource: "https://x"\nauthor: "甲"\n---\n正文',
        encoding="utf-8",
    )
    monkeypatch.setattr(cs, "_vault_root", lambda: tmp_path)
    page = cs.unclassified_page()
    assert page["total"] == 1
    assert page["rows"][0]["uid"] == "douyin:123"
    assert page["rows"][0]["no"] == "21-0001"


def test_unclassified_decide_rejects_bad_action():
    with pytest.raises(cs.BadRequest):
        cs.unclassified_decide(["douyin:1"], "drop")


def test_unclassified_decide_skips_missing_uid(monkeypatch):
    """库里没有的 uid 只能跳过，绝不能触发备份或写入。"""
    class _Conn:
        def execute(self, *a, **k):
            return _Empty()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Empty:
        def fetchone(self):
            return None

    monkeypatch.setattr(cs, "MAX_QUALITY_BATCH", 20)
    import core.store as st
    monkeypatch.setattr(st, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(
        "apply_decisions.backup_all",
        lambda: pytest.fail("uid 不存在时不应备份/写入"),
    )
    out = cs.unclassified_decide("douyin:missing".split(), "exclude")
    assert out["ok"] is False
    assert out["changed"] == 0
    assert out["skipped"] == ["douyin:missing"]


def test_unclassified_decide_skips_unjudgeable(monkeypatch):
    """规则重判判不出领域必须跳过，不能硬塞一个领域。"""
    class _Row:
        def __getitem__(self, key):
            return "无领域标题"

    class _Conn:
        def execute(self, *a, **k):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Cursor:
        def fetchone(self):
            return _Row()

    monkeypatch.setattr(cs, "MAX_QUALITY_BATCH", 20)
    import core.store as st
    monkeypatch.setattr(st, "connect", lambda *a, **k: _Conn())
    import plan_structure as ps
    monkeypatch.setattr(
        ps, "classify_item_with_fallback", lambda *a, **k: {"domains": []})
    monkeypatch.setattr(
        "apply_decisions.backup_all",
        lambda: pytest.fail("判不出领域时不应备份/写入"),
    )
    out = cs.unclassified_decide(["douyin:1"], "reclassify")
    assert out["ok"] is False
    assert out["skipped"] == ["douyin:1"]


def test_unclassified_decide_applies_only_current_batch(monkeypatch):
    """写入必须走 A18 两阶段，且只应用本批，不带上别人的待应用裁定。"""
    wrote = []
    applied = []

    class _Row(dict):
        pass

    class _Conn:
        def execute(self, *a, **k):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Cursor:
        def fetchone(self):
            return _Row(title="AI 效率工具")

    monkeypatch.setattr(cs, "MAX_QUALITY_BATCH", 20)
    import core.store as st
    monkeypatch.setattr(st, "connect", lambda *a, **k: _Conn())
    import review_console as rc
    monkeypatch.setattr(
        rc, "post_decision",
        lambda conn, payload: wrote.append(payload) or {"ok": True})
    import apply_decisions as ad
    monkeypatch.setattr(
        ad, "pending",
        lambda conn: [
            _Row(id=1, uid="douyin:1", field="domain", new_value="ai",
                 note="", applied=0),
            _Row(id=2, uid="other:pending", field="domain", new_value="music",
                 note="", applied=0),
        ])
    monkeypatch.setattr(ad, "collapse", lambda rows: {
        (r["uid"], r["field"]): r for r in rows})
    monkeypatch.setattr(ad, "validate", lambda conn, chosen: [])
    monkeypatch.setattr(ad, "backup_all", lambda: [Path("/tmp/fake-backup.sqlite3")])
    monkeypatch.setattr(
        ad, "apply_batch",
        lambda conn, chosen: applied.append(chosen) or {"keep": 0, "domain": 1})
    monkeypatch.setattr(cs, "invalidate_caches", lambda: None)

    out = cs.unclassified_decide(["douyin:1"], "recategorize", "ai")
    assert out["ok"] is True and out["changed"] == 1
    assert wrote[0]["action"] == "recategorize"
    assert list(applied[0]) == [("douyin:1", "domain")]
