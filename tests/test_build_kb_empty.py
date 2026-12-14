"""空库建卷不能除零（2026-12-14 全新部署演练暴露）。

生产库 3850 条永远不会触发，但全新机器刚建好空库、还没有任何条目时，
print_report 里 `planned / total` 直接 ZeroDivisionError，建卷中断。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_kb  # noqa: E402


def test_print_report_with_zero_total_does_not_divide_by_zero(capsys):
    build_kb.print_report([], [], [], 0, remote=None)
    out = capsys.readouterr().out
    assert "收藏总数 0" in out
    assert "进 ima 0 条（0.0%）" in out
    assert "留本地 inbox 0 条（0.0%）" in out


def test_print_report_with_rows_keeps_original_format(capsys):
    """非空时百分比格式不能变，避免报表数字口径漂移。"""
    build_kb.print_report([], [], [{"uid": "x:1"}], 4, remote=None)
    out = capsys.readouterr().out
    assert "收藏总数 4" in out
    assert "进 ima 0 条（0.0%）" in out
