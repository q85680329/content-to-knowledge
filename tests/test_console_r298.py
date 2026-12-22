"""R298：S5 残留整改（daemon/supervisor DB 入口）回归测试。

① 常驻入口不得裸连主库（只读走 _ro_conn，写入走 store.connect）。
② **禁止 `store.connect(...).__enter__()` 单独调用**——生成器会被 GC 触发
   finally 关连接，后续 execute 报 "Cannot operate on a closed database"。
   这是 R298 实测踩到的坑，必须守卫。
③ 写路径必须真实可写（在临时快照上验证，不碰生产库）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _src(name: str) -> str:
    return (ROOT / "scripts" / name).read_text(encoding="utf-8")


# ── ① 常驻入口无裸连 ─────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["pipeline_daemon.py", "pipeline_supervisor.py"])
def test_resident_entry_no_direct_main_db_connect(name):
    src = _src(name)
    assert "sqlite3.connect(DB, timeout=30)" not in src, f"{name} 仍有主库裸连"
    assert "def _ro_conn()" in src, f"{name} 缺少只读统一入口"
    assert "with store.connect(Path(DB)) as conn:" in src, f"{name} 写入未走 store.connect"


# ── ② 禁止 __enter__() 误用（R298 踩坑） ─────────────────────────────

@pytest.mark.parametrize("name", [
    "console_server.py", "pipeline_daemon.py", "pipeline_supervisor.py",
])
def test_no_bare_contextmanager_enter(name):
    """store.connect(...).__enter__() 单独调用会让生成器被 GC 后关连接。"""
    src = _src(name)
    assert ".__enter__()" not in src, (
        f"{name} 出现 __enter__() 单独调用——生成器被 GC 会触发 finally 关连接，"
        "后续 execute 报 Cannot operate on a closed database"
    )


# ── ③ 写路径真实可写 ─────────────────────────────────────────────────

def test_supervisor_reset_failed_writes(tmp_path, monkeypatch):
    """reset_failed_for_retry 在读写连接下能真正 update（快照副本，不碰生产库）。"""
    import pipeline_supervisor as s

    # 空库起步，schema 由 store.connect() 的 migrate 建（避免与 MIGRATIONS 重复建列冲突）
    db = tmp_path / "t.sqlite3"
    from core import store
    with store.connect(db) as conn:
        conn.execute("insert into items (uid,platform,native_id,transcript_status) "
                     "values ('u1','douyin','1','not_requested')")
        conn.execute("insert into transcripts (uid,status,error,attempts) "
                     "values ('u1','failed','timeout',0)")

    monkeypatch.setattr(s, "DB", db)
    n = s.reset_failed_for_retry()
    assert n == 1
    c = sqlite3.connect(db)
    assert c.execute("select transcript_status from items where uid='u1'").fetchone()[0] == "not_requested"
    c.close()


def test_daemon_rebuild_flag_writes(tmp_path, monkeypatch):
    """set/clear_rebuild_flag 在读写连接下能真正写入。"""
    import pipeline_daemon as d

    db = tmp_path / "t.sqlite3"
    from core import store
    with store.connect(db):
        pass   # 空库由 store.connect() 建全套 schema

    monkeypatch.setattr(d, "DB", db)
    d.set_rebuild_flag()
    c = sqlite3.connect(db)
    assert c.execute("select value from app_state where key='needs_rebuild'").fetchone()[0] == "1"
    c.close()
    d.clear_rebuild_flag()
    c = sqlite3.connect(db)
    assert c.execute("select value from app_state where key='needs_rebuild'").fetchone() is None
    c.close()
