"""R267：单条事务化提交（core/store.py::atomic + save_summary 接入）。

【背景】借鉴 douyin-to-obsidian 的「事务提交」：同一作品的笔记、附件、索引、
日志通过事务提交；后续作品失败不回滚已完成作品。

本项目的对应缺口：`core/store.py::save_summary` 一次写
**summaries + summary_versions**（旧版归档）两张表。中途失败时：
  · 非事务 → summaries 被写成新内容（可能只有一半字段）；
             summary_versions 多出一条**孤儿归档**（归档了但主表没改成）。
  · 事务   → 两者一起回滚，无半成品。

R267 实测（临时库）：非事务 → summary=HALF_WRITTEN 且归档 780→781；
事务 → 两者一起回滚。

【为什么用 SAVEPOINT 而不是 BEGIN】
调用方（summarize_batch 等）自己管事务与 commit。`BEGIN` 会与调用方的事务
打架（SQLite 不支持嵌套 BEGIN），且失败时只能整体 rollback，把调用方
已做的其他写一起丢掉。SAVEPOINT 是**嵌套**的：回滚只影响子事务内的写。

【与 PERF_INDEXES 的关系】实测无冲突：6 条 PERF_INDEXES 已全部建好，
索引与事务边界正交，SAVEPOINT 不触发重建、不影响索引可用性。
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402


@pytest.fixture
def tmpdb(tmp_path):
    """从生产库复制一份临时库（用 backup API，WAL 安全）。"""
    src_db = ROOT / "config" / "state" / "catalog.sqlite3"
    if not src_db.is_file():
        pytest.skip("生产库不存在")
    dst = tmp_path / "t.sqlite3"
    s = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()
    conn = sqlite3.connect(dst, timeout=30)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


UID = "douyin:7579568281070128422"


def _state(conn, uid=UID):
    row = conn.execute(
        "select summary, version from summaries where uid=?", (uid,)).fetchone()
    n = conn.execute("select count(*) from summary_versions").fetchone()[0]
    return row["summary"], row["version"], n


# ---------- ① atomic 本身的三条语义 ----------

def test_atomic_rolls_back_on_exception(tmpdb):
    """块内抛异常 → 块内的写被回滚。"""
    before = _state(tmpdb)
    with pytest.raises(RuntimeError):
        with store.atomic(tmpdb, "sp_t1"):
            tmpdb.execute("update summaries set summary='HALF' where uid=?", (UID,))
            raise RuntimeError("boom")
    after = _state(tmpdb)
    assert after[0] == before[0], "块内的写没被回滚"
    assert after[2] == before[2], "归档行数变了"


def test_atomic_keeps_writes_on_success(tmpdb):
    """正常退出 → 块内的写保留（等调用方 commit）。"""
    before = _state(tmpdb)
    with store.atomic(tmpdb, "sp_t2"):
        tmpdb.execute("update summaries set summary='KEPT' where uid=?", (UID,))
    after = _state(tmpdb)
    assert after[0] == "KEPT"
    assert after[2] == before[2], "不该产生归档"


def test_atomic_does_not_break_outer_transaction(tmpdb):
    """★ 关键不变量：SAVEPOINT 不与调用方的事务打架。

    调用方先写别的表 → 进入 atomic → atomic 内抛异常 →
    **调用方之前的写必须保留**（只有块内的写被回滚）。
    这正是用 SAVEPOINT 而不是 BEGIN 的理由。
    """
    # 调用方自己的写（模拟 summarize_batch 先写别的东西）
    tmpdb.execute(
        "insert or replace into app_state (key, value) "
        "values ('r267_probe', 'outer-write')")
    before_outer = tmpdb.execute(
        "select value from app_state where key='r267_probe'").fetchone()[0]
    assert before_outer == "outer-write"

    with pytest.raises(RuntimeError):
        with store.atomic(tmpdb, "sp_t3"):
            tmpdb.execute("update summaries set summary='HALF' where uid=?", (UID,))
            raise RuntimeError("boom")

    after_outer = tmpdb.execute(
        "select value from app_state where key='r267_probe'").fetchone()[0]
    assert after_outer == "outer-write", "调用方自己的写被误回滚了"
    # 块内的写确实回滚了
    assert _state(tmpdb)[0] != "HALF"


def test_atomic_connection_still_usable_after_rollback(tmpdb):
    """回滚后连接仍可用（savepoint 已正确释放，不留悬挂状态）。"""
    with pytest.raises(RuntimeError):
        with store.atomic(tmpdb, "sp_t4"):
            raise RuntimeError("boom")
    tmpdb.execute("select 1").fetchone()
    # 还能再开一个 savepoint
    with store.atomic(tmpdb, "sp_t5"):
        tmpdb.execute("select 1").fetchone()


# ---------- ② save_summary 真的接上了 atomic ----------

def test_save_summary_source_uses_atomic():
    """★ 防自证循环：断言**真实调用点**用了 atomic()。

    不看源码就测不到「save_summary 接上了 atomic」——因为 save_summary
    正常路径不会失败，回滚分支无法从行为上观察到。
    """
    import ast
    tree = ast.parse((ROOT / "core" / "store.py").read_text(encoding="utf-8"))
    fn = None
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name == "save_summary":
            fn = n
            break
    assert fn is not None, "找不到 save_summary"

    # 找函数体里的 With 节点，其 context_expr 里应有 atomic(...)
    atomic_calls = []
    for n in ast.walk(fn):
        if isinstance(n, ast.With):
            for item in n.items:
                ce = item.context_expr
                if isinstance(ce, ast.Call):
                    name = getattr(ce.func, "id", None) or getattr(ce.func, "attr", None)
                    if name == "atomic":
                        atomic_calls.append(n.lineno)
    assert atomic_calls, (
        "save_summary 里没有 atomic() —— 两张表的写入不是原子的")


def test_save_summary_normal_path_still_works(tmpdb):
    """正常写摘要：版本递增 + 旧版归档 + 新版写入（事务化后行为不变）。"""
    before_sum, before_ver, before_n = _state(tmpdb)
    # 用不同 prompt_hash 触发归档
    store.save_summary(
        tmpdb, uid=UID, native_id="7579568281070128422",
        summary="R267 测试摘要", points=["要点一"], value="值",
        tags=["t"], model="test", source_len=10,
        prompt_hash="r267-new-prompt-hash")
    tmpdb.commit()
    after_sum, after_ver, after_n = _state(tmpdb)
    assert after_sum == "R267 测试摘要"
    assert after_ver == before_ver + 1, "版本应递增"
    assert after_n == before_n + 1, "旧版本应归档"


def test_save_summary_same_prompt_is_idempotent(tmpdb):
    """同 prompt 重跑 → 不升版本、不重复归档（幂等，事务化后不变）。"""
    before_sum, before_ver, before_n = _state(tmpdb)
    store.save_summary(
        tmpdb, uid=UID, native_id="7579568281070128422",
        summary="R267 幂等摘要", points=["p"], value="v", tags=["t"],
        model="test", source_len=10, prompt_hash="same-hash")
    tmpdb.commit()
    _, after_ver, after_n = _state(tmpdb)
    # 第二次用同 prompt
    store.save_summary(
        tmpdb, uid=UID, native_id="7579568281070128422",
        summary="R267 幂等摘要", points=["p"], value="v", tags=["t"],
        model="test", source_len=10, prompt_hash="same-hash")
    tmpdb.commit()
    _, ver2, n2 = _state(tmpdb)
    assert ver2 == after_ver, "同 prompt 不该升版本"
    assert n2 == after_n, "同 prompt 不该重复归档"


# ---------- ③ PERF_INDEXES 与事务正交 ----------

def test_perf_indexes_survive_savepoint(tmpdb):
    """SAVEPOINT 不影响索引可用性（PERF_INDEXES 实测 6 条全已建）。"""
    for name, _tbl, _ddl, _need in store.PERF_INDEXES:
        exists = tmpdb.execute(
            "select count(*) from sqlite_master where type='index' and name=?",
            (name,)).fetchone()[0]
        assert exists, f"索引 {name} 缺失"
    # 走一次 atomic 后索引仍在
    with store.atomic(tmpdb, "sp_idx"):
        tmpdb.execute("select 1").fetchone()
    for name, _tbl, _ddl, _need in store.PERF_INDEXES:
        exists = tmpdb.execute(
            "select count(*) from sqlite_master where type='index' and name=?",
            (name,)).fetchone()[0]
        assert exists, f"SAVEPOINT 后索引 {name} 丢了"
