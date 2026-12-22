#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R277 账号状态探针回归：控制台只读展示，不触碰凭证。"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "account_status_impl", ROOT / "core" / "account_status.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def test_parse_douyin_status_ok():
    assert mod.parse_douyin_status('{"status": "authenticated"}')[0] == "ok"


def test_parse_douyin_status_invalid():
    assert mod.parse_douyin_status('{"status": "login_required"}')[0] == "invalid"
    assert mod.parse_douyin_status('{"status": "logged_out"}')[0] == "invalid"


def test_parse_douyin_status_unknown_is_not_ok():
    """负向测试：探测失败/无 status 字段不能悄悄当成正常。"""
    assert mod.parse_douyin_status("browser status check failed")[0] == "unknown"
    assert mod.parse_douyin_status("no status here")[0] == "unknown"
    assert mod.parse_douyin_status("")[0] == "unknown"


def test_parse_bili_nav_requires_credential_and_login():
    nav = {"data": {"isLogin": True, "mid": 123}}
    assert mod.parse_bili_nav(nav, False)[0] == "invalid"
    assert mod.parse_bili_nav(nav, True)[0] == "ok"
    assert mod.parse_bili_nav({"data": {"isLogin": False, "mid": 0}}, True)[0] == "invalid"
    assert mod.parse_bili_nav({}, True)[0] == "invalid"


def test_recent_alerts_only_login_markers(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "LOG_DIR", tmp_path)
    (tmp_path / "startup_collect.log").write_text(
        "[2026-12-21 17:00:00] 开始 抖音收藏\n"
        "[2026-12-21 17:00:03] 登录失效，请重新登录\n",
        encoding="utf-8")
    rows = mod.recent_alerts()
    assert len(rows) == 1
    assert "登录失效" in rows[0]["text"]
    assert rows[0]["source"] == "startup_collect.log"


def test_snapshot_reuses_fresh_cache(tmp_path, monkeypatch):
    cache = tmp_path / "account-status.json"
    payload = {"cached_at": time.time(), "checked_at": "2026-12-21T17:00:00+08:00",
               "accounts": {"douyin": {"status": "ok"}}}
    cache.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(mod, "CACHE", cache)

    def boom(*args, **kwargs):
        raise AssertionError("fresh cache must not trigger probe")

    monkeypatch.setattr(mod, "probe_douyin", boom)
    monkeypatch.setattr(mod, "probe_bili", boom)
    assert mod.snapshot()["accounts"]["douyin"]["status"] == "ok"


def test_snapshot_force_bypasses_cache(tmp_path, monkeypatch):
    cache = tmp_path / "account-status.json"
    cache.write_text(json.dumps({"cached_at": time.time(),
                                 "accounts": {"douyin": {"status": "invalid"}}}),
                     encoding="utf-8")
    monkeypatch.setattr(mod, "CACHE", cache)
    monkeypatch.setattr(mod, "probe_douyin", lambda: {
        "key": "douyin", "status": "ok", "checked_at": "now"})
    monkeypatch.setattr(mod, "probe_bili", lambda: {
        "key": "bili", "status": "ok", "checked_at": "now"})
    out = mod.snapshot(force=True)
    assert out["accounts"]["douyin"]["status"] == "ok"
    assert out["accounts"]["bili"]["status"] == "ok"


def test_console_route_and_panel_wired():
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert 'path == "/api/accounts"' in src
    assert "_accounts.snapshot(force=force)" in src
    html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert 'id="acctMini"' in html
    assert 'id="accountBox"' in html
    assert "loadAccounts(false)" in html
