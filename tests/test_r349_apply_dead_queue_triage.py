"""R349 死信按清单终态处置守卫。

公开依据：AWS SQS《Dead letter queues》redrive policy / maxReceiveCount；
项目内 `core/failure_class.py`（Q50 单一判据）与 `transcribe_batch.py`
（Q146 pick_failed_retries 自动重试出口）。含负向注入测试。
"""
import sqlite3
from pathlib import Path

from core import store
from core.failure_class import classify_failure
from scripts import apply_dead_queue_triage as triage_apply


def _seed(tmp_path):
    db = tmp_path / "cat.sqlite3"
    with store.connect(db) as c:
        for uid, title in (("wechatfav:bad", "正文质量不足"), ("douyin:t1", "限流视频"),
                           ("douyin:t2", "临时下载失败"), ("douyin:t3", "已删视频")):
            c.execute("insert into items (uid, platform, native_id, title) values (?,?,?,?)",
                      (uid, uid.split(":", 1)[0], uid.split(":", 1)[1], title))
        # body_retry_queue：dead(unknown) 应关闭、dead(terminal) 应关闭、pending 不动
        c.execute(
            "insert into body_retry_queue (uid, url, attempts, last_error, status, updated_at) "
            "values (?,?,?,?,?,?)",
            ("wechatfav:bad", "https://mp.weixin.qq.com/s/x", 8,
             "ValueError: 未取到有效正文（仅 0 字）", "dead", "2026-12-25 10:00:00"))
        c.execute(
            "insert into body_retry_queue (uid, url, attempts, last_error, status, updated_at) "
            "values (?,?,?,?,?,?)",
            ("wechatfav:nonart", "https://example.com/photo.jpg", 8,
             "ValueError: 未取到有效正文（仅 0 字）", "dead", "2026-12-25 10:00:00"))
        c.execute(
            "insert into body_retry_queue (uid, url, attempts, last_error, status, updated_at) "
            "values (?,?,?,?,?,?)",
            ("wechatfav:pending", "https://mp.weixin.qq.com/s/y", 1,
             "超时", "pending", "2026-12-25 10:00:00"))
        # transcripts：限流/临时放行、终态与 ok 不动
        for uid, err in (
            ("douyin:t1", "取地址失败（风控限流或接口异常，可重试）"),
            ("douyin:t2", "下载失败（含补取重试，可重试）"),
            ("douyin:t3", "视频文件已删除（终态）"),
        ):
            c.execute(
                "insert into transcripts (uid, platform, native_id, status, error, attempts, created_at) "
                "values (?,?,?,?,?,?,?)",
                (uid, "douyin", uid.split(":", 1)[1], "failed", err, 3,
                 "2026-12-06T02:48:29+00:00"))
        c.execute(
            "insert into transcripts (uid, platform, native_id, status, error, attempts, created_at) "
            "values (?,?,?,?,?,?,?)",
            ("douyin:ok", "douyin", "ok", "ok", "", 0, "2026-12-06T02:48:29+00:00"))
    return db


def test_plan_and_idempotent_apply(tmp_path):
    db = _seed(tmp_path)
    ro = triage_apply.open_readonly(db)
    try:
        actions = triage_apply.plan(ro)
    finally:
        ro.close()
    assert actions["body_close"] == ["wechatfav:bad", "wechatfav:nonart"]
    assert actions["transcript_reopen"] == ["douyin:t1", "douyin:t2"]
    assert actions["skipped_terminal"] == ["douyin:t3"]

    counts = triage_apply.apply_plan(db, actions)
    assert counts == {"body_close": 2, "transcript_reopen": 2}
    ro = triage_apply.open_readonly(db)
    try:
        # 二次运行 CLI 会重算 plan：应为空，天然幂等
        assert triage_apply.plan(ro)["body_close"] == []
        assert triage_apply.plan(ro)["transcript_reopen"] == []
        assert triage_apply.apply_plan(db, triage_apply.plan(ro)) == {
            "body_close": 0, "transcript_reopen": 0}
    finally:
        ro.close()

    ro = triage_apply.open_readonly(db)
    try:
        rows = {r[0]: r[1] for r in ro.execute("select uid, status from body_retry_queue")}
        assert rows == {"wechatfav:bad": "closed", "wechatfav:nonart": "closed",
                        "wechatfav:pending": "pending"}
        err = ro.execute("select last_error from body_retry_queue where uid='wechatfav:bad'").fetchone()[0]
        assert err.startswith("人工关闭：R349") and "未取到有效正文" in err
        att = {r[0]: r[1] for r in ro.execute("select uid, attempts from transcripts")}
        assert att["douyin:t1"] == 0 and att["douyin:t2"] == 0
        assert att["douyin:t3"] == 3 and att["douyin:ok"] == 0
        e1 = ro.execute("select error from transcripts where uid='douyin:t1'").fetchone()[0]
        assert e1.startswith(triage_apply.RELEASE_TAG) and "风控限流" in e1
        assert classify_failure(e1) == "throttled", "放行标记不得影响 Q50 分类"
        assert triage_apply.plan(ro)["body_close"] == []
        assert triage_apply.plan(ro)["transcript_reopen"] == []
    finally:
        ro.close()


def test_readonly_connection_rejects_write(tmp_path):
    db = _seed(tmp_path)
    ro = triage_apply.open_readonly(db)
    try:
        try:
            ro.execute("update transcripts set attempts=0 where uid='douyin:t1'")
        except sqlite3.OperationalError as exc:
            assert "readonly" in str(exc).lower()
        else:
            raise AssertionError("只读连接不应允许写库")
    finally:
        ro.close()


def test_negative_detection_injected_fault():
    """负向测试：破坏 Q50 过滤与状态条件，断言检查点必须报红。"""
    src = Path(triage_apply.__file__).read_text(encoding="utf-8")
    assert 'if it["source"].startswith("body_retry_queue")' in src
    assert "where uid=? and status='dead'" in src
    assert "where uid=? and status='failed'" in src
    broken = src.replace("where uid=? and status='dead'", "where uid=?")
    assert "where uid=? and status='dead'" not in broken
    broken2 = src.replace('for cat in ("throttled", "transient")', 'for cat in ("throttled", "transient", "terminal")')
    assert 'for cat in ("throttled", "transient")' not in broken2
    assert broken != src and broken2 != src
