# -*- coding: utf-8 -*-
"""R322：守护全量忠实度抽检落地（Q66 口径补齐）。

用户 2026-12-24 拍板「真正改全量」。本测试钉住三处防止回潮：
1. faithfulness_check.py --rate 默认值 1.0（旧 0.1 为抽样）；
2. pipeline_daemon 与 reset_faith_check 均显式传 --rate 1；
3. reset_faith_check 的全量重检终止串与 faithfulness_check 实际输出一致。
"""
import ast
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

FC = ROOT / "scripts" / "faithfulness_check.py"
DAEMON = ROOT / "scripts" / "pipeline_daemon.py"
RESET = ROOT / "scripts" / "reset_faith_check.py"


def _rate_default() -> float:
    tree = ast.parse(FC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "--rate"):
            for kw in node.keywords:
                if kw.arg == "default":
                    return ast.literal_eval(kw.value)
    raise AssertionError("--rate 参数缺失")


def test_rate_default_is_full():
    assert _rate_default() == 1.0


def test_daemon_and_reset_pin_full_rate():
    d_src = DAEMON.read_text(encoding="utf-8")
    r_src = RESET.read_text(encoding="utf-8")
    assert 'call("faithfulness_check.py", "--rate", "1", "--limit", "200")' in d_src
    assert '"--rate", "1", "--limit", "200"' in r_src
    # 负向测试：抽样模式只能由显式 --rate <1 触发，守护不得再写 10% 抽样
    assert "10% 抽样校验" not in d_src


def test_full_rate_batch_formula_and_termination():
    fc_src = FC.read_text(encoding="utf-8")
    r_src = RESET.read_text(encoding="utf-8")
    assert "math.ceil(total * args.rate)" in fc_src
    assert "没有待检查的摘要" in fc_src
    assert "没有待检查的摘要" in r_src
    assert "没有待抽检" not in r_src
    # 全量下每轮取数＝min(单轮上限, 待检总量)，多轮必然归零
    rate = _rate_default()
    pending, rounds = 137, 0
    while pending > 0 and rounds < 10:
        n = min(200, max(5, math.ceil(pending * rate)))
        pending -= n
        rounds += 1
    assert pending == 0
