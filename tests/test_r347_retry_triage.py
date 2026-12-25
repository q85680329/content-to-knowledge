# -*- coding: utf-8 -*-
"""R347：开机采集瞬态退避 + 只读死信分流守卫（含负向注入）。

公开依据：AWS Durable Execution SDK《Retry Strategies》（有限次数指数退避 +
jitter、区分可重试错误）、AWS SQS《Dead letter queues》maxReceiveCount、
RFC 9110 §9.2.2（GET 幂等、POST 不自动重试）；Q50 core.failure_class 单一判据。
"""
from __future__ import annotations

import io
import random
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import obsync_manual_pull as omp  # noqa: E402
import startup_collect_all as sca  # noqa: E402
import triage_dead_queues as tdq  # noqa: E402
from core.failure_class import classify_failure  # noqa: E402


class _Resp:
    def __init__(self, payload: dict):
        import json
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_api_retries_get_timeout_with_backoff(monkeypatch):
    calls = []
    sleeps = []

    def _urlopen(req, timeout=30):
        calls.append((req.get_method(), req.full_url))
        if len(calls) < 3:
            raise TimeoutError("The read operation timed out")
        return _Resp({"articles": []})

    monkeypatch.setattr(omp.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(omp.time, "sleep", lambda s: sleeps.append(s))
    resp = omp.api("/v2/sync/articles", "tok", rng=random.Random(42))
    assert resp == {"articles": []}
    assert len(calls) == 3 and all(m == "GET" for m, _ in calls)
    assert len(sleeps) == 2
    # 等抖动：第 1 次 ceiling=1.5 → [0.75, 1.5]；第 2 次 ceiling=3.0 → [1.5, 3.0]
    assert 0.75 <= sleeps[0] <= 1.5
    assert 1.5 <= sleeps[1] <= 3.0
    assert sleeps[1] > sleeps[0]
    assert max(sleeps) <= omp.API_CAP_SEC


def test_api_never_retries_4xx_or_post(monkeypatch):
    calls = []
    sleeps = []

    def _fail(req, timeout=30):
        calls.append(req.get_method())
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO())

    monkeypatch.setattr(omp.urllib.request, "urlopen", _fail)
    monkeypatch.setattr(omp.time, "sleep", lambda s: sleeps.append(s))
    with pytest.raises(urllib.error.HTTPError):
        omp.api("/v2/sync/articles", "bad", rng=random.Random(42))
    assert calls == ["GET"] and not sleeps, "4xx 认证错误不得重试"
    with pytest.raises(urllib.error.HTTPError):
        omp.api("/v2/sync/articles/1/ack", "tok", method="POST", body={},
                rng=random.Random(42))
    assert calls == ["GET", "POST"] and not sleeps, "POST ack 非幂等不得自动重试"


def test_api_retries_503_get_only(monkeypatch):
    calls = []

    def _flaky(req, timeout=30):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO())
        return _Resp({"ok": True})

    monkeypatch.setattr(omp.urllib.request, "urlopen", _flaky)
    monkeypatch.setattr(omp.time, "sleep", lambda s: None)
    assert omp.api("/v2/sync/articles", "tok", rng=random.Random(42)) == {"ok": True}
    assert len(calls) == 2


def test_step_retry_only_for_transient_network_on_cloud_sources():
    timeout = "TimeoutError: The read operation timed out"
    assert sca.is_retryable_step("obsync", 1, timeout)
    assert sca.is_retryable_step("bili", 1, timeout)
    # 登录失效 / 整体超时 / 终态 / 内容质量 / 其它步骤全部不重试
    assert not sca.is_retryable_step("bili", 1, "RuntimeError: 二维码已失效，请重新扫码")
    assert not sca.is_retryable_step("douyin", 1, "ValueError: login is required")
    assert not sca.is_retryable_step("obsync", 124, f"超时（>10 分钟）")
    assert not sca.is_retryable_step("obsync", 1, "ValueError: 视频文件不存在")
    assert not sca.is_retryable_step("obsync", 0, timeout)
    assert not sca.is_retryable_step("local", 3, timeout)
    assert not sca.is_retryable_step("douyin", 1, timeout)
    assert not sca.is_retryable_step("daemon", 1, timeout)


