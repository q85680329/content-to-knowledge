"""R283：扫码登录令牌与状态机回归（含负向测试，不联网、不真登录）。"""
from __future__ import annotations

import io
import json
import sys
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import core.qr_login as qr  # noqa: E402


def test_bili_start_uses_venv_subprocess(monkeypatch):
    """控制台解释器没有 qrcode；必须走 venv 子进程生成 PNG。"""
    monkeypatch.setattr(qr, "_bili_api", lambda url: {
        "data": {"url": "https://example/qr", "qrcode_key": "k"}})

    class _P:
        returncode = 0
        stdout = b"\x89PNG\r\n\x1a\nfake"

    seen = []
    monkeypatch.setattr(qr.subprocess, "run", lambda *a, **k: seen.append((a, k)) or _P())
    out = qr.bili_start()
    assert out["expires_in"] == qr.TTL
    assert str(qr.VENV_PY) in seen[0][0][0]
    sess = qr.get(out["token"], "bili")
    assert sess.png.startswith(b"\x89PNG")


def test_bili_start_rejects_bad_png(monkeypatch):
    """子进程没吐 PNG 必须报错，不能返回一个坏二维码给页面。"""
    monkeypatch.setattr(qr, "_bili_api", lambda url: {
        "data": {"url": "https://example/qr", "qrcode_key": "k"}})

    class _P:
        returncode = 0
        stdout = b"not a png"

    monkeypatch.setattr(qr.subprocess, "run", lambda *a, **k: _P())
    try:
        qr.bili_start()
    except RuntimeError:
        pass
    else:
        raise AssertionError("坏 PNG 应报错")


def test_token_is_platform_scoped_and_expiring():
    token, sess = qr._new("bili")
    assert qr.get(token, "bili") is sess
    assert qr.get(token, "douyin") is None
    sess.created -= qr.TTL + 1
    assert qr.get(token, "bili") is None


def test_bili_poll_waiting_does_not_save(monkeypatch):
    sess = qr._Session(platform="bili")
    sess.qr_key = "k"
    monkeypatch.setitem(qr._SESSIONS, "t1", sess)

    class _Resp:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"data":{"code":86039}}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp())
    import bilibili_import as bi
    monkeypatch.setattr(
        bi, "save_credential",
        lambda v: (_ for _ in ()).throw(AssertionError("未扫码不应保存凭证")))
    out = qr.bili_poll("t1")
    assert out["status"] == "waiting"


def test_bili_poll_success_saves_without_leaking(monkeypatch):
    sess = qr._Session(platform="bili")
    sess.qr_key = "k"
    monkeypatch.setitem(qr._SESSIONS, "t2", sess)

    class _Resp:
        headers = {"Set-Cookie": "SESSDATA=secret_value; Path=/"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"data":{"code":0}}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp())
    saved = []
    import bilibili_import as bi
    monkeypatch.setattr(bi, "save_credential", saved.append)
    out = qr.bili_poll("t2")
    assert out["status"] == "success"
    assert saved == ["secret_value"]
    assert "secret_value" not in str(out)


def test_douyin_poll_without_token_expires():
    assert qr.douyin_poll("")["status"] == "expired"


def test_douyin_inline_start_consumes_qr_and_success(monkeypatch):
    """页面内二维码：子进程事件必须转成 PNG 与成功态，不泄漏 Cookie。"""
    lines = "\n".join([
        json.dumps({"type": "qr", "data": "aGVsbG8="}),
        json.dumps({"type": "status", "detail": "二维码已生成，请用抖音 App 扫码"}),
        json.dumps({"type": "success", "detail": "登录成功"}),
        "",
    ])

    class _Proc:
        def __init__(self):
            self.stdout = io.StringIO(lines)
            self.terminated = False

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def terminate(self):
            self.terminated = True

    proc = _Proc()
    monkeypatch.setattr(qr.subprocess, "Popen", lambda *a, **k: proc)
    captured = {}

    class _Thread:
        def __init__(self, target, args=(), **k):
            captured["target"], captured["args"] = target, args

        def start(self):
            pass

    monkeypatch.setattr(qr.threading, "Thread", _Thread)
    out = qr.douyin_inline_start()
    assert out["mode"] == "inline"
    captured["target"](*captured["args"])

    sess = qr.get(out["token"], "douyin")
    assert sess.png == b"hello"
    assert sess.status == "success"
    assert "secret" not in str(qr.douyin_poll(out["token"]))


def test_douyin_inline_rejects_bad_base64(monkeypatch):
    """坏图不能当二维码发给页面。"""
    sess = qr._Session(platform="douyin")
    proc = types.SimpleNamespace(
        stdout=io.StringIO('{"type":"qr","data":"!!!"}\n'),
        wait=lambda **k: 0,
    )
    qr._watch_douyin_worker(proc, sess)
    assert sess.png == b""
    assert sess.status == "failed"


def test_cancel_douyin_terminates_worker(monkeypatch):
    sess = qr._Session(platform="douyin")
    sess.mode = "inline"
    proc = types.SimpleNamespace(
        pid=99999,
        poll=lambda: None, terminate=lambda: setattr(proc, "terminated", True))
    proc.terminated = False
    sess.proc = proc
    monkeypatch.setitem(qr._SESSIONS, "cancel-me", sess)
    seen = []
    monkeypatch.setattr(
        qr.subprocess, "run",
        lambda *a, **k: seen.append(a) or types.SimpleNamespace(returncode=0))
    out = qr.cancel_douyin("cancel-me")
    assert out["ok"] is True
    assert seen and "taskkill" in seen[0][0]
    assert "/T" in seen[0][0]
    assert sess.status == "failed"
    assert qr.cancel_douyin("not-exist")["ok"] is False


def test_worker_and_console_wire_up():
    """静态核对子进程取图顺序与控制台 platform/mode 接线。"""
    worker = (ROOT / "scripts" / "douyin_qr_worker.py").read_text(encoding="utf-8")
    assert 'img[src^="data:image"]' in worker
    assert "el.screenshot(timeout=5000)" in worker
    assert "profile_lock(args.collection_profile" in worker
    assert "add_cookies(cookies)" in worker
    # 负向：不能把 Cookie 值写进 stdout 事件
    assert '"cookie":' not in worker

    server = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert 'q.get("platform")' in server
    assert 'mode == "inline"' in server
    assert 'path == "/api/login/cancel"' in server
