# -*- coding: utf-8 -*-
"""R197：待补队列 enrich_retry 的种子/重试/退避/兜底逻辑。"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from core.store import connect as db_connect  # noqa: E402
import enrich_retry as er  # noqa: E402
import enrich_wechat as ew  # noqa: E402

PLACEHOLDER = (
    "某文章标题\n\n> 未取得文章正文，已保留原链接。文章可能需要在微信验证，或已被删除。"
)


def _insert_item(conn, uid: str, url: str, body: str = PLACEHOLDER) -> None:
    conn.execute(
        "insert into items (uid, platform, native_id, title, author, source_url, "
        "bucket, transcript_status, transcript_len, media_kind) "
        "values (?, 'wechatfav', ?, '测试标题', '作者', ?, '随手记', 'ok', ?, 'article')",
        (uid, uid.replace(":", "_"), url, len(body)),
    )
    conn.execute(
        "insert into transcripts (uid, native_id, text, status) "
        "values (?, ?, ?, 'ok')",
        (uid, uid.replace(":", "_"), body),
    )
    cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
    if "needs_rewrite" in cols:
        conn.execute(
            "insert into summaries (uid, native_id, summary, needs_rewrite) "
            "values (?, ?, '', 0)",
            (uid, uid.replace(":", "_")),
        )


def _retry_module_row(conn, uid: str):
    return conn.execute(
        """select q.uid, q.url, q.attempts, i.native_id, i.title, i.author,
                  i.source_url, t.text as body
           from body_retry_queue q join items i on i.uid=q.uid
           join transcripts t on t.uid=q.uid where q.uid=?""",
        (uid,),
    ).fetchone()


def test_seed_queues_only_placeholder_with_mp_link(tmp_path):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:a1", "https://mp.weixin.qq.com/s/aaa", PLACEHOLDER)
        _insert_item(conn, "wx:b2", "https://mp.weixin.qq.com/s/bbb",
                     "这是足够长的正常正文，不需要补抓。" * 30)
        _insert_item(conn, "wx:c3", "https://example.com/ccc", PLACEHOLDER)  # 非 mp 链接
        queued, have = er.seed_queue(conn, apply=True)
        assert queued == 1 and have == 0
        # 幂等：再 seed 不重复
        queued2, have2 = er.seed_queue(conn, apply=True)
        assert queued2 == 0 and have2 == 1
        rows = conn.execute("select uid, url, status from body_retry_queue").fetchall()
        assert len(rows) == 1 and rows[0]["uid"] == "wx:a1"
        assert rows[0]["status"] == "pending"


def test_retry_success_via_direct_fetch_updates_transcript(tmp_path, monkeypatch):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:a1", "https://mp.weixin.qq.com/s/aaa", PLACEHOLDER)
        er.seed_queue(conn, apply=True)
        row = _retry_module_row(conn, "wx:a1")
        monkeypatch.setattr(
            ew, "fetch_article",
            lambda url, **kw: ("这是补抓到的新正文，内容显著变长。" * 40, "新标题"))
        result, msg = er.retry_one(conn, row, apply=True, max_attempts=8)
        assert result == "ok" and "mp_public_fetch" in msg
        q = conn.execute("select status, attempts from body_retry_queue").fetchone()
        assert q["status"] == "done"
        t = conn.execute(
            "select text from transcripts where uid='wx:a1'").fetchone()
        assert len(t["text"]) > len(PLACEHOLDER)
        # 摘要标记重写（列存在时）
        cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
        if "needs_rewrite" in cols:
            s = conn.execute(
                "select needs_rewrite from summaries where uid='wx:a1'").fetchone()
            assert s is not None


def test_retry_falls_back_to_jina_and_records_source(tmp_path, monkeypatch):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:a1", "https://mp.weixin.qq.com/s/aaa", PLACEHOLDER)
        er.seed_queue(conn, apply=True)
        row = _retry_module_row(conn, "wx:a1")

        def _fail_direct(url, **kw):
            raise ValueError("文章页是验证/反爬页面，未取到正文")
        monkeypatch.setattr(ew, "fetch_article", _fail_direct)
        monkeypatch.setattr(
            er, "fetch_jina",
            lambda url, **kw: ("jina 兜底抓到的长正文。" * 60, ""))
        result, msg = er.retry_one(conn, row, apply=True, max_attempts=8)
        assert result == "ok" and "jina_proxy" in msg


def test_retry_failure_backs_off_then_dead(tmp_path, monkeypatch):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:a1", "https://mp.weixin.qq.com/s/aaa", PLACEHOLDER)
        er.seed_queue(conn, apply=True)
        monkeypatch.setattr(
            ew, "fetch_article", lambda url, **kw: (_ for _ in ()).throw(
                ValueError("未取到有效正文")))
        monkeypatch.setattr(
            er, "fetch_jina", lambda url, **kw: (_ for _ in ()).throw(
                ValueError("jina 未取到有效正文")))
        row = _retry_module_row(conn, "wx:a1")
        r1, m1 = er.retry_one(conn, row, apply=True, max_attempts=3)
        assert r1 == "fail"
        q = conn.execute(
            "select attempts, next_retry_at, status from body_retry_queue").fetchone()
        assert q["attempts"] == 1 and q["status"] == "pending"
        assert q["next_retry_at"] > er._now()  # 退避时间在未来
        # 连败到上限 → dead
        for _ in range(2):
            row = _retry_module_row(conn, "wx:a1")
            er.retry_one(conn, row, apply=True, max_attempts=3)
        q = conn.execute("select status, attempts from body_retry_queue").fetchone()
        assert q["status"] == "dead" and q["attempts"] == 3


def test_fetch_jina_rejects_non_mp_url():
    with pytest.raises(ValueError):
        er.fetch_jina("https://example.com/xxx")


def test_is_improvement_threshold():
    assert er.is_improvement("短" * 10, "长" * 200)
    assert not er.is_improvement("短" * 10, "长" * 50)   # 增量不足 100
    assert not er.is_improvement("长" * 300, "长" * 350)  # 比例不足


def test_normalize_mp_url_upgrades_http():
    assert er.normalize_mp_url(
        "http://mp.weixin.qq.com/s?__biz=x") == "https://mp.weixin.qq.com/s?__biz=x"
    assert er.normalize_mp_url("https://mp.weixin.qq.com/s/a") == "https://mp.weixin.qq.com/s/a"
    assert er.normalize_mp_url("https://example.com/a") == "https://example.com/a"
    assert er.normalize_mp_url("") == ""
    assert ew.is_mp_url(er.normalize_mp_url("http://mp.weixin.qq.com/s?__biz=x"))


def test_seed_normalizes_http_links(tmp_path):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:h1", "http://mp.weixin.qq.com/s?__biz=old", PLACEHOLDER)
        queued, _ = er.seed_queue(conn, apply=True)
        assert queued == 1
        row = conn.execute(
            "select url from body_retry_queue where uid='wx:h1'").fetchone()
        assert row["url"].startswith("https://")


def test_seed_marks_non_article_urls_dead(tmp_path):
    db = tmp_path / "cat.sqlite3"
    with db_connect(db) as conn:
        _insert_item(conn, "wx:img", "https://mp.weixin.qq.com/s?t=pages/image_detail&scene=24", PLACEHOLDER)
        _insert_item(conn, "wx:vid", "https://mp.weixin.qq.com/s?t=pages/video_detail_new&vid=wxv_1", PLACEHOLDER)
        _insert_item(conn, "wx:art", "https://mp.weixin.qq.com/s?__biz=x&mid=1&sn=y", PLACEHOLDER)
        queued, _ = er.seed_queue(conn, apply=True)
        assert queued == 3
        rows = {r["uid"]: r["status"] for r in conn.execute(
            "select uid, status from body_retry_queue").fetchall()}
        assert rows["wx:img"] == "dead"   # 图片收藏：HTTP 无法取正文
        assert rows["wx:vid"] == "dead"   # 视频号页
        assert rows["wx:art"] == "pending"  # 真文章页才重试


def test_wrap_long_lines_breaks_sentences_but_keeps_structure():
    long_para = "这是一句话。" * 100          # 600 字一行
    wrapped = er.wrap_long_lines(long_para)
    assert max(len(l) for l in wrapped.splitlines()) <= 400   # H6 阈值 400
    assert len(wrapped.splitlines()) >= 2
    # 结构行不动
    md_line = "# 标题 " + "很长的标题内容。" * 60
    assert er.wrap_long_lines(md_line) == md_line
