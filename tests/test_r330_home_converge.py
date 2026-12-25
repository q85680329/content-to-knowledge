"""R330（V3）：首页入口收敛为「4 常用入口 + 折叠全部视图」，不删任一 Base。"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402


def _folded_body_ok(lines: list[str]) -> bool:
    """每个折叠 callout 标题后的非空行必须带 '> ' 前缀，否则内容不会折叠。"""
    in_fold = False
    for ln in lines:
        if ln.startswith("> [!note]- "):
            in_fold = True
            continue
        if in_fold:
            if not ln.strip():
                in_fold = False
            elif not ln.startswith("> "):
                return False
    return True


def test_home_converged_without_dropping_bases(tmp_path, monkeypatch):
    old_nav = bo.NAV
    try:
        bo.NAV = tmp_path
        stats = Counter({"AI与效率": 944, "音乐与乐器": 995})
        bo.write_bases(stats, ["AI与效率"])
        home = (tmp_path / "首页.md").read_text(encoding="utf-8")
        lines = home.splitlines()
        assert "- 四个常用入口：" in home
        assert "> [!note]- 全部视图与专题入口" in home
        assert "> [!note]- 领域分布" in home
        assert _folded_body_ok(lines), "折叠块内容缺 '> ' 前缀"
        bases = sorted(p.stem for p in tmp_path.glob("*.base"))
        assert len(bases) == 12
        for name in bases:
            assert f"[[{name}.base|" in home, f"首页丢入口：{name}"
        for embed in ("![[待复核.base]]", "![[最近新增.base]]",
                      "![[我的随笔.base]]", "![[壁纸与头像.base]]"):
            assert embed in home
        assert "AI与效率（944 条）" in home
    finally:
        bo.NAV = old_nav


def test_home_empty_stats_still_folds_correctly(tmp_path, monkeypatch):
    old_nav = bo.NAV
    try:
        bo.NAV = tmp_path
        bo.write_bases({}, [])
        lines = (tmp_path / "首页.md").read_text(encoding="utf-8").splitlines()
        assert _folded_body_ok(lines)
        assert "- 四个常用入口：" in "\n".join(lines)
    finally:
        bo.NAV = old_nav
