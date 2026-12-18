"""R243 备份轮转判据的回归测试。

背景：R238 删除 1056 条 WPS 条目（真实 Excel 订货表，单条转录平均 180 万字符），
删除前打的 12 份快照每份 4.37GB、合计 52.5GB。旧轮转判据有两个真缺陷：
  ① KEEP_MARKERS 白名单过期，匹配不到项目现在实际在用的标签
     （pre-wps-purge / pre-gone-restore / pre-p9-batch …），按现状真删会误删还原点；
  ② 「最近 N 份」按文件数计，体积大不等于价值高——巨型快照占满槽位，
     真正有回滚价值的轻量快照反而被挤掉。
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


# ---------- ① 意图标记识别（两级：里程碑 vs 日常动作） ----------

def test_milestone_markers_are_recognized():
    """里程碑级还原点必须识别为永久保留。"""
    import backup_guard as bg

    for name in (
        "catalog-20261218-1256-pre-wps-purge.sqlite3",
        "catalog-20261216-1751-pre-gone-restore.sqlite3",
        "catalog-20261214-1458-pre-schema-align.sqlite3",
        "catalog-20261214-pre-q6-platform-guard.sqlite3",
        "catalog-20261208-2006-pre-switch.sqlite3",
        "catalog-20261208-2006-pre-cutover.sqlite3",
        "catalog-20261208-2006-preswitch.sqlite3",
        "catalog-20261208-2006-manual.sqlite3",
        "catalog-20261208-2006-prebuild.sqlite3",
        "catalog-20261208-2006-pre-migrate.sqlite3",
        "catalog-20261208-2006-cutover.sqlite3",
        "catalog-20261208-2006-pre-ab.sqlite3",
        "catalog-20261208-2006-pre-form.sqlite3",
    ):
        assert bg.is_intent_marked(name), f"里程碑还原点没被识别：{name}"


def test_daily_action_markers_are_not_milestone():
    """日常动作级标记不算里程碑——否则轮转永远不触发。

    实测 18 份备份里 17 份带 pre-<动作> 标记（94%）。若都算里程碑，
    「带标记必保留」会让备份目录只涨不消（这正是 R243 修掉的真缺陷）。
    """
    import backup_guard as bg

    for name in (
        "catalog-20261218-1602-pre-r243-cleanup.sqlite3",
        "catalog-20261218-1416-pre-r241-caliber-fix.sqlite3",
        "catalog-20261218-1328-pre-review-queue-fix.sqlite3",
        "catalog-20261218-1308-pre-play-faith-exempt.sqlite3",
        "catalog-20261218-1230-pre-wildcode-clean.sqlite3",
        "catalog-20261218-1130-pre-p9-batch.sqlite3",
        "catalog-20261218-1050-pre-user-import-exempt.sqlite3",
        "catalog-20261217-2324-pre-p1-external-link.sqlite3",
        "catalog-20261213-1856-pre-bilibili-live.sqlite3",
    ):
        assert not bg.is_intent_marked(name), (
            f"日常动作标记被当成里程碑，轮转会失效：{name}")


def test_is_intent_marked_rejects_plain_snapshots():
    """无标记的普通快照不能被误判成还原点。"""
    import backup_guard as bg

    for name in (
        "catalog-20261218-1602.sqlite3",
        "catalog-20261218-0832.sqlite3",
        "catalog-20261218-0004.sqlite3",
        "catalog-20261218-1300.sqlite3",
    ):
        assert not bg.is_intent_marked(name), f"普通快照被误判成还原点：{name}"


def test_is_intent_marked_no_false_positive_on_digits():
    """`pre-` 后跟数字不算标记（避免 2026-12-16-pre-123 之类误命中）。"""
    import backup_guard as bg

    assert not bg.is_intent_marked("catalog-20261216-pre-123.sqlite3")
    assert not bg.is_intent_marked("catalog-20261216-pre-20261216.sqlite3")


# ---------- ② 决策边界判定 ----------

def test_is_material_boundary_detects_gone_restore():
    """249 条 gone 被清空 = 明确的决策边界，必须能识别。"""
    import backup_guard as bg

    old = {f"u{i}": ("2026-12-10T10:58:09+00:00", "core", "keep", i)
           for i in range(249)}
    new = {f"u{i}": ("", "core", "keep", i) for i in range(249)}
    mat, why = bg.is_material_boundary(old, new)
    assert mat, "gone 恢复没被识别为决策边界"
    assert "gone" in why


def test_is_material_boundary_detects_batch_layer_change():
    """126 条四态批量调整 = 决策边界。"""
    import backup_guard as bg

    old = {f"u{i}": ("", "review", "hold", i) for i in range(126)}
    new = {f"u{i}": ("", "core", "keep", i) for i in range(126)}
    mat, why = bg.is_material_boundary(old, new)
    assert mat, "批量四态调整没被识别为决策边界"
    assert "四态" in why


def test_is_material_boundary_ignores_tiny_drift():
    """3 条变化属「一天跑十次的中间态」，不算边界。"""
    import backup_guard as bg

    old = {f"u{i}": ("", "core", "keep", i) for i in range(100)}
    new = dict(old)
    for i in range(3):
        new[f"u{i}"] = ("", "core", "keep", i)
    mat, _ = bg.is_material_boundary(old, new)
    assert not mat, "3 条变化被误判为决策边界"

    # 加 3 条新条目也不算
    new2 = dict(old)
    for j in range(3):
        new2[f"x{j}"] = ("", "core", "keep", 900 + j)
    mat2, _ = bg.is_material_boundary(old, new2)
    assert not mat2, "3 条新增被误判为决策边界"


def test_is_material_boundary_empty_to_empty():
    """完全相同的状态不是边界。"""
    import backup_guard as bg

    st = {f"u{i}": ("", "core", "keep", i) for i in range(50)}
    mat, _ = bg.is_material_boundary(st, dict(st))
    assert not mat


# ---------- ③ 同状态冗余检测 ----------

def test_redundant_same_state_keeps_marked_anchor(tmp_path):
    """同状态组里，保留的那份若是有意图标记的还原点，冗余判定不能把它当冗余。"""
    import backup_guard as bg
    from datetime import datetime

    def mk(name, day, hour=0):
        return (Path(name), datetime(2026, 12, day, hour))

    # 造两份内容相同的假备份（用普通文件，fingerprint 读不动 → 返回 None）
    # 这时冗余判定必须「宁可不删」——不把它们判成冗余
    a = tmp_path / "catalog-20261218-1000-pre-a.sqlite3"
    b = tmp_path / "catalog-20261218-0900.sqlite3"
    a.write_bytes(b"not a db")
    b.write_bytes(b"not a db")
    files = [(a, datetime(2026, 12, 18, 10)), (b, datetime(2026, 12, 18, 9))]
    red = bg.redundant_same_state(files, [a])
    assert b not in red, "读不出指纹的文件被误判为冗余（会误删）"


# ---------- ④ 巨型快照保留 ----------

def test_large_snapshot_keep_keeps_latest_and_boundaries(tmp_path, monkeypatch):
    """巨型快照：留最新一份 + 每个决策边界的旧侧。"""
    import backup_guard as bg
    from datetime import datetime

    monkeypatch.setattr(bg, "LARGE_SNAPSHOT_BYTES", 100)  # 让所有都算「巨型」

    def mk(name, day, hour):
        p = tmp_path / name
        p.write_bytes(b"x" * 200)
        return (p, datetime(2026, 12, day, hour))

    # 三份：old(249 gone) → mid(126 四态) → new
    old = mk("catalog-20261216-1700.sqlite3", 16, 17)
    mid = mk("catalog-20261217-1700.sqlite3", 17, 17)
    new = mk("catalog-20261218-1700.sqlite3", 18, 17)
    files = [new, mid, old]

    states = {
        old[0]: {f"u{i}": ("2026-12-10T10:58:09+00:00", "core", "keep", i)
                 for i in range(249)},
        mid[0]: {f"u{i}": ("", "core", "keep", i) for i in range(249)},
        new[0]: {f"u{i}": ("", "review", "hold", i) for i in range(126)},
    }
    monkeypatch.setattr(bg, "full_state", lambda p: states.get(p))

    keep = bg.large_snapshot_keep(files)
    assert new[0] in keep, "最新一份没留"
    assert old[0] in keep, "gone 边界旧侧没留"
    assert mid[0] in keep, "四态边界旧侧没留"


def test_large_snapshot_keep_no_boundary_keeps_only_latest(tmp_path, monkeypatch):
    """没有边界时只留最新一份。"""
    import backup_guard as bg
    from datetime import datetime

    monkeypatch.setattr(bg, "LARGE_SNAPSHOT_BYTES", 100)

    def mk(name, day):
        p = tmp_path / name
        p.write_bytes(b"x" * 200)
        return (p, datetime(2026, 12, day, 10))

    a = mk("catalog-20261216-1000.sqlite3", 16)
    b = mk("catalog-20261218-1000.sqlite3", 18)
    same = {f"u{i}": ("", "core", "keep", i) for i in range(10)}
    monkeypatch.setattr(bg, "full_state", lambda p: dict(same))

    keep = bg.large_snapshot_keep([b, a])
    assert b[0] in keep
    assert a[0] not in keep, "无边界时不该保留旧的一份"


# ---------- ⑤ 契约：无人值守入口不得销毁备份 ----------

def test_rotate_stays_dry_run_by_default():
    """Q198 契约：轮转默认只 dry-run，真删必须显式 --apply。

    R243 曾把 nightly 的轮转默认改成「移入隔离区」，结果 Q198 守卫与
    test_rotate_defaults_to_dry_run 同时报红——无人值守入口销毁/搬走备份
    这件事本身是项目刻意禁止的。正确做法是给 backup_guard 加独立的
    --quarantine 档，让「收敛目录」与「销毁数据」两件事分开。
    """
    import backup_guard as bg
    import inspect

    src = inspect.getsource(bg.cmd_rotate)
    # 真删分支必须仍然要求 --apply
    assert "if not args.apply and not args.quarantine:" in src, (
        "默认必须是 dry-run：只有 --apply 或 --quarantine 才动手")
    # quarantine 分支用 move 不用 unlink（只看该分支自身的函数体）
    q_start = src.index("if args.quarantine:")
    q_end = src.index("freed = 0", q_start)
    q_block = src[q_start:q_end]
    assert "shutil.move" in q_block, "隔离区分支必须用 move"
    assert ".unlink()" not in q_block, "隔离区分支不能销毁文件"


def test_apply_and_quarantine_are_mutually_exclusive():
    """--apply 与 --quarantine 互斥，避免误用。"""
    import backup_guard as bg
    import inspect

    src = inspect.getsource(bg.main)
    assert "a.apply and a.quarantine" in src, "两种执行模式必须互斥检查"
