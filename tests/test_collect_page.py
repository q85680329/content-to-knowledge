"""R282：采集总览接口回归（含无报告/无标记的负向场景）。"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


def test_collect_page_empty_state(monkeypatch, tmp_path):
    """没有任何标记/报告时必须返回空态，不能编造时间。"""
    db = tmp_path / "catalog.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("create table items (uid text primary key)")
    conn.execute("create table topic_entries (uid text)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cs, "ROOT", tmp_path)
    monkeypatch.setattr(cs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cs, "DB", db)
    out = cs.collect_page()
    assert out["reports"] == []
    assert all(s["ok"] is False and s["last"] == "" for s in out["sources"])
    assert out["unassigned"] == 0


def test_console_origin_guard_strict_port():
    """预览面板常见 localhost 无端口；旧判据会放行并让 /api/* 打错入口。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    block = panel.split("const BAD_ORIGIN", 1)[1].split("if (BAD_ORIGIN)", 1)[0]
    assert "location.protocol !== 'http:'" in block
    assert "location.port !== '18888'" in block
    # 负向：旧写法必须消失，否则仍会误放行
    assert "(location.port && location.port !== '18888')" not in block


def test_console_opaque_origin_guard():
    """sandbox iframe 的 location 看着正确，但 origin=null，必须拦下。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    block = panel.split("const OPAQUE_ORIGIN", 1)[1].split("/* ── 工具", 1)[0]
    assert "window.origin === 'null'" in block
    assert "window.top.location.replace(target)" in block
    assert "window.open(target, '_blank', 'noopener')" in block
    assert "沙箱 iframe 的 origin 为 null" in block
    # 负向：旧写法只判 location，在预览面板会放行并让 /api/* 被 CORS 拒绝
    legacy = block.replace("window.origin === 'null'", "false")
    assert "false || window.origin === ''" in legacy
    assert "window.origin === 'null'" not in legacy


def test_collect_page_report_failed_count(monkeypatch, tmp_path):
    """开机报告的失败步数从 ✓/✗ 标题算，不猜。"""
    db = tmp_path / "catalog.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("create table items (uid text primary key)")
    conn.execute("create table topic_entries (uid text)")
    conn.execute("insert into items values ('a')")
    conn.commit()
    conn.close()
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "output" / "开机采集报告-20261221-1700.md").write_text(
        "# 开机采集报告\n## ✓ 抖音\n## ✗ B站\n", encoding="utf-8")
    monkeypatch.setattr(cs, "ROOT", tmp_path)
    monkeypatch.setattr(cs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cs, "DB", db)
    out = cs.collect_page()
    assert len(out["reports"]) == 1
    assert out["reports"][0]["failed"] == 1
    assert out["unassigned"] == 1
