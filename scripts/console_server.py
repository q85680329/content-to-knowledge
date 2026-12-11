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
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PANEL = ROOT / "admin-panel" / "console.html"      # 本机控制台（离线、无 CDN）
CLOUD_PANEL = ROOT / "admin-panel" / "index.html"   # 云端/手机面板，同域另一个路由
PREVIEW_DIR = ROOT / "docs" / "kb-preview"          # 卷预览（R33 合并到统一入口）
REVIEW_PAGE = PREVIEW_DIR / "console.html"          # A18 人工裁定页
MEDIA_DIR = ROOT / "media"                          # 卷页里的本地图片（../../media/...）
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


# ---------------------------------------------------------------- 运维与质量（2026-12-10 扩展）
#
# 只读为主：心跳 / 计划任务与备份 / 质量队列 / 模型用量 / 体检 / 趋势 / 失效收藏。
# 写接口只有 /api/quality/action，且：
#   * 必须带 X-Console-Token（与 /api/action 同规格）；
#   * 两段确认：不带 confirm 先跑 dry-run 返回预览，带 confirm 才真正落库；
#   * 只允许触发两个白名单脚本（rejudge_uids.py / summarize_batch.py），
#     用 venv 解释器跑（守护同源 3.11），一次 ≤ 20 条（小批量纪律）。


def _ro_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


_HEART_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})\] 第 (\d+) 轮：(.*)$", re.M)
_STAGE_RE = re.compile(r"待([^\s，,；]{1,8}?)\s*(\d+)\s*条")


