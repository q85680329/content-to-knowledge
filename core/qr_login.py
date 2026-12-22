"""控制台扫码登录（R283）：一次性令牌 + 只在本机执行，不回传任何 Cookie。

安全边界
--------
* 令牌随机 8 位、5 分钟有效、一机一码；二维码接口必须带令牌。
* 抖音/B站的登录态只保存在本机原有凭证位置；页面只拿「等待 / 成功 / 失败」。
* 不提供远程注入 Cookie、不打印 SESSDATA、不绕过人工扫码。
* LAN 无密码模式下，任何同网段设备都能**发起**登录请求，但必须本人手机
  扫码确认才生效；这是刻意保留的人工闸门。

抖音两种模式（R286）：
* ``douyin_start()``：保留本机有头窗口降级，继续复用采集 profile。
* ``douyin_inline_start()``：独立登录 profile + venv Playwright 子进程取二维码
  （img.src 优先、元素截图兜底），页面直接显示；扫码成功后在 profile 锁内
  把 Cookie 写回采集 profile。子进程不输出任何 Cookie 值。
"""
from __future__ import annotations

import base64
import io  # noqa: F401  - 保留给旧导入方，生成 PNG 已移到 venv 子进程
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
# 控制台实际由基础 Python311 运行（venv pythonw 只是转发器），那边没有
# qrcode / playwright。二维码与抖音登录都交给 venv 子进程，不污染控制台解释器。
VENV_PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
QR_WORKER = ROOT / "scripts" / "douyin_qr_worker.py"
LOGIN_PROFILE = ROOT / "config" / "state" / "douyin-login-profile"
QR_CODE = (
    "import qrcode,sys,io;"
    "b=io.BytesIO();qrcode.make(sys.argv[1]).save(b,format='PNG');"
    "sys.stdout.buffer.write(b.getvalue())"
)
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

TTL = 300
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
REFERER = "https://www.bilibili.com/"


@dataclass
class _Session:
    platform: str
    created: float = field(default_factory=time.time)
    status: str = "waiting"
    detail: str = ""
    qr_url: str = ""
    qr_key: str = ""
    png: bytes = b""
    done: bool = False
    mode: str = ""
    proc: Any = None


_SESSIONS: dict[str, _Session] = {}
_LOCK = threading.Lock()


def _cleanup() -> None:
    now = time.time()
    for key in [k for k, v in _SESSIONS.items() if now - v.created > TTL]:
        _SESSIONS.pop(key, None)


def _new(platform: str) -> tuple[str, _Session]:
    _cleanup()
    token = secrets.token_urlsafe(8)
    sess = _Session(platform=platform)
    with _LOCK:
        _SESSIONS[token] = sess
    return token, sess


def get(token: str, platform: str) -> _Session | None:
    with _LOCK:
        sess = _SESSIONS.get(str(token or ""))
    if sess is None or sess.platform != platform or time.time() - sess.created > TTL:
        return None
    return sess


