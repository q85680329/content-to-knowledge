"""R276：开机采集总入口的去重标记与登录失效提醒判据回归测试。

坑：B站正常日志里就有「复用已存凭证」，不能用「凭证」两个字判失效；
抖音 login_required 必须能被识别，否则开机采集失败后没有任何提醒。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline_daemon as daemon  # noqa: E402
from startup_collect_all import (  # noqa: E402
    bili_login_failed,
    douyin_login_failed,
)


def test_big_refresh_all_marker_suppresses_both_windows():
    """开机总入口成功后的 -all 哨兵要同时压住 12:30 和 21:30。"""
    assert daemon.big_refresh_marker_matches("2026-12-21-all", "2026-12-21-1230", "2026-12-21")
    assert daemon.big_refresh_marker_matches("2026-12-21-all", "2026-12-21-2130", "2026-12-21")
    # 单窗口旧值仍然有效（不能破坏既有行为）
    assert daemon.big_refresh_marker_matches("2026-12-21-1230", "2026-12-21-1230", "2026-12-21")
    # 别的日期不能误压
    assert not daemon.big_refresh_marker_matches("2026-12-20-all", "2026-12-21-1230", "2026-12-21")


def test_bili_login_failure_markers():
    """只在失败文本里识别凭证问题，正常输出不能误报。"""
    assert bili_login_failed("RuntimeError: nav 未返回 mid，无法列收藏夹（检查扫码是否成功）")
    assert bili_login_failed("二维码已失效，请重新 login")
    assert not bili_login_failed("复用已存凭证（DPAPI 密文；--relogin 可强制重扫）")
    assert not bili_login_failed("登录成功（凭证已 DPAPI 加密存储，明文不打印）")


def test_douyin_login_failure_markers():
    assert douyin_login_failed("ValueError: login is required; run the login command first")
    assert douyin_login_failed("抖音登录已过期")
    assert not douyin_login_failed("同步成功：新增接入 3 条新收藏")
