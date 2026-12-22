"""R295：控制台页面截图工具（playwright + 本机已装 Chromium，零新增依赖）。

【为什么指定 executable_path】
playwright 的 Python 包在本机下载 42.9MB 反复超时（实测两次，见
scripts/verify_pending_popup.py 头注），但 Chromium 二进制早就在
（~/AppData/Local/ms-playwright/chromium-1254）。playwright 默认去找
自己版本号的浏览器（这里没有），故显式传 executable_path。

【实测踩坑（继承自 verify_pending_popup.py）】
① 导航后必须等 load 事件再 evaluate；
② Chromium 会继承上一轮的 session/localStorage（session restore）
   → 本脚本每次用**全新 context**，并显式清 localStorage 模拟首次访问
   （外观设置默认值、已读水位线都归零）。

用法：
  python scripts/shot_console.py <out.png> [--tab today] [--dark]
                             [--w 1600] [--h 1150] [--full]
                             [--click "#id"] [--wait 3]
"""
from __future__ import annotations

import json
import os
import sys

CHROME = os.path.expanduser(
    r"~/AppData/Local/ms-playwright/chromium-1254/chrome-win64/chrome.exe")
URL = "http://127.0.0.1:18888/"


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    out = args[0]
    tab = "today"
    dark = False
    width, height = 1600, 1150
    full = False
    click = ""
    wait = 3.0
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--tab":
            i += 1; tab = args[i]
        elif a == "--dark":
            dark = True
        elif a == "--w":
            i += 1; width = int(args[i])
        elif a == "--h":
            i += 1; height = int(args[i])
        elif a == "--full":
            full = True
        elif a == "--click":
            i += 1; click = args[i]
        elif a == "--wait":
            i += 1; wait = float(args[i])
        i += 1

    if not os.path.exists(CHROME):
        print(f"FAIL: 找不到 Chromium：{CHROME}")
        return 2
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    # R295 修正（2026-12-22）：⚠ 别用「goto → evaluate 清 storage → 再 goto」
    # 来模拟首次访问。第二次导航会把第一次的 6 个并发 API 请求全部中止
    # （ERR_ABORTED），服务端还在处理时浏览器又发起第二轮，Windows 上
    # 同一端口的瞬时连接数超过 listen backlog（request_queue_size 默认 5）
    # 会被直接 RST → ERR_CONNECTION_REFUSED → 页面显示「最近入库读取失败」。
    # 实测：加并发轮询时同样的双 goto 完全正常（36/36 成功）→ 是竞态，
    # 不是接口缺陷。
    #
    # ⚠ 另一处踩坑：``ctx.add_init_script`` 写 localStorage **不生效**——
    # init script 在文档创建前跑，此时 origin 还没建立，写入抛错被
    # catch 吞掉（实测 localStorage 读回 None，暗色模式从来没生效过）。
    # 正解是 ``storage_state``：在 context 创建时就带上 origin 的
    # localStorage，全程零额外导航。
    storage_state = {"cookies": [], "origins": []}
    if dark:
        storage_state["origins"].append({
            "origin": "http://127.0.0.1:18888",
            "localStorage": [{
                "name": "kbAppearance",
                "value": json.dumps({"theme": "dark", "density": "cozy",
                                     "motion": "on", "glass": "std"}),
            }],
        })

    from playwright.sync_api import sync_playwright
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=CHROME,
                                    args=["--disable-gpu", "--hide-scrollbars"])
        ctx = browser.new_context(viewport={"width": width, "height": height},
                                  device_scale_factor=1,
                                  storage_state=storage_state)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}")
                if m.type == "error" else None)
        page.goto(URL, wait_until="load")
        page.wait_for_timeout(int(wait * 1000))

        if tab and tab != "today":
            page.evaluate(f"() => switchTab({tab!r})")
            page.wait_for_timeout(2000)
        if click:
            ok = page.evaluate(
                "(sel) => { const e = document.querySelector(sel);"
                " if (e) e.click(); return !!e; }", click)
            page.wait_for_timeout(1500)
            print(f"click {click} -> {ok}")

        page.screenshot(path=out, full_page=full)
        # R296（S3）：截图工具自己必须能承认失败。
        # 之前 --dark 静默失效（localStorage 没写进去），截图仍是浅色而
        # 脚本退出码 0 —— 我差点据此报「暗色主题坏了」。这里回读实际
        # 主题类与关键元素，对不上就**非 0 退出**。
        theme_cls = page.evaluate(
            "() => document.documentElement.className || ''")
        is_dark = "theme-dark" in theme_cls
        if dark and not is_dark:
            errors.append("SELFCHECK FAIL: --dark 请求了暗色主题，"
                          f"但 html.className={theme_cls!r} 里没有 theme-dark")
        recent_txt = page.evaluate(
            "() => (document.querySelector('#recentList') || {}).innerText || ''")
        if tab == "today" and "读取失败" in recent_txt:
            errors.append("SELFCHECK FAIL: 最近入库显示读取失败")
        browser.close()
    print(f"OK {out} tab={tab} dark={dark} size={width}x{height} "
          f"theme_dark={is_dark} errors={errors[:5]}")
    if any(e.startswith("SELFCHECK FAIL") for e in errors):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
