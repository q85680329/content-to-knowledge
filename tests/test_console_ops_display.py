"""R281：运维页任务枚举与告警去噪回归（含负向测试）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


def test_list_project_tasks_parses_douyin_tasks(monkeypatch):
    """GBK 输出里只留 DouyinKB*，旧的硬编码清单不能复活。"""
    raw = ("\r\n任务名: \\DouyinKB_Console\r\n"
           "TaskName: \\DouyinKB_StartupCollect\r\n"
           "TaskName: \\DouyinKB_PipelineDaemon\r\n"
           "TaskName: \\OtherTask\r\n").encode("gbk")

    class _R:
        stdout = raw

    monkeypatch.setattr(cs.proc_flags, "run", lambda *a, **k: _R())
    got = cs._list_project_tasks()
    assert got == ["DouyinKB_Console", "DouyinKB_PipelineDaemon",
                   "DouyinKB_StartupCollect"]


def test_list_project_tasks_failure_returns_empty(monkeypatch):
    """枚举失败宁可空，也不能回退到过期的写死清单。"""
    def boom(*a, **k):
        raise OSError("schtasks missing")

    monkeypatch.setattr(cs.proc_flags, "run", boom)
    assert cs._list_project_tasks() == []


def test_alerts_drops_untimed_history(monkeypatch, tmp_path):
    """无时间戳的历史误报不进角标；有时间戳的真告警必须保留。"""
    log = tmp_path / "pipeline.log"
    log.write_text(
        "[2026-12-21 17:30:00] ERROR: 真告警保留\n"
        "✗ Q152 告警页白话化：Traceback/ERROR 标题文字\n"
        "Traceback (most recent call last):\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cs, "LOG_DIR", tmp_path)
    rows = cs.alerts(limit=20)
    assert len(rows) == 1
    assert "真告警保留" in rows[0]["message"]
    assert rows[0]["time_unknown"] is False
