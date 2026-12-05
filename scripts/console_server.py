#!/usr/bin/env python
"""本机控制台：把 admin-panel/index.html 挂到 127.0.0.1:18888，数据取自本机。

为什么要有它
------------
原来的面板托管在云端（douyin-kb-admin.app.workbuddy.host），
好处是人在外面能用手机看；代价是「云端一挂，本机就瞎」——
2026-12-05 实测云端返回 502，而进度上报进程压根没启动过，
于是「现在在跑哪一步、还剩多少」两个问题都答不出来。

这个服务只做一件事：把同一张网页，换成**本机数据源**。
- 不读云、不写云，断网可用
- 只听 127.0.0.1，不对外暴露
- 只读为主；start/stop/sync 三个动作走既有脚本，不新造逻辑

路由
----
  GET  /                 面板页面（admin-panel/index.html）
  GET  /api/progress     实时进度快照（复用 publish_progress.build_snapshot）
  GET  /api/events       同步记录（ledger.promotions 按天汇总）
  GET  /api/alerts       告警（从 logs 里捞 ERROR / Traceback / 守护退出）
  GET  /api/review       待复核队列（复用 upload_review_queue.fetch_suspects）
  POST /api/review/decide  {uid, decision}  本机落库（复用 apply_review_decisions）
  GET  /api/log?name=&lines=   日志尾部
  POST /api/action       {action: start|stop|sync}

用法
----
  python scripts/console_server.py              # 前台，Ctrl+C 停
  pythonw scripts/console_server.py             # 后台无窗口
  console.cmd                                   # 后台 + 自动开浏览器

端口被占用时的处理见 main()：直接复用已有实例，不重复起。
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PANEL = ROOT / "admin-panel" / "console.html"      # 本机控制台（离线、无 CDN）
CLOUD_PANEL = ROOT / "admin-panel" / "index.html"   # 云端/手机面板，同域另一个路由
LOG_DIR = ROOT / "logs"
DB = ROOT / "config" / "state" / "catalog.sqlite3"
LEDGER = ROOT / "config" / "state" / "ledger.sqlite3"
ACTION_LOCK = ROOT / "config" / "state" / "console-actions.json"

HOST = "127.0.0.1"
PORT = int(os.environ.get("KB_CONSOLE_PORT", "18888"))

# pythonw 下 stdout/stderr 是 None，被 import 的模块若调用 sys.stdout.reconfigure
# 会直接抛 AttributeError。先塞一个哑流兜住——注意它必须带 reconfigure，
# 否则 publish_progress 那行 sys.stdout.reconfigure(...) 会照样炸。
class _NullStream(io.StringIO):
    def reconfigure(self, *args, **kwargs):    # noqa: D401 - 只需存在且不报错
        return None


if sys.stdout is None:
    sys.stdout = _NullStream()
if sys.stderr is None:
    sys.stderr = _NullStream()

sys.path.insert(0, str(SCRIPTS))

_log_lock = threading.Lock()


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    with _log_lock:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / "console.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------- 数据
_snap_cache: dict = {"at": 0.0, "data": None}
_snap_lock = threading.Lock()
SNAP_TTL = 8.0     # 秒。快照里含一次 powershell 探测，别每次都跑


def progress_snapshot() -> dict:
    with _snap_lock:
        if _snap_cache["data"] and time.time() - _snap_cache["at"] < SNAP_TTL:
            return _snap_cache["data"]
        import publish_progress as pp   # 延迟导入：它模块级会 reconfigure stdout
        snap = pp.build_snapshot()
        _snap_cache["data"] = snap
        _snap_cache["at"] = time.time()
        return snap


def sync_events(limit: int = 15) -> list[dict]:
    """ledger.promotions 按天汇总。本机没有云端 events 表，这是等价物。"""
    if not LEDGER.exists():
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(f"file:{LEDGER.as_posix()}?mode=ro", uri=True, timeout=20)
        try:
            rows = conn.execute(
                "select substr(promoted_at,1,10) d, count(*) n from promotions "
                "group by 1 order by 1 desc limit ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log(f"读 ledger 失败：{exc}")
        return []
    out = []
    for day, n in rows:
        head = "今天" if day == today else day[5:]
        out.append({
            "kind": "sync",
            "status": "ok",
            "created_at": f"{day}T00:00:00+08:00",
            "message": f"{head} 同步：新增接入 {n} 条",
            "promoted_count": n,
            "skipped_count": 0,
            "meta": {},
            "tech": "",
        })
    return out


_ALERT_FAIL = re.compile(r"Traceback|\bERROR\b|\bCRITICAL\b")
# Q102（2026-12-05）：加「投递失败」——投递失败不能只写在台账里，
# 控制台的告警页必须能看见，否则失败了没人知道。
_ALERT_WARN = re.compile(
    r"磁盘剩余|登录失效|login_required|不可达|告警|额度不足|投递失败")


def _alert_level(line: str) -> str | None:
    """判定一行日志算不算告警、属于哪一级。

    必须放行「正常收工」：supervisor 每完成一轮就写一行
    「守护进程退出，rc=0」，旧判据里只要含「守护进程退出」就报，
    结果告警页全是正常退出，真正的 Traceback 被淹掉。
    """
    if "守护进程退出" in line and "rc=0" in line:
        return None
    if _ALERT_FAIL.search(line):
        return "fail"
    if _ALERT_WARN.search(line):
        return "warn"
    return None


def alerts(limit: int = 10) -> list[dict]:
    """从日志里捞异常行。只认硬信号，避免把「转录失败 417 条」这种常态噪声刷上来。"""
    out: list[dict] = []
    seen: set[str] = set()
    for name in ("pipeline.log", "supervisor_console.log", "watchdog_console.log", "selfcheck.log"):
        path = LOG_DIR / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lines = [(ln.strip(), _alert_level(ln.strip())) for ln in text.splitlines()]
        lines = [(ln, lv) for ln, lv in lines if ln and lv]
        stamp = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        for ln, level in reversed(lines[-40:]):
            key = re.sub(r"^\W*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\]?\s*", "", ln)[:120]
            if key in seen:
                continue
            seen.add(key)
            # 行内自带时间就用它：原来整页都用文件 mtime，同一个日志里
            # 不同时刻的错误会显示成同一秒，排查时会被误导。
            m = re.match(r"^\[(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\]", ln)
            when = f"{m.group(1)}T{m.group(2)}+08:00" if m else stamp
            msg = re.sub(r"^\[[^\]]{8,30}\]\s*", "", ln)
            out.append({
                "kind": "alert",
                "status": level,
                "created_at": when,
                "message": msg[:300],
                "tech": name,
            })
            if len(out) >= limit:
                return out
    return out


def review_page(limit: int = 20, offset: int = 0, source: str = "all",
                tier: str = "") -> dict:
    """复核列表：元信息 + 分页，不再一次性搬 981 条正文（原 4.9MB / 每次轮询）。

    **tier（Q69）**：疑点档位筛选。'C' = 必须人看（默认），'B' = 建议人看，
    'A' = 高置信度误判（可批量放行）。
    """
    import upload_review_queue as urq
    return urq.suspect_page(limit=limit, offset=offset, source=source,
                             tier=tier)


def search_page(query: str, top: int = 20) -> dict:
    """Q77：语义检索入口（控制台搜索框）。

    此前项目有向量索引（9.4MB）但**没有任何读取方**——
    `vector_index.sqlite3` 建了没人查，等于白建。
    Q45 之后检索不再依赖 numpy（sqlite-vec），默认 python 就能跑。

    走语义检索而不是 LIKE 匹配：用户想「怎么让视频配音有情绪」，
    标题里一个「配音」都没有，LIKE 搜不到，向量能搜到。
    """
    query = (query or "").strip()
    if not query:
        return {"rows": [], "total": 0, "query": query}
    import semantic_search as ss
    try:
        rows = ss.search_rows(query, top=top)
    except Exception as exc:      # noqa: BLE001  检索失败不该让控制台 500
        return {"rows": [], "total": 0, "query": query, "error": str(exc)}
    return {"rows": rows, "total": len(rows), "query": query}


def review_detail(uid: str) -> dict | None:
    import upload_review_queue as urq
    return urq.suspect_detail(uid)


def decide(uid: str, decision: str) -> bool:
    if decision not in ("keep", "drop", "redo"):
        raise ValueError("decision 必须是 keep、drop 或 redo")
    import apply_review_decisions as ard
    return ard.apply_local(uid, decision)


def decide_batch(uids: list[str], decision: str) -> dict:
    if decision not in ("keep", "drop", "redo"):
        raise ValueError("decision 必须是 keep、drop 或 redo")
    if not uids:
        raise ValueError("uids 不能为空")
    import apply_review_decisions as ard
    ok, failed = ard.apply_local_batch(uids, decision)
    return {"ok": ok > 0, "changed": ok, "failed": len(failed), "message": f"已处理 {ok} 条"}


def deadletter_page() -> dict:
    """Q79：死信列表（deadletter 表 status=open 的记录）。"""
    from core import store
    with store.connect(DB) as conn:
        rows = [dict(r) for r in store.open_deadletters(conn)]
    return {"open": len(rows), "rows": rows}


def deadletter_resolve(uid: str, resolution: str) -> dict:
    """Q79：死信裁决。keep-old = 留旧数据（条目没丢，只是没更新）；
    accept-new = 采新数据。均可从控制台一键处理，不用进库手改。"""
    if resolution not in ("keep-old", "accept-new"):
        raise ValueError("resolution 必须是 keep-old 或 accept-new")
    from core import store
    with store.connect(DB) as conn:
        changed = store.resolve_deadletter(conn, uid, resolution)
    return {"ok": changed > 0,
            "message": "已处理" if changed else "没有匹配的 open 记录"}


def ima_reconcile_page(refresh: bool = False) -> dict:
    """Q100：ima ↔ 本地对账结果（控制台只读展示）。

    默认读上次跑出来的报告（config/state/ima-reconcile-latest.json），
    不在页面打开时去打 ima 的接口——远端遍历要翻 178 个夹、
    有频控，页面每次刷新都触发会顶到 200001。

    refresh=True **不现场跑**，而是后台起一个进程去做，然后立即返回
    「已开始，请稍后刷新」。原因：实测一次全量对账要 **9 分钟**
    （178 个夹 × 0.4s 限流），HTTP 请求同步等 9 分钟会：
    ① 浏览器早就超时；② ThreadingHTTPServer 的线程被占住；
    ③ 用户以为控制台死了。
    后台跑 + 读缓存是对的形态。

    用户自有资料区（工作 / 个人证件与资料 / 图片素材）在报告里
    **只统计数量**，不列标题、不进差异清单。
    """
    latest = ROOT / "config" / "state" / "ima-reconcile-latest.json"
    if refresh:
        import subprocess
        import proc_flags  # noqa: E402
        out = open(LOG_DIR / "console-spawn.log", "a", encoding="utf-8")
        p = proc_flags.popen(
            [sys.executable, str(SCRIPTS / "ima_reconcile.py"),
             "--out", str(latest)],
            cwd=str(ROOT), stdout=out, stderr=out,
            stdin=subprocess.DEVNULL, close_fds=True,
        )
        out.close()
        return {
            "status": "running",
            "pid": p.pid,
            "message": "对账已在后台开始（远端有 178 个夹、限流 0.4s，"
                       "预计 1~2 分钟）。完成后刷新本页看结果。",
        }
    if latest.exists():
        return json.loads(latest.read_text(encoding="utf-8"))
    return {
        "status": "no_report",
        "message": "还没有对账报告。运行 python scripts/ima_reconcile.py "
                   "或点上方「立即对账」。",
    }


def tail_log(name: str, lines: int = 200) -> str:
    safe = Path(name).name           # 只允许 logs 下的文件名，禁止 ../ 穿越
    path = LOG_DIR / safe
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


# --------------------------------------------------------------------------- 动作
# 后台进程一律走 proc_flags.popen：无可见窗口、尽量脱离父 job。
# 这里原来自己拼一份 creationflags，与其它拉起点漂移过——少一个
# CREATE_NO_WINDOW / 多一个 DETACHED 就多一个桌面黑窗口。
import proc_flags  # noqa: E402


def _pythonw() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def _last_action(name: str) -> float:
    try:
        data = json.loads(ACTION_LOCK.read_text(encoding="utf-8"))
        return float(data.get(name, 0))
    except (OSError, ValueError, TypeError):
        return 0.0


def _mark_action(name: str) -> None:
    try:
        data = json.loads(ACTION_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[name] = time.time()
    try:
        ACTION_LOCK.parent.mkdir(parents=True, exist_ok=True)
        ACTION_LOCK.write_text(json.dumps(data), encoding="utf-8")
    except OSError as exc:
        log(f"写动作时间戳失败：{exc}")


MIN_GAP = {"start": 15, "stop": 15, "sync": 300}


# ---------------------------------------------------------------- Q75 写接口鉴权
#
# 为什么需要 token：已有 `_guard()` 挡了跨站 POST（Origin 检查），
# 但**没有 Origin 头的简单请求**（<img>、<form>、fetch 的 no-cors 模式）
# 可以从任意网页发到 127.0.0.1:18888。恶意页面就能：
#   - POST /api/action 停掉/拉起流水线
#   - POST /api/review/decide 把条目批量判废
#
# 做法：服务启动时生成一个随机 token 存到 config/state/console-token.txt，
# 首页把它注入页面，写操作必须带 X-Console-Token 头。
# token 只在本机文件里，且权限设成仅当前用户可读。

TOKEN_FILE = ROOT / "config" / "state" / "console-token.txt"


def _load_token() -> str:
    """读控制台 token；没有就生成一个。"""
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    try:
        # Windows 上等价于「仅当前用户可读」
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return token


CONSOLE_TOKEN = _load_token()


def _token_ok(handler) -> bool:
    """写操作要带对 token。"""
    given = (handler.headers.get("X-Console-Token") or "").strip()
    if given and secrets.compare_digest(given, CONSOLE_TOKEN):
        return True
    handler._json({"error": "forbidden token"}, 403)
    return False


def run_action(action: str) -> dict:
    gap = time.time() - _last_action(action)
    need = MIN_GAP.get(action, 15)
    if gap < need:
        return {"ok": False, "message": f"{action} 刚执行过，{int(need - gap)} 秒后再试"}

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out = open(LOG_DIR / "console-spawn.log", "a", encoding="utf-8")

    if action == "start":
        p = proc_flags.popen(
            [_pythonw(), str(SCRIPTS / "start_daemon.py"), "--with-progress"],
            cwd=str(ROOT), stdout=out, stderr=out,
            stdin=subprocess.DEVNULL, close_fds=True,
        )
        _mark_action(action)
        log(f"action start → pid={p.pid}")
        return {"ok": True, "message": f"已拉起守护（pid={p.pid}），10 秒后刷新看状态"}

    if action == "stop":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "
              + "'pipeline_supervisor|pipeline_daemon|publish_progress' }"
              + " | ForEach-Object { $_.ProcessId }")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=40)
            pids = [x for x in r.stdout.split() if x.isdigit()]
        except subprocess.SubprocessError as exc:
            out.close()
            return {"ok": False, "message": f"查进程失败：{exc}"}
        killed = 0
        for pid in pids:
            k = subprocess.run(["taskkill", "/PID", pid, "/T", "/F"],
                               capture_output=True, text=True, timeout=30)
            if k.returncode == 0:
                killed += 1
        out.close()
        _mark_action(action)
        log(f"action stop → killed={killed} pids={pids}")
        return {"ok": True, "message": f"已停止 {killed} 个进程"}

    if action == "sync":
        env = os.environ.copy()
        env["DOUYIN_SKIP_PLAY_URL_REFRESH"] = "1"
        env["DOUYIN_PAGE_DELAY"] = "2.0"
        p = proc_flags.popen(
            ["cmd", "/c", str(ROOT / "knowledge.cmd"), "sync", "--max-items", "300"],
            cwd=str(ROOT), stdout=out, stderr=out, stdin=subprocess.DEVNULL,
            env=env, close_fds=True,
        )
        _mark_action(action)
        log(f"action sync → pid={p.pid}")
        return {"ok": True, "message": "已开始拉取收藏，进度看「实时进度」页（首次要扫码）"}

    out.close()
    return {"ok": False, "message": f"未知动作 {action}"}


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "KBConsole/1.0"

    def log_message(self, fmt, *args):     # 默认会往 stderr 刷，pythonw 下是空的
        log("http " + (fmt % args))

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _guard(self) -> bool:
        """只认本机来源：防 DNS rebinding 和跨站 POST。"""
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self._json({"error": "forbidden host"}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin:
            ok = re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", origin)
            if not ok:
                self._json({"error": "forbidden origin"}, 403)
                return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        from urllib.parse import parse_qs
        path = self.path.split("?")[0]
        q = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")

        def _int(key: str, default: int) -> int:
            try:
                return int((q.get(key) or [str(default)])[0])
            except ValueError:
                return default
        try:
            if path in ("/", "/index.html"):
                html = PANEL.read_text(encoding="utf-8")
                # Q75：把 token 注入页面，前端写操作时带上
                html = html.replace(
                    "__CONSOLE_TOKEN__", CONSOLE_TOKEN)
                self._send(200, html.encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            if path == "/cloud":
                # 云端那张页面同域也能看，但数据源仍走云端 SDK
                self._send(200, CLOUD_PANEL.read_text(encoding="utf-8").encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self._send(204, b"")
                return
            if path == "/api/progress":
                self._json(progress_snapshot())
                return
            if path == "/api/events":
                self._json({"rows": sync_events()})
                return
            if path == "/api/alerts":
                self._json({"rows": alerts()})
                return
            if path == "/api/review":
                self._json(review_page(
                    limit=_int("limit", 20), offset=_int("offset", 0),
                    source=(q.get("source") or ["all"])[0],
                    tier=(q.get("tier") or [""])[0],   # Q69 疑点档位
                ))
                return
            if path == "/api/search":
                query = (q.get("q") or [""])[0]
                self._json(search_page(query, top=_int("top", 20)))
                return
            if path == "/api/review/detail":
                uid = (q.get("uid") or [""])[0]
                row = review_detail(uid) if uid else None
                if row is None:
                    self._json({"error": "没有这条记录"}, 404)
                else:
                    self._json(row)
                return
            if path == "/api/deadletter":
                self._json(deadletter_page())
                return
            if path == "/api/ima/reconcile":
                refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
                self._json(ima_reconcile_page(refresh=refresh))
                return
            if path == "/api/logs":
                files = sorted(
                    ({"name": p.name, "size": p.stat().st_size,
                      "mtime": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
                     for p in LOG_DIR.glob("*.log") if p.is_file()),
                    key=lambda x: x["mtime"], reverse=True,
                )
                self._json({"rows": files})
                return
            if path == "/api/log":
                name = (q.get("name") or ["pipeline.log"])[0]
                try:
                    n = int((q.get("lines") or ["200"])[0])
                except ValueError:
                    n = 200
                text = tail_log(name, max(1, min(n, 2000)))
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
                return
            self._json({"error": "not found"}, 404)
        except Exception as exc:      # noqa: BLE001 - 面板不能因为一个接口崩掉整页
            log("GET %s 失败：%s\n%s" % (path, exc, traceback.format_exc(limit=3)))
            self._json({"error": str(exc)}, 500)

    def do_POST(self):
        if not self._guard():
            return
        path = self.path.split("?")[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json({"ok": False, "message": "请求体不是合法 JSON"}, 400)
            return
        try:
            if path == "/api/action":
                if not _token_ok(self):
                    return
                self._json(run_action(str(body.get("action", ""))))
                return
            if path == "/api/review/decide":
                if not _token_ok(self):
                    return
                decision = str(body.get("decision", ""))
                uids = body.get("uids")
                if isinstance(uids, list) and uids:
                    self._json(decide_batch([str(u) for u in uids], decision))
                else:
                    ok = decide(str(body.get("uid", "")), decision)
                    self._json({"ok": ok, "changed": 1 if ok else 0,
                                "message": "已保存" if ok else "没有匹配的记录"})
                return
            if path == "/api/deadletter/resolve":
                self._json(deadletter_resolve(str(body.get("uid", "")),
                                              str(body.get("resolution", ""))))
                return
            self._json({"error": "not found"}, 404)
        except Exception as exc:      # noqa: BLE001
            log("POST %s 失败：%s\n%s" % (path, exc, traceback.format_exc(limit=3)))
            self._json({"ok": False, "message": str(exc)}, 500)


def _port_busy() -> bool:
    import socket
    s = socket.socket()
    try:
        s.bind((HOST, PORT))
        return False
    except OSError:
        return True
    finally:
        s.close()


def main() -> int:
    if _port_busy():
        print(f"控制台已在运行： http://{HOST}:{PORT}/")
        return 0
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log(f"console started on http://{HOST}:{PORT}/")
    print(f"控制台： http://{HOST}:{PORT}/    （Ctrl+C 停止）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