def test_run_step_recovers_after_transient_timeout(monkeypatch):
    calls = []
    sleeps = []

    def _fake_run(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            return type("P", (), {"returncode": 1,
                                  "stdout": "Traceback ... TimeoutError: The read operation timed out",
                                  "stderr": ""})()
        return type("P", (), {"returncode": 0, "stdout": "云端待同步: 3 篇", "stderr": ""})()

    monkeypatch.setattr(sca.subprocess, "run", _fake_run)
    monkeypatch.setattr(sca.time, "sleep", lambda s: sleeps.append(s))
    step = ("obsync", "公众号文章（Obsync 云端队列）", "obsync_manual_pull.py", [], 600)
    res = sca.run_step(step, rng=random.Random(42))
    assert res["rc"] == 0 and res["retries"] == 1
    assert len(calls) == 2 and len(sleeps) == 1
    assert "云端待同步" in res["tail"]
    report = sca.write_report([res])
    assert "含 1 次退避重试" in report.read_text(encoding="utf-8")


def test_run_step_does_not_retry_terminal_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(sca.subprocess, "run", lambda cmd, **kw: (
        calls.append(1) or type("P", (), {"returncode": 3,
                                          "stdout": "ValueError: 视频文件不存在",
                                          "stderr": ""})()))
    monkeypatch.setattr(sca.time, "sleep", lambda s: pytest.fail("终态不得触发退避"))
    step = ("local", "本地目录", "collect_inputs.py", ["--apply"], 2400)
    res = sca.run_step(step)
    assert res["rc"] == 3 and res["retries"] == 0 and len(calls) == 1


def test_body_quality_not_misclassified_as_429_throttle():
    """负向注入：「提升不足（现 429 字）」是正文质量，不是 HTTP 429 限流。"""
    assert classify_failure("提升不足（现 429 字）") == "unknown"
    assert classify_failure("ValueError: 未取到有效正文（仅 0 字）") == "unknown"
    assert classify_failure("HTTPError: 429 Too Many Requests") == "throttled"
    assert classify_failure("取地址失败（风控限流或接口异常，可重试）") == "throttled"


def test_triage_readonly_and_groups_correctly(tmp_path):
    db = tmp_path / "cat.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("create table items (uid text primary key, title text)")
    conn.execute("create table body_retry_queue (uid text primary key, url text, "
                 "attempts int, last_error text, status text, updated_at text)")
    conn.execute("create table transcripts (uid text primary key, attempts int, "
                 "error text, status text, created_at text, platform text)")
    conn.executemany("insert into items values (?,?)", [
        ("wx:1", "文章一"), ("wx:2", "图片收藏"),
        ("dy:1", "视频一"), ("dy:2", "视频二"),
    ])
    conn.execute("insert into body_retry_queue values "
                 "('wx:1','https://mp.weixin.qq.com/s/a',8,'提升不足（现 429 字）','dead','2026-12-24')")
    conn.execute("insert into body_retry_queue values "
                 "('wx:2','https://mp.weixin.qq.com/s?t=pages/image_detail',8,'未取到正文','dead','2026-12-24')")
    conn.execute("insert into transcripts values "
                 "('dy:1',3,'取地址失败（风控限流或接口异常，可重试）','failed','2026-12-16','douyin')")
    conn.execute("insert into transcripts values "
                 "('dy:2',3,'下载失败（含补取重试，可重试）','failed','2026-12-06','douyin')")
    conn.commit()
    groups = tdq.triage(conn)
    conn.close()
    assert [x["uid"] for x in groups["throttled"]] == ["dy:1"]
    assert [x["uid"] for x in groups["transient"]] == ["dy:2"]
    assert [x["uid"] for x in groups["unknown"]] == ["wx:1"]
    assert [x["uid"] for x in groups["terminal"]] == ["wx:2"]
    text = tdq.render(groups)
    assert "共 4 条" in text and "正文质量/未知" in text and "OCR/UI 兜底" in text
    # 只读连接对写操作的拒绝是硬护栏
    ro = tdq.open_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("delete from items")
    finally:
        ro.close()
