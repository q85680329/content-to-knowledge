# -*- coding: utf-8 -*-
"""存量正文定向刷新（Q192）回归测试。"""
import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rf = _load("refresh_wxfav_bodies")


def test_improvement_gate_requires_big_gain():
    assert rf.is_improvement("x" * 440, "y" * 2064) is True
    assert rf.is_improvement("x" * 473, "y" * 579) is False   # +106 但不足 1.5 倍
    assert rf.is_improvement("x" * 400, "y" * 500) is False
    assert rf.is_improvement("x" * 400, "") is False


def test_candidates_only_wechatfav_mp_short_or_failed():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """create table items(uid text, platform text, native_id text, title text,
                              author text, source_url text, note_path text);
           create table transcripts(uid text, text text);"""
    )
    rows = [
        ("a", "wechatfav", "https://mp.weixin.qq.com/s/1", "短" * 100),
        ("b", "wechatfav", "https://mp.weixin.qq.com/s/2", "长" * 1000),
        ("c", "wechatfav", "https://example.com/x", "短" * 100),
        ("d", "web", "https://mp.weixin.qq.com/s/3", "短" * 100),
        ("e", "wechatfav", "https://mp.weixin.qq.com/s/4", "正文 未取得文章正文 " + "字" * 400),
    ]
    for uid, platform, url, body in rows:
        conn.execute("insert into items values (?,?,?,?,?,?,?)",
                     (uid, platform, uid, uid, "", url, ""))
        conn.execute("insert into transcripts values (?,?)", (uid, body))
    got = [r["uid"] for r in rf.candidates(conn)]
    assert got == ["a", "e"]
    assert [r["uid"] for r in rf.candidates(conn, {"e"})] == ["e"]
    conn.close()
