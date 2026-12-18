"""千分位逗号归一回归测试（core/numeric.py）。

覆盖两类问题：
1. 带单位分支 `_AR_UNIT`：`5,000亿` 不得因 float("5,000") 抛 ValueError。
2. 数字字符流 `numeric_stream`：千分位不能被拆成多段（`5,000` → 旧实现得到 "50"，
   与真正的 `50` 撞车，numeric_diff 会把 5,000→50 的改数误判为未漂移）。
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.numeric import (  # noqa: E402
    normalize_numeric_tokens,
    numeric_diff,
    numeric_stream,
)


def test_thousands_separator_with_unit_no_crash():
    assert normalize_numeric_tokens("5,000亿") == Counter({"500000000000": 1})
    assert normalize_numeric_tokens("1,500 万") == Counter({"15000000": 1})
    assert normalize_numeric_tokens("12,345.5k") == Counter({"12345500": 1})


def test_thousands_separator_plain_number():
    assert normalize_numeric_tokens("5,000") == Counter({"5000": 1})
    assert normalize_numeric_tokens("1,234,567 元") == Counter({"1234567": 1})


def test_numeric_stream_keeps_thousands_separator_number():
    assert numeric_stream("5,000") == "5000"
    assert numeric_stream("1,000") == "1000"
    assert numeric_stream("5,000.5") == "5000.5"
    assert numeric_stream("1,234,567") == "1234567"


def test_numeric_diff_thousands_vs_plain_not_drift_and_real_change_detected():
    assert numeric_diff("价格 5,000", "价格 5000") == (0, 0, 1)
    # 旧实现两边数字流都是 "50" → 误判为无漂移；修复后应检出 1 丢失 1 新增
    assert numeric_diff("价格 5,000", "价格 50") == (1, 1, 1)
    assert numeric_diff("价格 5,000", "价格 5001") == (1, 1, 1)