def heartbeat_page() -> dict:
    """流水线心跳：解析 pipeline.log 最近几轮的「第 N 轮：待…」行。

    守护是批处理式：一轮跑完就退出，计划任务每 5 分钟拉起。所以
    「最近一轮距今多久」比「守护进程在不在」更接近真相——
    超过 15 分钟没有新轮次就该看一眼了（Healthchecks 的 dead-man 思路）。
    """
    log_path = LOG_DIR / "pipeline.log"
    rounds: list[dict] = []
    skip_signature = False
    if log_path.exists():
        try:
            with open(log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 128 * 1024))
                text = f.read().decode("utf-8", errors="ignore")
        except OSError:
            text = ""
        for m in _HEART_RE.finditer(text):
            stages = {k: int(v) for k, v in _STAGE_RE.findall(m.group(4))}
            rounds.append({
                "at": f"{m.group(1)}T{m.group(2)}+08:00",
                "round": int(m.group(3)),
                "stages": stages,
                "raw": m.group(4)[:160],
            })
        skip_signature = "签名一致" in text[-4000:]
    rounds = rounds[-12:]
    last_age = -1
    level = "unknown"
    if rounds:
        try:
            last = datetime.fromisoformat(rounds[-1]["at"])
            last_age = int(time.time() - last.timestamp())
        except ValueError:
            last_age = -1
        level = "ok" if 0 <= last_age < 900 else \
            "warn" if last_age < 3600 else "stale"
    try:
        import publish_progress as pp
        daemon_alive = any("pipeline_daemon" in ln for ln in pp.python_cmdlines())
    except Exception:
        daemon_alive = None
    return {
        "rounds": rounds,
        "last_age_s": last_age,
        "level": level,
        "daemon_alive": daemon_alive,
        "signature_skip": skip_signature,
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


_TASKS = ["DouyinKB_PipelineDaemon", "DouyinKB_RefreshNewFavorites"]
_task_cache: dict = {"at": 0.0, "data": None}
_TASK_TTL = 120.0

_TASK_KEYS = (
    ("上次运行时间", "last_run"), ("Last Run Time", "last_run"),
    ("上次结果", "last_result"), ("Last Result", "last_result"),
    ("下次运行时间", "next_run"), ("Next Run Time", "next_run"),
    ("任务状态", "status"), ("Status", "status"),
    ("计划类型", "type"), ("Schedule Type", "type"),
)


def _query_task(name: str) -> dict:
    try:
        # 注意：不能用 text=True——schtasks 输出是 GBK，pythonw/UTF-8 环境
        # 下 reader 线程按 utf-8 解码直接 UnicodeDecodeError，stdout 变空
        # （2026-12-10 实测）。拿 bytes 手动按编码尝试解码。
        r = subprocess.run(
            ["schtasks", "/query", "/tn", name, "/fo", "LIST", "/v"],
            capture_output=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"name": name, "error": str(exc)}
    raw = r.stdout or b""
    text = ""
    for enc in ("utf-8", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", errors="ignore")
    fields: dict[str, str] = {}
    for line in text.splitlines():
        for label, key in _TASK_KEYS:
            if label + ":" in line:
                fields[key] = line.split(":", 1)[1].strip()
                break
    out = {"name": name, "raw": fields}
    out.update(fields)
    # 计划任务 Last Result 非 0 就是异常（267011=任务尚未运行，属正常）
    code = str(fields.get("last_result", "")).strip()
    out["result_code"] = code
    # 0=成功；267009(0x41301)=正在运行；267011(0x41303)=尚未运行 —— 都算正常
    out["result_ok"] = code in ("0", "267009", "267011", "")
    return out


def tasks_page() -> dict:
    if _task_cache["data"] and time.time() - _task_cache["at"] < _TASK_TTL:
        return _task_cache["data"]
    tasks = [_query_task(n) for n in _TASKS]
    watchdog = ""
    try:
        startup_dir = Path(os.environ.get("APPDATA", "")) / \
            "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        for cand in ("DouyinWatchdog.cmd", "DouyinWatchdog.bat"):
            if (startup_dir / cand).exists():
                watchdog = str(startup_dir / cand)
                break
    except OSError:
        pass
    backup_file = ROOT / "config" / "state" / "last_backup.txt"
    last_backup = ""
    try:
        last_backup = backup_file.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    snaps = []
    bdir = ROOT / "config" / "state" / "backups"
    if bdir.is_dir():
        for p in sorted(bdir.glob("*.sqlite3"),
                        key=lambda x: x.stat().st_mtime, reverse=True)[:5]:
            snaps.append({
                "name": p.name,
                "size": p.stat().st_size,
                "mtime": datetime.fromtimestamp(
                    p.stat().st_mtime).isoformat(timespec="seconds"),
            })
    data = {
        "tasks": tasks,
        "watchdog_startup": watchdog or None,
        "last_backup_date": last_backup,
        "backups": snaps,
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    _task_cache["data"] = data
    _task_cache["at"] = time.time()
    return data


QUALITY_CATS = {
    "suspect": "s.faith_status = 'suspect' and s.status = 'ok'",
    "no_body": "s.status = 'no_body'",
    "faith_empty": "s.status = 'ok' and ifnull(s.faith_status, '') = ''",
    "rewrite": "ifnull(s.needs_rewrite, 0) = 1",
}


def quality_page(cat: str = "suspect", page: int = 1, size: int = 20,
                 q: str = "") -> dict:
    if cat not in QUALITY_CATS:
        raise ValueError(f"cat 必须是 {sorted(QUALITY_CATS)} 之一")
    page = max(1, page)
    size = min(50, max(1, size))
    with _ro_conn() as conn:
        counts = {}
        for key, cond in QUALITY_CATS.items():
            counts[key] = int(conn.execute(
                f"select count(*) from summaries s join items i using(uid) "
                f"where {cond}").fetchone()[0])
        where = [QUALITY_CATS[cat]]
        args: list = []
        q = (q or "").strip()
        if q:
            where.append("(i.title like ? or i.uid like ? or i.native_id like ?)")
            args += [f"%{q}%"] * 3
        clause = " and " + " and ".join(where)
        total = int(conn.execute(
            "select count(*) from summaries s join items i using(uid) "
            "where " + QUALITY_CATS[cat] + clause, tuple(args)).fetchone()[0])
        rows = conn.execute(
            "select i.uid, i.native_id, i.title, i.media_kind, i.gone_at, "
            "i.decision_layer, i.decision_status, "
            "s.status, s.faith_status, s.faith_note, s.needs_rewrite, "
            "substr(ifnull(s.summary,''),1,220) as summary_head, "
            "length(ifnull(s.summary,'')) as summary_len "
            "from summaries s join items i using(uid) "
            "where " + QUALITY_CATS[cat] + clause +
            " order by i.native_id desc limit ? offset ?",
            tuple(args) + (size, (page - 1) * size),
        ).fetchall()
    return {
        "cat": cat, "counts": counts, "total": total,
        "page": page, "size": size,
        "pages": (total + size - 1) // size,
        "rows": [dict(r) for r in rows],
    }


def llm_stats() -> dict:
    """llm_calls 聚合：24h / 7d 的调用量、token、失败率、平均时长。"""
    with _ro_conn() as conn:
        out = {}
        for label, days in (("24h", 1), ("7d", 7)):
            cutoff = (datetime.utcnow().replace(microsecond=0)
                      - timedelta(days=days)).isoformat()
            rows = conn.execute(
                "select task, model, count(*) n, sum(ok) ok_n, "
                "sum(prompt_tokens) p_tok, sum(eval_tokens) e_tok, "
                "avg(duration_ms) avg_ms "
                "from llm_calls where ifnull(at,'') >= ? "
                "group by task, model order by n desc", (cutoff,)
            ).fetchall()
            tasks: dict[str, dict] = {}
            models: dict[str, dict] = {}
            total = {"n": 0, "ok": 0, "tokens": 0}
            for r in rows:
                n = int(r["n"] or 0)
                ok_n = int(r["ok_n"] or 0)
                tok = int(r["p_tok"] or 0) + int(r["e_tok"] or 0)
                total["n"] += n
                total["ok"] += ok_n
                total["tokens"] += tok
                t = tasks.setdefault(r["task"], {"n": 0, "ok": 0, "tokens": 0})
                t["n"] += n
                t["ok"] += ok_n
                t["tokens"] += tok
                m = models.setdefault(r["model"], {"n": 0, "tokens": 0})
                m["n"] += n
                m["tokens"] += tok
                if abs(float(r["avg_ms"] or 0)) > 0:
                    tasks[r["task"]]["avg_ms"] = round(float(r["avg_ms"]))
            out[label] = {
                "total": total, "by_task": tasks, "by_model": models,
                "rows": [dict(r) for r in rows][:40],
            }
    return out


def selfcheck_page() -> dict:
    """解析 logs/selfcheck.log 最后一段结果（selfcheck 每次收工追加）。"""
    path = LOG_DIR / "selfcheck.log"
    summary_line = ""
    checks: list[str] = []
    mtime = ""
    if path.exists():
        mtime = datetime.fromtimestamp(
            path.stat().st_mtime).isoformat(timespec="seconds")
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 512 * 1024))
                text = f.read().decode("utf-8", errors="ignore")
        except OSError:
            text = ""
        lines = text.splitlines()
        idxs = [i for i, ln in enumerate(lines) if "合计：" in ln and "通过" in ln]
        if idxs:
            last = idxs[-1]
            summary_line = lines[last].strip()
            start = idxs[-2] + 1 if len(idxs) > 1 else max(0, last - 400)
            for ln in lines[start:last]:
                s = ln.strip()
                if s[:1] in ("✓", "✗", "⚠"):
                    checks.append(s[:200])
    fails = [c for c in checks if not c.startswith(("✓",))]
    warns = [c for c in fails if c[:1] == "⚠"]
    fails = [c for c in fails if c[:1] != "⚠"]
    m = re.search(r"合计：(\d+)\s*通过\s*/\s*(\d+)\s*警告\s*/\s*(\d+)\s*失败",
                  summary_line)
    parsed = {
        "pass": int(m.group(1)) if m else None,
        "warn": int(m.group(2)) if m else None,
        "fail": int(m.group(3)) if m else None,
    }
    return {
        "summary": summary_line, "parsed": parsed, "mtime": mtime,
        "checks": checks[-260:], "warn_items": warns[:20],
        "fail_items": [c for c in fails if c[:1] == "✗"][:20],
        "other_items": [c for c in fails if c[:1] not in ("✗", "⚠")][:20],
    }


def trend_page(days: int = 30) -> dict:
    """近 N 天三条曲线：人工裁定 / events / 新入库条目（按天计数）。"""
    days = min(90, max(7, days))
    with _ro_conn() as conn:
        def daily(sql: str, args: tuple = ()) -> dict[str, int]:
            return {
                r[0]: int(r[1]) for r in
                conn.execute(sql, args).fetchall() if r[0]
            }
        dec = daily(
            "select substr(decided_at,1,10) d, count(*) from human_decisions "
            "where undone = 0 group by 1 order by 1 desc limit ?", (days,))
        ev = daily(
            "select substr(at,1,10) d, count(*) from events "
            "group by 1 order by 1 desc limit ?", (days,))
        new = daily(
            "select substr(first_seen,1,10) d, count(*) from items "
            "group by 1 order by 1 desc limit ?", (days,))
    out = []
    for i in range(days):
        d = (datetime.utcnow() - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        out.append({"day": d, "decisions": dec.get(d, 0),
                    "events": ev.get(d, 0), "new_items": new.get(d, 0)})
    return {"days": days, "rows": out}


def gone_page(page: int = 1, size: int = 20, q: str = "") -> dict:
    """失效收藏（官方 CLI 判失效、标 gone_at 退出卷面；库内保留零删除）。

    恢复方式 = 在抖音里加回收藏，下一轮 sync 自动清 gone_at——
    控制台不提供手改 gone_at 的入口，那是伪造恢复。
    """
    page = max(1, page)
    size = min(50, max(1, size))
    with _ro_conn() as conn:
        dist = {
            r[0]: int(r[1]) for r in conn.execute(
                "select coalesce(keep_status,'') k, count(*) from items "
                "where gone_at is not null and gone_at != '' group by 1")
        }
        where = "gone_at is not null and gone_at != ''"
        args: list = []
        q = (q or "").strip()
        if q:
            where += " and (title like ? or uid like ? or native_id like ?)"
            args += [f"%{q}%"] * 3
        total = int(conn.execute(
            f"select count(*) from items i where {where}", tuple(args)
        ).fetchone()[0])
        rows = conn.execute(
            "select uid, native_id, title, keep_status, gone_at, "
            "decision_layer, decision_status from items i "
            f"where {where} order by gone_at desc limit ? offset ?",
            tuple(args) + (size, (page - 1) * size),
        ).fetchall()
    return {
        "total": total, "dist": dist, "page": page, "size": size,
        "pages": (total + size - 1) // size,
        "rows": [dict(r) for r in rows],
    }


_VENV_PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
QUALITY_ACTIONS = {
    # action -> (脚本, dry-run 参数, apply 参数, 描述)
    "rejudge": (
        SCRIPTS / "rejudge_uids.py",
        ["--uids", "{file}"],
        ["--uids", "{file}", "--apply"],
        "定向忠实度重判（规则判定，秒级，dry-run 不写库）",
    ),
    "resummarize": (
        SCRIPTS / "summarize_batch.py",
        ["--uids", "{file}", "--force", "--dry-run"],
        ["--uids", "{file}", "--force"],
        "定向重摘要（走本地 qwen，写 summaries）",
    ),
}
MAX_QUALITY_BATCH = 20


def quality_action(action: str, uids: list, confirm: bool) -> dict:
    if action not in QUALITY_ACTIONS:
        raise ValueError(f"action 必须是 {sorted(QUALITY_ACTIONS)} 之一")
    uids = [str(u).strip() for u in (uids or []) if str(u).strip()]
    if not uids:
        raise ValueError("uids 不能为空")
    if len(uids) > MAX_QUALITY_BATCH:
        raise ValueError(f"一次最多 {MAX_QUALITY_BATCH} 条（小批量纪律），收到 {len(uids)}")
    uids = sorted(set(uids))
    script, dry_args, apply_args, desc = QUALITY_ACTIONS[action]
    with _ro_conn() as conn:
        marks = ",".join("?" for _ in uids)
        found = {r[0] for r in conn.execute(
            f"select uid from items where uid in ({marks})", tuple(uids))}
    missing = [u for u in uids if u not in found]
    if missing:
        raise ValueError(f"这些 uid 不在库内：{missing[:3]}")

    out_dir = ROOT / "output"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    uid_file = out_dir / f"quality-{action}-{stamp}.txt"
    uid_file.write_text("\n".join(uids) + "\n", encoding="utf-8")

    py = str(_VENV_PY) if _VENV_PY.exists() else sys.executable
    fmt = lambda args: [py, str(script)] + [
        a.replace("{file}", str(uid_file)) for a in args]  # noqa: E731
    if not confirm:
        try:
            r = subprocess.run(
                fmt(dry_args), capture_output=True,
                timeout=180, cwd=str(ROOT),
            )
            # bytes 手动解码：脚本输出混有 GBK/UTF-8，text=True 会炸 reader 线程
            out_txt = (r.stdout or b"").decode("utf-8", errors="ignore")
            err_txt = (r.stderr or b"").decode("utf-8", errors="ignore")
            tail = "\n".join(out_txt.splitlines()[-60:])
            if err_txt:
                tail += "\n[stderr]\n" + "\n".join(err_txt.splitlines()[-10:])
            return {"mode": "dry-run", "ok": r.returncode == 0,
                    "uids": uids, "desc": desc, "output": tail[:6000],
                    "uid_file": str(uid_file)}
        except subprocess.SubprocessError as exc:
            return {"mode": "dry-run", "ok": False, "uids": uids,
                    "desc": desc, "output": f"dry-run 失败：{exc}"}
    # 真执行：后台起，不占住 HTTP 线程；进度看 logs/console-spawn.log
    log_file = LOG_DIR / "console-spawn.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    out = open(log_file, "a", encoding="utf-8")
    try:
        p = proc_flags.popen(
            fmt(apply_args), cwd=str(ROOT), stdout=out, stderr=out,
            stdin=subprocess.DEVNULL, close_fds=True,
        )
    finally:
        out.close()
    log(f"quality/{action} apply → pid={p.pid} uids={len(uids)}")
    return {"mode": "apply", "ok": True, "pid": p.pid, "uids": uids,
            "desc": desc, "uid_file": str(uid_file),
            "message": "已后台开始，几十秒后刷新质量页看结果；日志见 console-spawn.log"}


def static_file(rel: str, base: Path) -> bytes | None:
    """R33：统一入口里提供预览卷页 / 本地图片。防目录穿越，只认 base 之下。"""
    from urllib.parse import unquote
    rel = unquote(rel).lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return None
    root = base.resolve()
    p = (root / rel).resolve()
    if p != root and root not in p.parents:
        return None
    if not p.is_file():
        return None
    try:
        return p.read_bytes()
    except OSError:
        return None


def judge_page_html() -> str:
    """R33：把裁定页挂进统一入口。原 18737 服务读的是同一文件、行为不变；
    这里只做两处字符串替换：① 注入 token 给写操作；② 预览页链接指向统一入口。"""
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    inject = (
        "<script>window.__KB_TOKEN__=" + json.dumps(CONSOLE_TOKEN) + ";" +
        "(function(){var o=window.fetch;window.fetch=function(u,v){v=v||{};"
        "if(typeof u==='string'&&u.indexOf('/api/')===0&&"
        "(v.method||'GET').toUpperCase()==='POST'){"
        "v.headers=Object.assign({},v.headers||{},"
        "{'X-Console-Token':window.__KB_TOKEN__});}"
        "return o.call(this,u,v);};})();</script>"
    )
    html = html.replace("</head>", inject + "</head>", 1)
    html = html.replace('href="index.html"', 'href="/preview/"')
    return html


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
                # 云端那张页面同域也能看，但数据源仍走云端 SDK。
                # 本机打开（/cloud）时写接口同样要走 token——占位符在这里一并替换。
                self._send(200, CLOUD_PANEL.read_text(encoding="utf-8")
                           .replace("__CONSOLE_TOKEN__", CONSOLE_TOKEN)
                           .encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self._send(204, b"")
                return
            # ---- R33 统一入口：卷预览 / 人工裁定 / 本地图片 ----
            if path in ("/preview", "/preview/"):
                data = static_file("index.html", PREVIEW_DIR)
                if data is None:
                    self._json({"error": "预览页尚未生成"}, 404)
                else:
                    self._send(200, data, "text/html; charset=utf-8")
                return
            if path.startswith("/preview/v/"):
                data = static_file(path[len("/preview/"):], PREVIEW_DIR)
                if data is None:
                    self._json({"error": "卷页不存在"}, 404)
                else:
                    self._send(200, data, "text/html; charset=utf-8")
                return
            if path.startswith("/media/"):
                data = static_file(path[len("/media/"):], MEDIA_DIR)
                if data is None:
                    self._send(404, b"", "image/gif")
                else:
                    self._send(200, data, "image/jpeg")
                return
            if path in ("/review", "/review/"):
                self._send(200, judge_page_html().encode("utf-8"),
                           "text/html; charset=utf-8")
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
            # ---- 2026-12-10 扩展：运维与质量（只读） ----
            if path == "/api/heartbeat":
                self._json(heartbeat_page())
                return
            if path == "/api/tasks":
                self._json(tasks_page())
                return
            if path == "/api/quality":
                self._json(quality_page(
                    cat=(q.get("cat") or ["suspect"])[0],
                    page=_int("page", 1), size=_int("size", 20),
                    q=(q.get("q") or [""])[0],
                ))
                return
            if path == "/api/llm":
                self._json(llm_stats())
                return
            if path == "/api/selfcheck":
                self._json(selfcheck_page())
                return
            if path == "/api/trend":
                self._json(trend_page(days=_int("days", 30)))
                return
            if path == "/api/gone":
                self._json(gone_page(
                    page=_int("page", 1), size=_int("size", 20),
                    q=(q.get("q") or [""])[0],
                ))
                return
            # ---- R33：A18 裁定接口（复用 review_console，避免两套逻辑漂移）----
            if path in ("/api/judge/stats", "/api/judge/items",
                        "/api/judge/actions", "/api/judge/domains"):
                import review_console as rc
                from core.store import connect as db_connect
                if path.endswith("/domains"):
                    self._json(rc.api_domains())
                    return
                with db_connect(DB) as conn:
                    if path.endswith("/stats"):
                        self._json(rc.api_stats(conn))
                    elif path.endswith("/items"):
                        self._json(rc.api_items(conn, {
                            k: v[0] for k, v in q.items()
                        }))
                    else:
                        self._json(rc.api_actions(conn, _int("limit", 60)))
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
            # ---- 2026-12-10 扩展：质量动作（token + 两段确认，白名单子进程） ----
            if path == "/api/quality/action":
                if not _token_ok(self):
                    return
                uids = body.get("uids")
                if not isinstance(uids, list):
                    raise ValueError("uids 必须是数组")
                self._json(quality_action(
                    str(body.get("action", "")),
                    uids,
                    bool(body.get("confirm")),
                ))
                return
            # ---- R33：裁定写入统一走 token 鉴权，且只落台账不碰生产字段 ----
            if path in ("/api/judge/decision", "/api/judge/undo"):
                if not _token_ok(self):
                    return
                import review_console as rc
                from core.store import connect as db_connect
                with db_connect(DB) as conn:
                    result = (rc.post_decision(conn, body)
                              if path.endswith("/decision")
                              else rc.post_undo(conn, body))
                self._json(result, 201 if path.endswith("/decision") else 200)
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
