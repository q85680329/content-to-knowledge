"""R289：待拍板「选择」必须有真实的执行出口，而不是只记一笔。

负向测试重点：未保存、未确认、选错 key、执行器异常都不能报成功；
正向测试确认执行结果会落盘，用户能看到「到底跑了没有」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import pending, pending_exec as pe  # noqa: E402


def test_repo_decided_options_have_whitelisted_executor():
    """当前四项已拍板选项必须挂上白名单执行器，否则页面只会假装能执行。"""
    data = pending.load_pending()
    got = {}
    for it in data["items"]:
        for opt in it.get("options", []):
            if opt.get("execute"):
                got[(it["id"], opt["key"])] = opt["execute"]
    assert got == {
        ("P1", "provide_credential"): "gitee_push_readiness",
        ("P6", "resolve_no_source"): "archive_p6_evidence",
        ("P10", "signal_prefilter_readonly"): "run_signal_probe",
        ("P11", "use_baidu"): "verify_baidu_channel",
    }
    assert all(name in pe.EXECUTORS for name in got.values())


def test_executor_for_rejects_unknown_name():
    opts = [{"key": "a", "execute": "not_registered"}, {"key": "b"}]
    assert pe.executor_for("X", "a", opts) == ""
    assert pe.executor_for("X", "b", opts) == ""
    assert pe.executor_for("X", "nope", opts) == ""


def test_execute_unsaved_or_unconfirmed_or_stale_never_runs(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(pe, "LOG", tmp_path / "exec.json")
    monkeypatch.setattr(pe, "EXECUTORS", {
        "fake": lambda: calls.append(1) or {"ok": True, "message": "ran"}})
    monkeypatch.setattr(pending, "load_decisions", lambda: {})

    r = pe.execute("P6", "resolve_no_source", True)
    assert r["ok"] is False and "尚未保存" in r["message"]

    monkeypatch.setattr(pending, "load_decisions",
                        lambda: {"P6": {"key": "resolve_no_source"}})
    r = pe.execute("P6", "resolve_no_source", False)
    assert r["ok"] is False and "确认" in r["message"]

    r = pe.execute("P6", "link_only", True)
    assert r["ok"] is False and "不一致" in r["message"]

    assert calls == []


def test_execute_dispatches_and_appends_record(monkeypatch, tmp_path):
    log = tmp_path / "exec.json"
    monkeypatch.setattr(pe, "LOG", log)
    monkeypatch.setattr(pending, "load_decisions",
                        lambda: {"P6": {"key": "resolve_no_source"}})
    seen = []

    def fake():
        seen.append(1)
        return {"ok": True, "message": "done", "artifacts": ["output/x.md"]}

    monkeypatch.setattr(pe, "EXECUTORS", {"archive_p6_evidence": fake})
    r = pe.execute("P6", "resolve_no_source", True)
    assert r["ok"] is True and seen == [1]
    rows = json.loads(log.read_text(encoding="utf-8"))
    assert rows[0]["id"] == "P6" and rows[0]["executor"] == "archive_p6_evidence"
    assert rows[0]["artifacts"] == ["output/x.md"]


def test_executor_exception_is_recorded_as_failure(monkeypatch, tmp_path):
    log = tmp_path / "exec.json"
    monkeypatch.setattr(pe, "LOG", log)
    monkeypatch.setattr(pending, "load_decisions",
                        lambda: {"P6": {"key": "resolve_no_source"}})

    def boom():
        raise RuntimeError("kaboom")

    monkeypatch.setattr(pe, "EXECUTORS", {"archive_p6_evidence": boom})
    r = pe.execute("P6", "resolve_no_source", True)
    assert r["ok"] is False and "RuntimeError" in r["message"]
    assert json.loads(log.read_text(encoding="utf-8"))[0]["ok"] is False


def test_manual_only_option_never_claims_execution(monkeypatch, tmp_path):
    monkeypatch.setattr(pe, "LOG", tmp_path / "exec.json")
    monkeypatch.setattr(pending, "load_decisions",
                        lambda: {"P1": {"key": "keep_local"}})
    r = pe.execute("P1", "keep_local", True)
    assert r["ok"] is False and "人工" in r["message"]


def test_console_wires_execute_button_without_db_claim():
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    server = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert 'path == "/api/pending/execute"' in server
    assert 'path == "/api/pending/executions"' in server
    assert "confirmed=bool(body.get(\"confirm\"))" in server
    assert ".pd-exec" in panel
    assert "chosen.execute" in panel
    assert "askDialog('执行所选决策'" in panel
    assert "loadPendingExecLog()" in panel
    assert "不改生产库" in panel
    # 负向：旧文案「只记录不执行」必须消失，否则用户仍会以为按钮是摆设
    assert "弹窗只**记录**选择，不执行动作" not in panel
