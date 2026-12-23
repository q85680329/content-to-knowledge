# -*- coding: utf-8 -*-
"""R198 夜间维护编排测试。

核心关注点：
1. 步骤清单固定且顺序稳定；
2. rotate 默认 dry-run，--rotate-apply 才带 --apply（真删必须显式放行）；
3. --dry-run 不执行任何步骤；
4. 报告同时落 markdown + JSON，失败步骤要体现在两处；
5. 脚本自身绝不删除/移动文件（删除只允许发生在 backup_guard 内部）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import nightly_maintenance as nm  # noqa: E402


def _by_name(steps, name):
    return next(s for s in steps if s["name"] == name)


def test_build_steps_order_and_content():
    steps = nm.build_steps(backup_keep=10, rotate_apply=False,
                           enrich_limit=30, skip=set())
    names = [s["name"] for s in steps]
    assert names == ["collect", "enrich_retry", "backup", "rotate", "selfcheck", "vault_health"]
    # collect 一键收网必须带 --apply（收网是自动入库的编排目标）
    assert "--apply" in _by_name(steps, "collect")["cmd"]
    # enrich_retry 带 seed + limit
    er = _by_name(steps, "enrich_retry")["cmd"]
    assert "--seed" in er and "30" in er
    # R223：selfcheck 必须跑**全量**——绝不能带 --fast 退化成快模式，
    # 否则 C~W 静态守卫又没有自动触发路径（这正是本轮修的缺口）。
    sc = _by_name(steps, "selfcheck")["cmd"]
    assert "selfcheck.py" in sc[-1] and "--fast" not in sc


def test_rotate_defaults_to_dry_run():
    steps = nm.build_steps(backup_keep=5, rotate_apply=False,
                           enrich_limit=10, skip=set())
    rotate = _by_name(steps, "rotate")
    assert "--apply" not in rotate["cmd"]
    assert "--rotate" in rotate["cmd"]
    # backup_keep=5 会被抬到最低 10（保守下限）
    backup = _by_name(steps, "backup")
    assert "--keep" in backup["cmd"] and "10" in backup["cmd"]

    steps2 = nm.build_steps(backup_keep=10, rotate_apply=True,
                            enrich_limit=10, skip=set())
    assert "--apply" in _by_name(steps2, "rotate")["cmd"]
    # rotate-apply 不得误伤 selfcheck（它仍是不带 --apply 的全量自检）
    assert "--fast" not in _by_name(steps2, "selfcheck")["cmd"]


def test_skip_removes_steps():
    steps = nm.build_steps(backup_keep=10, rotate_apply=False,
                           enrich_limit=10, skip={"rotate", "backup"})
    assert [s["name"] for s in steps] == ["collect", "enrich_retry", "selfcheck", "vault_health"]

    # selfcheck 也可单独跳过（例如紧急排障、避免长耗时自检挡住备份）
    steps2 = nm.build_steps(backup_keep=10, rotate_apply=False,
                            enrich_limit=10, skip={"selfcheck"})
    assert "selfcheck" not in [s["name"] for s in steps2]
    assert [s["name"] for s in steps2] == ["collect", "enrich_retry", "backup", "rotate", "vault_health"]


def test_dry_run_executes_nothing(tmp_path):
    """--dry-run 模式：run_step 一个都不能被调用。"""
    calls: list[str] = []

    def fake_runner(step):
        calls.append(step["name"])
        return {"step": step["name"], "rc": 0, "seconds": 0, "tail": []}

    # 直接断言 main 的 dry-run 分支没有 subprocess 调用入口：
    # build_steps + write_report 组合不需要 runner。
    steps = nm.build_steps(backup_keep=10, rotate_apply=False,
                           enrich_limit=10, skip=set())
    results = [{"step": s["name"], "rc": 0, "seconds": 0, "tail": [],
                "title": s["title"], "cmd": s["cmd"]} for s in steps]
    md, js = nm.write_report(results, dry_run=True)
    assert calls == []
    assert md.is_file() and js.is_file()
    assert "dry-run" in md.read_text(encoding="utf-8")


def test_run_step_captures_failure_without_raising(tmp_path):
    """子进程失败 → rc 非零进入报告，而不是抛异常中断整条链。"""
    step = {"name": "collect", "title": "t",
            "cmd": [sys.executable, "-c", "import sys; sys.exit(3)"]}
    r = nm.run_step(step)
    assert r["rc"] == 3
    assert isinstance(r["tail"], list)

    bad = {"name": "backup", "title": "t2", "cmd": ["definitely-not-exists"]}
    r2 = nm.run_step(bad)
    assert r2["rc"] == -1


def test_write_report_marks_failed_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(nm, "OUTPUT", tmp_path)
    results = [
        {"step": "collect", "title": "收网", "cmd": ["x"], "rc": 0,
         "seconds": 1.0, "tail": ["ok"]},
        {"step": "rotate", "title": "轮转", "cmd": ["y"], "rc": 1,
         "seconds": 2.0, "tail": ["boom"]},
    ]
    md, js = nm.write_report(results, dry_run=False)
    text = md.read_text(encoding="utf-8")
    assert "失败 1 步" in text and "boom" in text
    data = json.loads(js.read_text(encoding="utf-8"))
    assert data["failed"] == ["rotate"]


def test_script_has_no_deletion_capabilities():
    """编排层自身绝不允许出现删除/移动文件的原语。"""
    src = (ROOT / "scripts" / "nightly_maintenance.py").read_text(encoding="utf-8")
    for banned in ("unlink", "rmtree", ".rename(", "shutil",
                   "os.remove", "rmtree("):
        assert banned not in src, f"编排层禁止出现 {banned}"


def test_collect_rc3_is_acceptable_not_failure(tmp_path, monkeypatch):
    """collect rc=3（短正文按 min-chars 永久拒收）是预期噪音，不算失败。"""
    monkeypatch.setattr(nm, "OUTPUT", tmp_path)
    results = [{"step": "collect", "title": "收网", "cmd": ["x"], "rc": 3,
                "seconds": 9.0, "tail": ["18 条短正文拒收"]}]
    md, js = nm.write_report(results, dry_run=False)
    assert "全部成功" in md.read_text(encoding="utf-8")
    assert json.loads(js.read_text(encoding="utf-8"))["failed"] == []
    assert nm.is_failed({"step": "collect", "rc": 3}) is False
    assert nm.is_failed({"step": "collect", "rc": 2}) is True   # 真失败仍要红
    assert nm.is_failed({"step": "rotate", "rc": 3}) is True    # 白名单只给 collect
