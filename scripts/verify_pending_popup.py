"""R271 弹窗的浏览器实测（CDP 直连，不装 playwright Python 包）。

【为什么用 CDP 而不是 playwright】
playwright 的 Python 包在本机下载 42.9MB 反复超时（实测两次），
但 Chromium 二进制早就在（ms-playwright/chromium-1254）。
直接开 --remote-debugging-port 再用 websocket 发 CDP 命令即可，
依赖更少、启动更快。

【实测踩坑（都记在这，避免后人重踩）】
① **导航后必须等 loadEventFired 再 evaluate**：直接 sleep 后 evaluate
   拿到的是旧文档上下文/半加载状态，会把「弹窗已正常弹出」误报 FAIL。
   早退式 evaluate 还会打断导航。
② **元素级事件监听抓不到**：用 document 级打桩监听 click/keydown，
   抓不到 `$('#pdClose').addEventListener('click')` 这类元素级监听 ——
   「没抓到」不等于「没发生」。要抓调用就**包函数**。
③ **不要在导航后立刻 evaluate 轮询**：早退 evaluate 会与导航竞争。
   稳妥做法是 navigate → 等 load → sleep 3s → 再开始查。
④ **Chromium 会继承上一轮的 sessionStorage**（session restore）：
   实测即使 profile 目录是全新的，`pdAutoPopped`/`kbRead_today` 仍带着
   上一次的值 → 自动弹窗被「正确地」跳过 → 误报 FAIL。
   脚本会检测到并**清空 sessionStorage 后重载**，等价于新用户首访。
⑤ **断言里的条数不要写死**：写死会随清单增删而漂移（实测移除已完成的
   P9 后，写死的 9 就对不上）。本脚本从 `PD.items.length` 实时取。
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

CHROME = os.path.expanduser(
    r"~/AppData/Local/ms-playwright/chromium-1254/chrome-win64/chrome.exe")
PORT = 9339
URL = "http://127.0.0.1:18888/"
OUT = r"D:\douyin-knowledge\output\pending-popup.png"
ROOT_DEC = __import__("pathlib").Path(
    r"D:\douyin-knowledge")   # 仅用于测试后清理决策文件


def http_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    if not os.path.exists(CHROME):
        print(f"FAIL: 找不到 Chromium：{CHROME}")
        return 2
    profile = os.path.join(os.environ.get("TEMP", "/tmp"),
                           "r271-v-" + str(int(time.time() * 1000)))
    shutil.rmtree(profile, ignore_errors=True)
    proc = subprocess.Popen([
        CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
        f"--user-data-dir={profile}", "--no-first-run",
        "--no-default-browser-check", "--disable-gpu",
        "--hide-scrollbars", "--window-size=1440,1100", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                http_json(f"http://127.0.0.1:{PORT}/json/version", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
        import websocket
        tabs = http_json(f"http://127.0.0.1:{PORT}/json/list")
        page = next(t for t in tabs if t["type"] == "page")
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=40)
        _id = [0]

        def cmd(method, params=None):
            _id[0] += 1
            my = _id[0]
            ws.send(json.dumps({"id": my, "method": method,
                                "params": params or {}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == my:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg.get("result", {})

        def js(expr):
            r = cmd("Runtime.evaluate", {
                "expression": expr, "returnByValue": True, "awaitPromise": True})
            if r.get("exceptionDetails"):
                raise RuntimeError(r["exceptionDetails"].get("text"))
            return r["result"].get("value")

        cmd("Page.enable")
        cmd("Runtime.enable")

        # 导航：自己发并等 loadEventFired（踩坑①）
        _nid = [0]

        def navigate_wait():
            _nid[0] += 1
            ws.send(json.dumps({"id": 80000 + _nid[0], "method": "Page.navigate",
                                "params": {"url": URL}}))
            deadline = time.time() + 40
            while time.time() < deadline:
                msg = json.loads(ws.recv())
                if msg.get("method") == "Page.loadEventFired":
                    return True
            return False

        loaded = navigate_wait()
        time.sleep(3.0)   # 踩坑③：等首屏 JS 与 /api/pending 回来

        # 【实测踩坑④】Chromium 会做 session restore，把**上一轮运行**的
        # sessionStorage 带进来（实测 kbRead_today='143'、
        # pdAutoPopped='1' 都是上一轮的值，尽管 profile 目录是新的）。
        # 结果：自动弹窗被正确地跳过 → 误报「弹窗没自动弹出」。
        # 判据：自动弹窗是「本次会话首次」的正常行为，测试必须模拟首次。
        # 做法：导航后**立刻清空 sessionStorage** 再重载，等价于新用户首访。
        _stale = js("(() => { try { return sessionStorage.getItem('pdAutoPopped'); }"
                    " catch(e) { return 'ERR'; } })()")
        if _stale:
            print(f"  NOTE: 检测到继承的 sessionStorage({_stale})，清空后重载以模拟首访")
            js("sessionStorage.clear()")
            loaded = navigate_wait()
            time.sleep(3.0)

        # 期望条数**从清单实时读**，不写死 —— 写死会随清单增删而漂移
        # （实测：本轮移除已完成的 P9 后，写死的 9 就对不上了）。
        N_EXPECT = js("""
        (() => { try { return (typeof PD !== 'undefined') ? PD.items.length : 0; }
          catch(e) { return 0; } })()
        """)

        results = []

        def check(name, ok, detail=""):
            results.append((name, bool(ok), detail))

        # ① 弹窗自动弹出
        st = js("""
        (() => { const m = document.getElementById('pdModal');
          const l = document.getElementById('pdLead');
          return {
            modalOn: !!(m && m.classList.contains('on')),
            listLen: document.querySelectorAll('#pdList .pd-item').length,
            badge: (document.getElementById('pdCount')||{}).textContent,
            leadH: l ? Math.round(l.getBoundingClientRect().height) : -1,
            checked: Array.from(document.querySelectorAll(
              '#pdList .pd-item')).map(el => el.querySelectorAll(
              'input[type=radio]:checked').length),
            recMarked: Array.from(document.querySelectorAll(
              '#pdList .pd-item')).every(el => { const c = el.querySelector(
              'input[type=radio]:checked'); if(!c) return false;
              return !!c.closest('.pd-opt').querySelector('.pd-rec'); }),
            entry: document.querySelectorAll('#pdEntryBox .pd-item').length,
            storage: sessionStorage.getItem('pdAutoPopped'),
          }; })()
        """)
        check("页面 loadEventFired", loaded)
        check("弹窗自动弹出", st["modalOn"], f"storage={st['storage']}")
        check(f"渲染事项数={N_EXPECT}", st["listLen"] == N_EXPECT,
              f"实际 {st['listLen']}")
        check("每项恰好 1 个默认选中",
              st["checked"] and all(c == 1 for c in st["checked"]),
              str(st["checked"]))
        check("默认选中项均带「推荐」标记", st["recMarked"])
        check("说明行高度正常（>20px）", st["leadH"] > 20, f"{st['leadH']}px")
        check(f"顶栏角标={N_EXPECT}", st["badge"] == str(N_EXPECT),
              f"实际 {st['badge']}")
        check(f"今日关注入口卡片 {N_EXPECT} 项", st["entry"] == N_EXPECT,
              f"实际 {st['entry']}")

        # ② 「全部采纳推荐」不破坏渲染
        js("document.getElementById('pdAdoptAll').click()")
        time.sleep(0.8)
        n2 = js("document.querySelectorAll('#pdList .pd-item').length")
        check("「全部采纳推荐」不破坏渲染", n2 == N_EXPECT, f"实际 {n2}")

        # ③ 「稍后再说」能关掉弹窗
        js("document.getElementById('pdClose').click()")
        time.sleep(0.6)
        closed = js("!document.getElementById('pdModal')"
                    ".classList.contains('on')")
        check("「稍后再说」可关闭弹窗", closed)

        # ④ 顶栏铃铛能重新打开
        js("document.getElementById('btnPending').click()")
        time.sleep(1.5)
        reopened = js("document.getElementById('pdModal')"
                      ".classList.contains('on')")
        check("顶栏铃铛可重新打开弹窗", reopened)

        # ⑤ 端到端：改选第一项的**非推荐**选项 → 保存 → 验证真的落盘
        # 【为什么单独测这条】前面全是「渲染对不对」，这条测的是
        # 「用户的选择能不能真的留下来」——弹窗的全部价值就在这一下。
        # 落盘文件是 config/state/pending_decisions.json（侧车，不进生产库）。
        _first_id = js("(typeof PD !== 'undefined' && PD.items.length) "
                       "? PD.items[0].id : ''")
        _nonrec = js("""
        (() => { try {
          const it = (typeof PD !== 'undefined') ? PD.items[0] : null;
          if (!it) return '';
          const o = (it.options||[]).find(x => !x.recommended);
          return o ? o.key : '';
        } catch(e) { return ''; } })()
        """)
        if _first_id and _nonrec:
            # 选中该非推荐项
            js(f"""
            (() => {{
              const inp = document.querySelector(
                '#pdList input[name="pd_{_first_id}"][value="{_nonrec}"]');
              if (inp) {{ inp.checked = true;
                inp.dispatchEvent(new Event('change', {{bubbles:true}})); }}
              return 'ok';
            }})()
            """)
            time.sleep(0.4)
            # 点「保存选择」
            js("document.getElementById('pdSave').click()")
            time.sleep(2.5)
            _after = js("""
            (() => { try {
              const it = (typeof PD !== 'undefined') ? PD.items[0] : null;
              return { decided: it ? it.decided : null,
                       key: it ? it.chosen_key : null,
                       pending: (typeof PD !== 'undefined')
                         ? PD.items.filter(x => !x.decided).length : -1 };
            } catch(e) { return {}; } })()
            """)
            check("改选非推荐项后保存 → 该项标记为已决",
                  _after.get("decided") is True,
                  f"{_first_id} decided={_after.get('decided')}")
            check("保存后未决数减 1",
                  _after.get("pending") == N_EXPECT - 1,
                  f"实际 {_after.get('pending')}（期望 {N_EXPECT - 1}）")
            # 服务端回读，确认真的写进了文件
            _srv = json.loads(urllib.request.urlopen(
                "http://127.0.0.1:18888/api/pending", timeout=20).read())
            _hit = [i for i in _srv["items"] if i["id"] == _first_id]
            check("服务端回读：决策已落盘",
                  bool(_hit) and _hit[0]["decided"] is True
                  and _hit[0]["chosen_key"] == _nonrec,
                  f"{_first_id} → {_hit[0]['chosen_key'] if _hit else '缺失'}")
            check("服务端未决数同步减 1",
                  _srv["pending"] == N_EXPECT - 1,
                  f"实际 {_srv['pending']}")
            # 清理：还原为未决，避免污染用户环境
            _dec = ROOT_DEC / "config" / "state" / "pending_decisions.json"
            if _dec.exists():
                _dec.unlink()
        else:
            check("端到端落盘测试前置条件（首项 + 非推荐选项）", False,
                  f"id={_first_id!r} nonrec={_nonrec!r}")

        # 截图（打开状态下）
        shot = cmd("Page.captureScreenshot", {"format": "png"})
        with open(OUT, "wb") as f:
            f.write(base64.b64decode(shot["data"]))

        ok = all(v for _, v, _ in results)
        for name, v, detail in results:
            print(f"  {'PASS' if v else 'FAIL'} {name}"
                  + (f" — {detail}" if detail and not v else ""))
        print(f"\n截图：{OUT}")
        print("浏览器实测：" + ("全部通过" if ok else "有失败项"))
        return 0 if ok else 1
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
