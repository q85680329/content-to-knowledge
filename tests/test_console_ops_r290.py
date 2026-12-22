"""R290：主页三项新操作（速记 / 立即备份 / 全量自检）必须真落地。

负向重点：不能只加 UI 按钮而没有后端动作；动作必须在白名单里、
有节流、有二次确认；速记必须带 token 与幂等 client_id。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


def test_backup_and_selfcheck_are_whitelisted_actions():
    for act in ("backup", "selfcheck"):
        assert act in cs.MIN_GAP
        assert cs.MIN_GAP[act] >= 60


def test_run_action_rejects_unknown_action():
    out = cs.run_action("not-a-real-action")
    assert out["ok"] is False
    assert "未知动作" in out["message"]


def test_panel_has_three_real_ops_with_confirmation():
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    # 速记：入口 + 真接口 + 幂等
    assert 'id="qnText"' in panel
    assert "postJSON('/api/quicknote'" in panel
    assert "client_id:" in panel
    # 备份/自检：按钮 + 二次确认 + 节流标签
    assert 'data-act="backup"' in panel
    assert 'data-act="selfcheck"' in panel
    assert "askDialog('现在打一份库快照？'" in panel
    assert "askDialog('现在跑一次全量自检？'" in panel
    assert "backup: '立即备份'" in panel
    assert "selfcheck: '全量自检'" in panel
    # 委托必须覆盖非 #actions 内的按钮
    assert "document.addEventListener('click', ev => {" in panel
    assert "ev.target.closest('.btn[data-act]')" in panel
    # 负向：过期的 305 项文案必须消失
    assert "全量 305 项" not in panel


def test_backend_quicknote_route_exists():
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert 'path == "/api/quicknote"' in src
    assert "def quick_note(" in src