def _bili_api(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data


def bili_start() -> dict:
    """生成 B站二维码；只返回一次性令牌与图片，不返回凭证。"""
    gen = _bili_api(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
    data = gen.get("data") or {}
    qr_url, qr_key = data.get("url", ""), data.get("qrcode_key", "")
    if not qr_url or not qr_key:
        raise RuntimeError("生成二维码失败")
    proc = subprocess.run(
        [str(VENV_PY), "-c", QR_CODE, qr_url],
        capture_output=True, timeout=30,
    )
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        raise RuntimeError("二维码图片生成失败")
    token, sess = _new("bili")
    sess.qr_url, sess.qr_key, sess.png = qr_url, qr_key, proc.stdout
    return {"token": token, "expires_in": TTL}


def bili_poll(token: str) -> dict:
    sess = get(token, "bili")
    if sess is None:
        return {"status": "expired", "detail": "二维码已过期，请重新生成"}
    if sess.done:
        return {"status": sess.status, "detail": sess.detail}
    import bilibili_import as bi
    url = ("https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
           f"?qrcode_key={urllib.parse.quote(sess.qr_key, safe='')}")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            cookie_header = resp.headers.get("Set-Cookie", "")
            poll = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 网络失败不判登录失败
        return {"status": "waiting", "detail": f"轮询暂失败：{type(exc).__name__}"}
    code = ((poll.get("data") or {}).get("code"))
    if code == 0:
        sessdata = re.search(r"SESSDATA=([^;\s]+)", cookie_header)
        if not sessdata:
            sess.status, sess.detail, sess.done = "failed", "扫码成功但未拿到凭证", True
        else:
            try:
                bi.save_credential(sessdata.group(1))
                sess.status, sess.detail = "success", "登录成功，凭证已加密保存"
            except Exception as exc:  # noqa: BLE001
                sess.status, sess.detail = "failed", f"保存凭证失败：{type(exc).__name__}"
            sess.done = True
    elif code == 86038:
        sess.status, sess.detail, sess.done = "expired", "二维码已失效，请重新生成", True
    elif code == 86039:
        sess.status = "waiting"
        sess.detail = "已扫码，请在手机上确认"
    else:
        sess.status = "waiting"
        sess.detail = "等待扫码"
    return {"status": sess.status, "detail": sess.detail}


def douyin_start() -> dict:
    """拉起既有有头登录窗口；页面轮询线程结果，不另开浏览器抢 profile。"""
    token, sess = _new("douyin")

    def worker() -> None:
        try:
            env = os.environ.copy()
            env.setdefault("DOUYIN_FAVORITES_CONFIG", str(ROOT / "config" / "config.json"))
            env.setdefault("DOUYIN_FAVORITES_PROFILE_DIR", str(ROOT / "profile"))
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [str(VENV_PY), "-m", "douyin_favorites_knowledge.cli", "login"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=TTL - 10,
                creationflags=flags,
            )
            ok = (proc.returncode == 0
                  and "authenticated" in (proc.stdout or ""))
            sess.status = "success" if ok else "failed"
            sess.detail = ("登录成功，浏览器会话已保存" if ok
                           else "登录未完成或超时，请在本机重试")
        except Exception as exc:  # noqa: BLE001
            sess.status, sess.detail = "failed", f"登录失败：{type(exc).__name__}"
        finally:
            sess.done = True

    threading.Thread(target=worker, name="qr-douyin-login", daemon=True).start()
    return {"token": token, "expires_in": TTL,
            "detail": "已在本机打开抖音登录窗口，请在窗口内扫码"}


def _watch_douyin_worker(proc: Any, sess: _Session) -> None:
    """消费子进程 JSON 行；任何失败都只写状态文字，不回传 Cookie。"""
    try:
        for raw in iter(proc.stdout.readline, ""):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            with _LOCK:
                if sess.done:
                    continue
                kind = str(ev.get("type") or "")
                if kind == "qr":
                    try:
                        sess.png = base64.b64decode(str(ev.get("data") or ""))
                    except Exception:  # noqa: BLE001 - 坏 base64 不当成功
                        sess.png = b""
                    sess.detail = "二维码已生成，请用抖音 App 扫码"
                elif kind == "status":
                    sess.detail = str(ev.get("detail") or sess.detail)
                elif kind == "success":
                    sess.status, sess.detail, sess.done = (
                        "success", str(ev.get("detail") or "登录成功"), True)
                elif kind == "failed":
                    sess.status, sess.detail, sess.done = (
                        "failed", str(ev.get("detail") or "登录失败"), True)
        proc.wait(timeout=5)
        with _LOCK:
            if not sess.done:
                sess.status, sess.detail, sess.done = (
                    "failed", "登录进程退出，未收到成功信号", True)
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            if not sess.done:
                sess.status, sess.detail, sess.done = (
                    "failed", f"登录进程异常：{type(exc).__name__}", True)


def douyin_inline_start() -> dict:
    """页面内二维码：独立 profile 取图，成功后写回采集 profile。"""
    token, sess = _new("douyin")
    sess.mode = "inline"
    sess.detail = "正在打开抖音登录页…"
    env = os.environ.copy()
    env.setdefault("DOUYIN_FAVORITES_CONFIG", str(ROOT / "config" / "config.json"))
    env.setdefault("DOUYIN_FAVORITES_PROFILE_DIR", str(ROOT / "profile"))
    cmd = [
        str(VENV_PY), str(QR_WORKER),
        "--login-profile", str(LOGIN_PROFILE),
        "--collection-profile", str(ROOT / "profile"),
        "--timeout", str(TTL - 10),
    ]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        sess.status, sess.detail, sess.done = (
            "failed", f"启动登录进程失败：{type(exc).__name__}", True)
        return {"token": token, "expires_in": TTL, "mode": "inline",
                "detail": sess.detail}
    sess.proc = proc
    threading.Thread(
        target=_watch_douyin_worker, args=(proc, sess),
        name="qr-douyin-inline", daemon=True,
    ).start()
    return {"token": token, "expires_in": TTL, "mode": "inline",
            "detail": "正在获取二维码…"}


def cancel_douyin(token: str) -> dict:
    """关闭弹窗或降级到本机窗口时终止取图进程，避免迟到写回。"""
    sess = get(token, "douyin")
    if sess is None:
        return {"ok": False, "detail": "登录请求不存在或已过期"}
    with _LOCK:
        proc = sess.proc
        sess.proc = None
        if not sess.done:
            sess.status, sess.detail, sess.done = "failed", "已取消", True
    if proc is not None and proc.poll() is None:
        # venv python.exe 只是转发器，terminate() 只杀外壳，真正跑 Playwright 的
        # 是它的子进程；Windows 必须按进程树结束，否则浏览器会残留。
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return {"ok": True, "detail": "已取消"}
            except Exception:  # noqa: BLE001 - 落后走单进程终止
                pass
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001 - 进程已退出属正常竞态
            pass
    return {"ok": True, "detail": "已取消"}


def douyin_poll(token: str) -> dict:
    sess = get(token, "douyin")
    if sess is None:
        return {"status": "expired", "detail": "登录请求已过期，请重试"}
    return {"status": sess.status, "detail": sess.detail,
            "qr_ready": bool(sess.png), "mode": sess.mode}
