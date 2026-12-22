"""R286：抖音页面内二维码取图子进程（只由 venv Python 执行）。

设计边界
--------
* 独立登录 profile：不抢采集 profile 的锁；扫码成功后再在锁内把 Cookie 写回采集 profile。
* 输出只走 stdout 的 JSON 行：qr / status / success / failed。
* 不输出任何 Cookie 值；页面只拿二维码 PNG 与状态文字。
* 二维码来源顺序：img.src（data URI / http）-> 元素截图；全页截图不作为二维码来源。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "douyin-favorites-to-knowledge" / "src"
for _p in (str(SRC), str(ROOT / "douyin-favorites-to-knowledge")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PIL import Image  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from douyin_favorites_knowledge.browser_collector import (  # noqa: E402
    SESSION_COOKIE_NAMES, STEALTH_INIT_SCRIPT,
)
from douyin_favorites_knowledge.core_bridge import profile_lock  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]
LOGIN_URLS = [
    "https://www.douyin.com/",
    "https://sso.douyin.com/",
    "https://www.douyin.com/search/%E7%83%AD%E9%97%A8",
]
QR_SELECTORS = [
    '#douyin_login_comp_scan_code_qrcode img',
    '#douyin_login_comp_scan_code img',
    'img[src^="data:image"]',
    'img[src*="qrcode"]',
    '[class*="qrcode"] img',
    '[class*="scan-code"] img',
    'canvas',
    '[class*="qrcode"] canvas',
    '[class*="scan-code"] canvas',
]


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def to_png(raw: bytes) -> bytes | None:
    """统一转 PNG；小于 500 字节的几乎肯定是占位图或空白截图。"""
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="PNG")
        out = buf.getvalue()
        return out if len(out) > 500 else None
    except Exception:
        return None


def launch_context(pw, profile: str, *, headless: bool):
    """与采集侧一致：chrome -> msedge -> 自带 chromium，谁可用用谁。"""
    last_exc = None
    for channel in ("chrome", "msedge", None):
        kwargs = {
            "user_data_dir": profile,
            "headless": headless,
            "viewport": {"width": 1280, "height": 800},
            "locale": "zh-CN",
            "args": ARGS,
            "ignore_default_args": ["--enable-automation"],
        }
        if channel:
            kwargs["channel"] = channel
        try:
            return pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 逐个尝试本机浏览器
            last_exc = exc
    raise RuntimeError(f"no browser available: {type(last_exc).__name__}")


def grab_qr(page) -> bytes | None:
    """img.src 优先，元素截图兜底；任一选择器命中即返回。"""
    for selector in QR_SELECTORS:
        try:
            loc = page.locator(selector)
            count = min(loc.count(), 5)
        except Exception:
            continue
        for i in range(count):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                src = str(el.get_attribute("src") or "")
                if src.startswith("data:image") and "," in src:
                    png = to_png(base64.b64decode(src.split(",", 1)[1]))
                    if png:
                        return png
                elif src.startswith(("http://", "https://")):
                    req = urllib.request.Request(src, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        png = to_png(resp.read())
                    if png:
                        return png
                # canvas 或没有可用 src 的元素：截图当前渲染结果
                png = to_png(el.screenshot(timeout=5000))
                if png:
                    return png
            except Exception:
                continue
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--login-profile", required=True)
    ap.add_argument("--collection-profile", required=True)
    ap.add_argument("--timeout", type=int, default=290)
    args = ap.parse_args()

    deadline = time.time() + max(30, args.timeout)
    emit({"type": "status", "detail": "正在打开抖音登录页"})

    try:
        with sync_playwright() as pw:
            login_profile = str(Path(args.login_profile).resolve())
            Path(login_profile).mkdir(parents=True, exist_ok=True)
            # 抖音对纯 headless 会出验证码中间页；登录上下文必须有头。
            ctx = launch_context(pw, login_profile, headless=False)
            ctx.add_init_script(STEALTH_INIT_SCRIPT)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                png = None
                for url in LOGIN_URLS:
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    except Exception:
                        continue
                    scan_until = min(time.time() + 12, deadline)
                    while time.time() < scan_until:
                        png = grab_qr(page)
                        if png:
                            break
                        page.wait_for_timeout(1000)
                    if png:
                        break

                if png is None:
                    emit({"type": "failed", "detail": "页面内未找到二维码，请改用本机窗口"})
                    return 2

                emit({"type": "qr", "data": base64.b64encode(png).decode("ascii")})
                emit({"type": "status", "detail": "二维码已生成，请用抖音 App 扫码"})

                cookies: list[dict] = []
                while time.time() < deadline:
                    cookies = ctx.cookies("https://www.douyin.com")
                    if any(c.get("name") in SESSION_COOKIE_NAMES and c.get("value")
                           for c in cookies):
                        break
                    if "verify" in page.url or "captcha" in page.url:
                        emit({"type": "failed", "detail": "需要安全验证，请改用本机窗口"})
                        return 3
                    page.wait_for_timeout(2000)
                else:
                    emit({"type": "failed", "detail": "扫码等待超时，请重试"})
                    return 3

                # 只在锁内打开采集 profile；锁拿不到就明确失败，绝不硬抢。
                with profile_lock(args.collection_profile, blocking=True, timeout=60):
                    target = launch_context(
                        pw, str(Path(args.collection_profile).resolve()), headless=True)
                    try:
                        target.add_cookies(cookies)
                    finally:
                        target.close()
                emit({"type": "success", "detail": "登录成功，凭证已写入采集 profile"})
                return 0
            finally:
                ctx.close()
    except Exception as exc:
        emit({"type": "failed", "detail": "登录失败：" + type(exc).__name__})
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
