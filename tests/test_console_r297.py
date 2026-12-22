"""R297：代码评审整改的回归测试。

① H5：vault 索引缓存并发只扫一次（详见 test_console_r295.py 末尾）。
② S6：每个 HTTP 请求一个 rid，贯穿 console.log 与派生日志。
③ S5：console 热路径的 DB 入口收窄（见下方守卫）。
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


# ── S6：请求 trace id ─────────────────────────────────────────────────

def test_rid_appears_in_log_when_set(monkeypatch, tmp_path):
    """有请求上下文时，log() 行内必须带 [rid=xxx]，且紧跟时间戳。"""
    monkeypatch.setattr(cs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cs._req_ctx, "rid", "abc12345", raising=False)
    cs.log("hello")
    line = (tmp_path / "console.log").read_text(encoding="utf-8").strip()
    assert "[rid=abc12345] hello" in line, line
    assert line.startswith("["), "rid 必须放在时间戳之后，不破坏 alerts() 行首正则"


def test_no_rid_outside_request(monkeypatch, tmp_path):
    """非请求线程不能带 rid（守护后台任务写日志不应被误认为某请求）。"""
    monkeypatch.setattr(cs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(cs._req_ctx, "rid", "", raising=False)
    cs.log("background")
    line = (tmp_path / "console.log").read_text(encoding="utf-8").strip()
    assert "rid=" not in line, line


def test_rid_header_helper(monkeypatch):
    monkeypatch.setattr(cs._req_ctx, "rid", "deadbeef", raising=False)
    assert cs.rid_header() == "[rid=deadbeef] "
    monkeypatch.setattr(cs._req_ctx, "rid", "", raising=False)
    assert cs.rid_header() == ""


def test_handler_generates_and_clears_rid(monkeypatch):
    """handle_one_request 必须生成 rid，且 finally 清理（keep-alive 不串号）。"""
    from http.server import BaseHTTPRequestHandler

    seen: list[str] = []

    def fake_super(self):
        seen.append(cs.current_rid())

    monkeypatch.setattr(BaseHTTPRequestHandler, "handle_one_request", fake_super)
    h = cs.Handler.__new__(cs.Handler)
    h.handle_one_request()
    h.handle_one_request()

    assert len(seen) == 2
    assert all(len(x) == 8 for x in seen), seen
    assert seen[0] != seen[1], "两个请求 rid 不能相同"
    assert cs.current_rid() == "", "请求结束后必须清空 rid"


def test_derived_logs_carry_rid(monkeypatch, tmp_path):
    """派生日志（console-spawn/bili/backup/selfcheck）首行必须带 rid。"""
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    for name in ("console-spawn.log", "console-bili.log",
                 "console-backup.log", "console-selfcheck.log"):
        assert name in src
    # run_action spawn/bili/backup/selfcheck 4 处 + ima_reconcile 1 处，共 5 处
    assert src.count('out.write(rid_header()') == 2
    assert src.count('blog.write(rid_header()') == 2
    assert src.count('slog.write(rid_header()') == 1


# ── S5：console 热路径 DB 入口收窄 ────────────────────────────────────

def test_console_no_direct_db_connect():
    """console 热路径不得再裸连主库（Ledger 独立库 / CLI args.db 除外）。"""
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert "sqlite3.connect(DB, timeout=10)" not in src, "仍有 10 秒裸连主库"
    # 写路径必须走 store.connect；只读统一 _ro_conn
    assert "with store.connect(Path(DB)) as conn:" in src


def test_ro_conn_is_only_main_db_reader():
    """主库只读连接只允许 _ro_conn 一处构造（防再散落）。"""
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    hits = [ln for ln in src.splitlines()
            if 'sqlite3.connect(f"file:' in ln and "DB)" in ln
            and "?mode=ro" in ln]
    assert len(hits) == 1, f"主库只读连接散落到 {len(hits)} 处: {hits}"
