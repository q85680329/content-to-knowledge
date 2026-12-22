#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""账号状态探针：只给控制台展示，绝不输出 Cookie / SESSDATA 等凭证值。

口径
----
- 抖音：等价调用 ``douyin.cmd status`` 的虚拟环境 CLI（无头浏览器已保存会话），
  读 JSON 里的 ``status`` 字段；``authenticated`` 才算正常，其余按失效/未知处理。
  绕开 .cmd 是为了避开 cmd.exe 的引号/编码坑，行为与 douyin.cmd 完全一致。
- B站：读 DPAPI 密文文件是否存在，再用已存凭证请求 nav 接口校验；
  只回传「可用 / 失效 / 未知」，不回传凭证内容。
- 结果缓存 10 分钟，避免控制台 30 秒轮询反复开浏览器、抢采集 profile 锁。
- ``force=True`` 手动重检；仍受进程锁保护，不会并发探测。

用法
----
  from core.account_status import snapshot
  data = snapshot()             # 读缓存或探测
  data = snapshot(force=True)   # 手动重检
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

CACHE = ROOT / "config" / "state" / "account-status.json"
LOG_DIR = ROOT / "logs"
DOUYIN_CMD = ROOT / "douyin.cmd"
DOUYIN_PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
BILI_CRED = ROOT / "config" / "state" / ".bili_cred.enc"

TTL_SECONDS = 600
_STATUS_RE = re.compile(r'"status"\s*:\s*"(authenticated|login_required|logged_out)"')

COMMANDS = {
    "douyin": r"cd /d/douyin-knowledge && douyin.cmd login",
    "bili": (r"cd /d/douyin-knowledge && "
             r".\douyin-favorites-to-knowledge\.venv\Scripts\python.exe "
             r"scripts\bilibili_import.py --relogin --favorites 600"),
}

_LABELS = {
    "ok": "正常",
    "invalid": "需要重新登录",
    "unknown": "检测失败（未确认）",
}

_LOGIN_MARKERS = (
    "登录失效", "登录已过期", "登录已失效", "login_required",
    "二维码已失效", "扫码超时", "未登录", "请先登录",
)

_LOCK = threading.Lock()


class _NullStream(io.StringIO):
    def reconfigure(self, *args, **kwargs):  # noqa: D401 - pythonw 兜底
        return None


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _row(key: str, name: str, status: str, detail: str, checked_at: str) -> dict:
    return {
        "key": key,
        "name": name,
        "status": status,
        "label": _LABELS.get(status, "未知"),
        "detail": detail,
        "checked_at": checked_at,
        "command": COMMANDS[key],
    }


def parse_douyin_status(text: str) -> tuple[str, str]:
    """把 status 命令输出归一成 (status, detail)。不解析任何会话内容。"""
    m = _STATUS_RE.search(text or "")
    if m:
        value = m.group(1)
        if value == "authenticated":
            return "ok", "浏览器会话有效，可自动拉取抖音收藏"
        return "invalid", "登录态已失效，需要重新登录"
    low = (text or "").lower()
    if "browser status check failed" in low or "timeout" in low:
        return "unknown", "浏览器忙或被占用，未能完成检测"
    return "unknown", "status 输出无法识别，未做结论"


def probe_douyin() -> dict:
    checked = _now()
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        env = os.environ.copy()
        env.update({
            "DOUYIN_FAVORITES_CONFIG": str(ROOT / "config" / "config.json"),
            "DOUYIN_FAVORITES_PROFILE_DIR": str(ROOT / "profile"),
            "HF_HUB_CACHE": str(ROOT / "models"),
        })
        proc = subprocess.run(
            [str(DOUYIN_PY), "-m", "douyin_favorites_knowledge.cli", "status"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=75,
            creationflags=flags,
        )
        text = "\n".join(x for x in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines() if x.strip())
        status, detail = parse_douyin_status(text)
    except subprocess.TimeoutExpired:
        status, detail = "unknown", "检测超时（浏览器可能被采集任务占用），稍后重试"
    except Exception as exc:  # noqa: BLE001
        status, detail = "unknown", f"检测失败：{type(exc).__name__}"
    return _row("douyin", "抖音收藏", status, detail, checked)


def parse_bili_nav(nav: dict | None, has_credential: bool) -> tuple[str, str]:
    """只认 nav 的 isLogin + mid；不接触、不回传 SESSDATA。"""
    if not has_credential:
        return "invalid", "尚未保存 B站凭证，首次需要扫码"
    data = (nav or {}).get("data") or {}
    if data.get("isLogin") and data.get("mid"):
        return "ok", "已存凭证可用，可自动拉取 B站收藏"
    return "invalid", "凭证已失效，需要重新扫码"


def probe_bili() -> dict:
    checked = _now()
    if not BILI_CRED.exists():
        status, detail = parse_bili_nav(None, False)
    else:
        old_out, old_err = sys.stdout, sys.stderr
        try:
            # pythonw 下 sys.stdout 可能是 None；bilibili_import 导入时
            # 直接调 reconfigure，先塞哑流，恢复在 finally 里做。
            if sys.stdout is None or not hasattr(sys.stdout, "reconfigure"):
                sys.stdout = _NullStream()
            if sys.stderr is None or not hasattr(sys.stderr, "reconfigure"):
                sys.stderr = _NullStream()
            import bilibili_import as bi

            sessdata = bi.load_credential()
            if not sessdata:
                status, detail = "invalid", "凭证文件损坏或解不开，需要重新扫码"
            else:
                nav = bi.BiliSession(sessdata).get_json(
                    "https://api.bilibili.com/x/web-interface/nav")
                status, detail = parse_bili_nav(nav, True)
        except Exception as exc:  # noqa: BLE001
            status, detail = "unknown", f"校验失败：{type(exc).__name__}（不打印凭证）"
        finally:
            sys.stdout, sys.stderr = old_out, old_err
    return _row("bili", "B站收藏", status, detail, checked)


def recent_alerts(limit: int = 5) -> list[dict]:
    """从日志尾部捞登录失效痕迹，给控制台「最近提醒」用。"""
    rows: list[dict] = []
    for name in ("startup_collect.log", "sync_alerts.log", "pipeline.log"):
        path = LOG_DIR / name
        if not path.exists():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                tail = deque(fh, maxlen=300)
        except OSError:
            continue
        for line in reversed(tail):
            text = line.strip()
            if not text:
                continue
            low = text.lower()
            if any(marker.lower() in low for marker in _LOGIN_MARKERS):
                rows.append({"source": name, "text": text[:240]})
                if len(rows) >= limit:
                    return rows
    return rows


def _wechat_enabled() -> bool:
    path = ROOT / "config" / "alert_channels.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return bool(str(data.get("serverchan_sendkey") or "").strip())
    except (OSError, ValueError, AttributeError):
        return False


def _read_cache() -> dict | None:
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - float(data.get("cached_at", 0)) > TTL_SECONDS:
        return None
    if "accounts" not in data:
        return None
    return data


def _write_cache(data: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def snapshot(force: bool = False) -> dict:
    """账号状态快照。默认 10 分钟缓存；force=True 手动重检。"""
    with _LOCK:
        if not force:
            cached = _read_cache()
            if cached:
                return cached
        douyin = probe_douyin()
        bili = probe_bili()
        data = {
            "cached_at": time.time(),
            "checked_at": _now(),
            "accounts": {douyin["key"]: douyin, bili["key"]: bili},
            "recent": recent_alerts(),
            "commands": COMMANDS,
            "channels": {
                "console": True,
                "wechat": _wechat_enabled(),
                "log": True,
            },
        }
        _write_cache(data)
        return data
