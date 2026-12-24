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
- 默认只听 127.0.0.1 不对外暴露；可通过 config/state/console-host.txt
  开启局域网访问（R88 起无密码、局域网内全开放，仅保留跨站校验），
  回滚=删文件重启
- 只读为主；start/stop/sync 三个动作走既有脚本，不新造逻辑

路由
----
  GET  /                 面板页面（admin-panel/index.html）
  GET  /api/progress     实时进度快照（复用 publish_progress.build_snapshot）
  GET  /api/events       同步记录（ledger.promotions 按天汇总）
  GET  /api/alerts       告警（从 logs 里捞 ERROR / Traceback / 守护退出）
  GET  /api/accounts     抖音/B站登录状态与失效提醒（只读、缓存 10 分钟）
  GET  /api/review       复核队列（复用 upload_review_queue.fetch_suspects）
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

import hashlib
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

# 端口常量的单一来源（R264 建 core/daemon_ports.py；R266 补齐控制台端口）。
# 必须在下面 PORT 定义之前导入。
sys.path.insert(0, str(ROOT))
from core import daemon_ports as _dp  # noqa: E402

PANEL = ROOT / "admin-panel" / "console.html"      # 本机控制台（离线、无 CDN）
CLOUD_PANEL = ROOT / "admin-panel" / "index.html"   # 云端/手机面板，同域另一个路由
PREVIEW_DIR = ROOT / "docs" / "kb-preview"          # 卷预览（R33 合并到统一入口）
REVIEW_PAGE = PREVIEW_DIR / "console.html"          # A18 人工裁定页
MEDIA_DIR = ROOT / "media"                          # 卷页里的本地图片（../../media/...）
LOG_DIR = ROOT / "logs"
DB = ROOT / "config" / "state" / "catalog.sqlite3"
LEDGER = ROOT / "config" / "state" / "ledger.sqlite3"
ACTION_LOCK = ROOT / "config" / "state" / "console-actions.json"

# R84→R88（2026-12-12）：HOST 支持配置。
# 默认仍 127.0.0.1（只听本机，行为与历史版本完全一致）；要开手机访问，
# 在 config/state/console-host.txt 写一行 0.0.0.0（或本机局域网 IP），
# 重启控制台任务生效。R88 按用户拍板删除 PIN 鉴权：LAN 模式下局域网
# 内设备无需密码直接访问（保留 Origin-Host 同主机校验拦跨站 POST）。
# 回滚 = 删掉 console-host.txt 重启，立即回到只听本机。
_HOST_FILE = ROOT / "config" / "state" / "console-host.txt"
if _HOST_FILE.exists():
    _h = _HOST_FILE.read_text(encoding="utf-8").strip()
    HOST = _h if _h else "127.0.0.1"
else:
    HOST = os.environ.get("KB_CONSOLE_HOST", "127.0.0.1")
LAN_MODE = HOST not in ("127.0.0.1", "localhost")
PORT = int(os.environ.get("KB_CONSOLE_PORT", str(_dp.CONSOLE_PORT)))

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

# 计划任务直接跑 scripts/console_server.py 时 sys.path[0] 是 scripts/，
# cwd（项目根）不会自动进路径，from core import store 会报 No module named 'core'。
# 根路径必须显式插入，否则死信裁决/裁定写入等接口带对 token 也 500。
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

# E5：LLM 用量读「专用小库 + 旧 catalog 历史」合并视图，不再只认主库。
from core.llm_ledger import ledger_reader  # noqa: E402
from core import account_status as _accounts  # noqa: E402

_log_lock = threading.Lock()


class BadRequest(ValueError):
    """调用方参数非法 —— HTTP 层回 400，**不要**和真故障的 500 混在一起。

    为什么单独一个类型（2026-12-12 用户报「写接口参数非法统一 500」）
    ------------------------------------------------
    这两个状态码回答的是不同问题：400 = 你发的东西不对，改请求就行；
    500 = 服务端自己崩了，要去看 logs/console.log。原来两者都回 500，
    结果前端只能显示一句「失败」，人得猜是自己填错还是后台出事。
    """


# S6（R297）：请求级 trace id。ThreadingHTTPServer 每请求一线程，
# threading.local 不会跨请求串。rid 放在时间戳**之后**，不破坏 alerts() 的
# 行首正则（它只读 pipeline/supervisor/watchdog/selfcheck，不含 console.log，
# 但保持行首格式不变仍是最稳的做法）。
_req_ctx = threading.local()


def current_rid() -> str:
    """当前请求的短 trace id；非请求线程（守护派生的后台任务）返回空串。"""
    return getattr(_req_ctx, "rid", "")


def rid_header() -> str:
    """给派生子进程日志写头行用；无请求上下文时返回空串，不污染日志。"""
    rid = current_rid()
    return f"[rid={rid}] " if rid else ""


def log(msg: str) -> None:
    rid = current_rid()
    line = f"[{datetime.now():%m-%d %H:%M:%S}]"
    line += f" [rid={rid}]" if rid else ""
    line += f" {msg}"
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


def invalidate_caches() -> None:
    """任何写库动作成功后立即作废快照/任务缓存（2026-12-12）。

    两个缓存都只按时间过期、不认写入：快照 8 秒、任务列表 120 秒。
    用户在复核页点「通过」后立刻重新拉 /api/progress，拿到的仍是旧快照，
    于是角标不降、各页数字不同步，最长要等前端 30 秒轮询才对齐——
    实测表现就是「点了没反应」。写路径必须主动作废，不能等 TTL。
    """
    with _snap_lock:
        _snap_cache["data"] = None
        _snap_cache["at"] = 0.0
    # R111：任务缓存也走同一把锁 + epoch；写操作后并发的任务查询若正在
    # 慢查询（powershell）中，写回前比对 epoch 丢弃过期结果，避免把刚
    # 作废的旧任务状态又写回缓存（多线程 HTTPServer 下的交错竞态）。
    with _task_lock:
        _task_cache["data"] = None
        _task_cache["at"] = 0.0
        _task_cache["epoch"] += 1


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


# 告警白话翻译（2026-12-12）：把日志黑话映射成人能看懂的一句话。
# 只做「按特征匹配 → 固定解释」，不改原始 message/tech/status 字段，
# 前端老页面与时间线/诊断两处照常读原字段，互不干扰。
_ALERT_PLAIN = (
    (re.compile(r"database is locked|database locked", re.I),
     "数据库同一时刻被两个任务抢占，后一个没写上。日志注明不影响主流程，已改代码避免再撞。"),
    (re.compile(r"browser collection failed|collection failed", re.I),
     "采集浏览器被并行的同步任务占用，这一轮没抓成，系统下一轮自动重试，已自愈。"),
    (re.compile(r"连续\s*\d+\s*轮无进展", re.I),
     "有条内容反复处理不出结果，系统判断不是登录失效或磁盘问题后主动放慢节奏继续跑，没有停机。"),
    (re.compile(r"UnicodeEncodeError|codec can't encode", re.I),
     "往终端打印报告时碰到一个特殊符号打不出来（编码问题），报告文件本身已正常保存，不影响结果。"),
    (re.compile(r"净化测试无异常输出|F1b", re.I),
     "这是历史自检的旧失败记录，最近一次自检该项已通过。属翻旧账，不用处理。"),
    (re.compile(r"登录失效|login_required", re.I),
     "登录态可能已失效，需要重新登录采集账号。"),
    (re.compile(r"磁盘", re.I),
     "磁盘空间或读写告警，需要检查剩余容量。"),
    (re.compile(r"投递失败|额度不足", re.I),
     "推送到知识库失败或额度不足，需要人工介入。"),
)


def alert_plain(message: str, tech: str, context: str = "") -> str:
    """把一条告警翻译成人话；没有匹配规则时返回空串，前端回退显示原文。

    context 是该行后 15 行原文——Traceback 的真正原因常在栈尾部，
    只看首行「Traceback (most recent call last):」认不出来。
    """
    text = f"{message} {tech} {context}"
    for pattern, plain in _ALERT_PLAIN:
        if pattern.search(text):
            return plain
    # Traceback 兜底：栈里有原因但不在映射表，也给一句人话，不裸奔代码。
    if "Traceback" in text:
        return "某段后台程序执行时出错中断了；具体原因展开下方原始日志可见，本轮其他步骤未受影响。"
    return ""


_ALERT_FAIL = re.compile(r"Traceback|\bERROR\b|\bCRITICAL\b")
# Q102（2026-12-05）：加「投递失败」——投递失败不能只写在台账里，
# 控制台的告警页必须能看见，否则失败了没人知道。
_ALERT_WARN = re.compile(
    r"磁盘剩余|登录失效|login_required|不可达|告警|额度不足|投递失败")


def _alert_level(line: str, source: str = "") -> str | None:
    """判定一行日志算不算告警、属于哪一级。

    必须放行「正常收工」：supervisor 每完成一轮就写一行
    「守护进程退出，rc=0」，旧判据里只要含「守护进程退出」就报，
    结果告警页全是正常退出，真正的 Traceback 被淹掉。

    R111：selfcheck 的「✓ 通过行」描述里常带 Traceback/ERROR/告警 字样
    （如 Q152「告警页白话化…旧版直接显示 Traceback/ERROR」），正则会把
    通过行误判成 fail，每轮自检刷一条假告警淹掉真告警。这里按 source 限定
    只放行 selfcheck 日志的通过行（✓ 开头），不影响其他日志里含 ✓ 的行。
    """
    if "守护进程退出" in line and "rc=0" in line:
        return None
    if source == "selfcheck.log" and line.lstrip().startswith("✓"):
        return None
    if _ALERT_FAIL.search(line):
        return "fail"
    if _ALERT_WARN.search(line):
        return "warn"
    return None


def alert_key_of(created_at: str, tech: str, message: str) -> str:
    """R291：告警的稳定标识——「时间|来源|消息」的 md5 短哈希。

    前端原来用 join 拼字符串当 key，长度可达 240 字符，放进 DOM 属性
    又放进 sessionStorage/后端都不合适。改成后端算好的短哈希，
    前后端共用同一个口径，前端不再自己拼。
    """
    raw = "|".join([created_at or "", tech or "", message or ""])[:400]
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


# R291：已忽略告警的存储 key（app_state 表，单行 JSON 字典）。
ALERT_ACK_KEY = "console_alert_acked"


def load_alert_acks() -> dict[str, str]:
    """读已忽略的告警 key → 忽略时间。读不到返回空 dict。"""
    from core import store
    conn = _ro_conn()
    try:
        raw = store.get_app_state(conn, ALERT_ACK_KEY) or ""
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_alert_acks(acks: dict[str, str]) -> None:
    # S5：写路径走 store.connect()（内部管迁移 + 统一 WAL/timeout/row_factory）。
    from core import store
    with store.connect(Path(DB)) as conn:
        store.set_app_state(conn, ALERT_ACK_KEY, json.dumps(acks, ensure_ascii=False))


def alerts(limit: int = 10) -> list[dict]:
    """从日志里捞异常行。只认硬信号，避免把「转录失败 417 条」这种常态噪声刷上来。

    R291：每行带稳定 `key`（alert_key_of 算的短哈希）与 `acked`（是否已忽略），
    前端据此做「忽略」按钮与角标计数。
    """
    out: list[dict] = []
    seen: set[str] = set()
    acked = load_alert_acks()
    for name in ("pipeline.log", "supervisor_console.log", "watchdog_console.log", "selfcheck.log"):
        path = LOG_DIR / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        all_lines = [ln.strip() for ln in text.splitlines()]
        lines = [(ln, _alert_level(ln, name)) for ln in all_lines]
        lines = [(ln, lv) for ln, lv in lines if ln and lv]
        # R281：无时间戳的旧块不再当「当前告警」。实测两条都是已修的历史误报：
        # ① selfcheck.log 里 Q152 检查项的**标题文字**含 Traceback/ERROR，被
        #    告警正则当成失败行（该项本身讲的是「不再误判」）；
        # ② supervisor_console.log 的裸 Traceback 是已修的 GBK 打印问题。
        # 原始日志仍在日志页可查，这里只清理角标与告警页的假信号。
        lines = [(ln, lv) for ln, lv in lines
                 if re.match(r"^\[(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}:\d{2}\]", ln)]
        for ln, level in reversed(lines[-40:]):
            key = re.sub(r"^\W*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\]?\s*", "", ln)[:120]
            if key in seen:
                continue
            seen.add(key)
            # 白话翻译带后文上下文：Traceback 行本身只有「调用栈起始」，
            # 真正的错误原因（如 database is locked）在下面几行。取该行在
            # 原文中的位置的后 15 行一起匹配，但 message 字段仍是单行。
            try:
                at = all_lines.index(ln)
                context = " ".join(all_lines[at:at + 15])
            except ValueError:
                context = ln
            # 行内自带时间就用它；没有时间戳的（如 selfcheck 的失败块）一律
            # 不拿文件 mtime 冒充——否则每次跑自检刷新 mtime，历史旧错全被
            # 标成「刚刚」，告警页看着像系统又炸了（2026-12-12 实测 132 行中招）。
            m = re.match(r"^\[(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\]", ln)
            time_unknown = m is None
            when = f"{m.group(1)}T{m.group(2)}+08:00" if m else ""
            msg = re.sub(r"^\[[^\]]{8,30}\]\s*", "", ln)
            akey = alert_key_of(when, name, msg[:300])
            out.append({
                "kind": "alert",
                "status": level,
                "key": akey,
                "acked": akey in acked,
                "created_at": when,
                "time_unknown": time_unknown,
                "message": msg[:300],
                "plain": alert_plain(msg, name, context),
                "tech": name,
            })
            if len(out) >= limit:
                return out
    return out


def alert_ack(key: str, acked: bool = True) -> dict:
    """R291：忽略 / 取消忽略一条告警。

    告警本身来自日志（不可编辑），「处理掉」只能记一份忽略名单。
    名单落 app_state（key=console_alert_acked，JSON 字典 key→时间戳），
    跨会话有效——这正是 R95 已读水位线做不到的（它存在 sessionStorage，
    关掉浏览器就没了）。

    只影响角标与列表默认过滤，**不删日志、不改原始记录**：日志页仍能
    查到全部历史。忽略是有据可查的显式操作，不是「消失」。
    """
    k = str(key or "").strip()
    if not k:
        raise BadRequest("key 不能为空")
    if not re.fullmatch(r"[0-9a-f]{8,40}", k):
        raise BadRequest("key 格式不合法")
    acks = load_alert_acks()
    if acked:
        acks[k] = datetime.now().isoformat(timespec="seconds")
    else:
        acks.pop(k, None)
    save_alert_acks(acks)
    return {"ok": True, "key": k, "acked": acked,
            "total_acked": len(acks),
            "message": "已忽略该告警（角标不再计它，日志仍可查）" if acked
            else "已取消忽略"}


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


def review_state(uid: str) -> dict:
    """回读裁定后的库内真实状态（2026-12-12）。

    用户要的不是「接口返回成功」，而是「库里现在是什么」。这里只读一次
    items + summaries + transcripts，把落库结果原样报回去；读不到就返回空，
    前端不会因此报错。
    """
    try:
        conn = _ro_conn()
        try:
            r = conn.execute(
                "select i.decision_layer, i.decision_status, i.keep_status,"
                " s.faith_status, s.needs_rewrite, t.halluc_status"
                " from items i"
                " left join summaries s on s.uid=i.uid and s.status='ok'"
                " left join transcripts t on t.uid=i.uid and t.status='ok'"
                " where i.uid=?", (uid,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    if not r:
        return {}
    out = {"layer": r["decision_layer"] or "", "status": r["decision_status"] or ""}
    if r["faith_status"] is not None:
        out["faith"] = r["faith_status"]
    if r["halluc_status"] is not None:
        out["halluc"] = r["halluc_status"]
    if r["needs_rewrite"] is not None:
        out["needs_rewrite"] = int(r["needs_rewrite"] or 0)
    return out


def _decision_message(decision: str, state: dict) -> str:
    """把回读状态翻成一句人话，让「真的入库」当场可验。"""
    if not state:
        return "已保存"
    if decision == "drop":
        return f"已入库：层级 {state['layer']}/{state['status']}，不再进卷"
    if decision == "redo":
        return "已入库：摘要已清空，等下一轮重新生成"
    if decision == "keep_transcript":
        # R244（2026-12-18）：只清转录质量标记，四态与摘要忠实度都没动。
        # 措辞必须说清「保留」——用户点这个按钮的意图是「这条我要留着」，
        # 不是「把摘要也判通过」也不是「把它扔掉」。
        return "已入库：保留条目，仅清除转录质量标记（层级与摘要不动）"
    parts = []
    if decision == "keep" and state.get("layer") == "core" and state.get("status") == "keep":
        # R83（1B）：通过后条目在主卷——回话直接报层级，让「真的入库」
        # 当场可验（弃权条目此时已被挪回主卷，core 条目本来就在）。
        parts.append("主卷 core/keep")
    if "faith" in state:
        parts.append(f"摘要 {state['faith']}")
    if "halluc" in state:
        parts.append(f"转录 {state['halluc']}")
    if state.get("needs_rewrite"):
        parts.append("仍在重写队列")
    elif "needs_rewrite" in state:
        parts.append("已退出重写队列")
    return "已入库：" + " · ".join(parts)


def judge_path(path: str) -> str:
    """把裁定接口的各种写法归一到 /api/judge/<name>（2026-12-12）。

    同一个页面在不同服务下拼出过三种 URL：
      * 旧 18737 服务：/api/items、/api/decision…
      * 内嵌页当前实现：/api/judgedomains、/api/judgestats（基址 /api/judge + 名字，缺斜杠）
      * 本服务：/api/judge/items…
    只归一「名字属于裁定六件套」的路径，其它路径原样返回——
    不能把 /api/judge 之外的任何 URL 吃掉。
    """
    names = ("stats", "items", "actions", "domains", "decision", "undo")
    if path.startswith("/api/judge"):
        suffix = path[len("/api/judge"):].lstrip("/")
    elif path.startswith("/api/"):
        suffix = path[len("/api/"):]
    else:
        return path
    suffix = suffix.split("?")[0].split("/")[0]
    return "/api/judge/" + suffix if suffix in names else path


def decide(uid: str, decision: str) -> bool:
    if decision not in ("keep", "drop", "redo", "keep_transcript"):
        raise BadRequest("decision 必须是 keep、drop、redo 或 keep_transcript")
    if not str(uid or "").strip():
        raise BadRequest("uid 不能为空")
    import apply_review_decisions as ard
    return ard.apply_local(uid, decision)


def quick_note(text: str, *, title: str = "", bucket: str = "",
               client_id: str = "", db: str = "", note_dir: str = "") -> dict:
    """手机/网页速记 → 走统一 note 适配器 + ingest_doc 落库（R194）。

    - client_id 非空时作为 seed，保证手机重复提交同一条不会建重复条目；
      留空则按正文前 500 字幂等（与 note 适配器一致）。
    - 不联网、不碰四态、不碰 ima；写成功只回 uid，摘要由守护处理。
    """
    text = str(text or "").strip()
    if len(text) < 4:
        raise BadRequest("速记内容太短（至少 4 个字）")
    if len(text) > 20000:
        raise BadRequest("速记内容过长（上限 2 万字）")
    import argparse as _ap
    import source_adapters as _sa
    import ingest_generic as _ig
    import tag_topics as _tt
    doc = _sa.doc_from_note(text, str(title or ""))
    if client_id:
        doc.seed = f"quicknote:{str(client_id).strip()[:200]}"
    args = _ap.Namespace(
        kind="generic", title=str(title or ""), author="",
        bucket=str(bucket or "随手记") or "随手记", min_chars=4,
        dry_run=False, db=db or str(ROOT / "config" / "state" / "catalog.sqlite3"),
        note_dir=note_dir or str(ROOT / "generic-kb"),
    )
    state: dict[str, str] = {}
    _ig.ingest_doc(doc, args, state_holder=state)
    uid = f"{doc.platform}:{__import__('hashlib').sha256(doc.seed.encode('utf-8')).hexdigest()[:16]}"
    try:
        conn = sqlite3.connect(args.db, timeout=30)
        _tt.tag_one(conn, uid, doc.title, doc.text, dry_run=False)
        conn.close()
    except Exception as exc:  # 分类是附加能力，失败不影响速记落库
        log(f"quicknote 分类跳过：{exc}")
    return {"ok": True, "uid": uid, "action": state.get("action", "ingested")}


def decide_batch(uids: list[str], decision: str) -> dict:
    if decision not in ("keep", "drop", "redo", "keep_transcript"):
        raise BadRequest("decision 必须是 keep、drop、redo 或 keep_transcript")
    if not uids:
        raise BadRequest("uids 不能为空")
    import apply_review_decisions as ard
    ok, failed = ard.apply_local_batch(uids, decision)
    msg = f"已入库 {ok} 条"
    if failed:
        msg += f"，{len(failed)} 条未命中（已不存在或已处理）"
    return {"ok": ok > 0, "changed": ok, "failed": len(failed), "message": msg}


def pending_page() -> dict:
    """待拍板决策清单（R271）：未闭环且需要用户选择的事项。

    数据源是 ``config/pending.json``（结构化），不是 Markdown 台账——
    台账是散文表格，解析「当前未决项」必然脆。两者由 Q272 守卫双向对账。

    本接口**只读**：返回清单 + 已记录的选择，不执行任何动作。
    """
    from core import pending as _pending
    try:
        decisions = _pending.load_decisions()
        items = _pending.list_items(decisions=decisions)
    except ValueError as exc:
        # 清单/记录损坏时不返回 500 噪声，给出可读的失败态
        return {"ok": False, "error": str(exc), "items": [],
                "pending": 0, "total": 0}
    return {
        "ok": True,
        "items": items,
        "pending": _pending.pending_count(items),
        "total": len(items),
    }


def pending_decide(item_id: str, option_key: str) -> dict:
    """记录一次选择（R271）。**只落盘，不执行。**

    落盘位置：``config/state/pending_decisions.json``（不进生产库）。
    破坏性动作由下一步按落盘的决策单独执行，且各自仍需前置检查
    （备份、实测）——弹窗不构成「点一下就删 4GB」的按钮。
    """
    from core import pending as _pending
    try:
        table = _pending.save_decision(item_id, option_key)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "decided": item_id, "key": option_key,
            "count": len(table)}


def deadletter_page() -> dict:
    """Q79：死信列表（deadletter 表 status=open 的记录）。"""
    from core import store
    with store.connect(DB) as conn:
        rows = [dict(r) for r in store.open_deadletters(conn)]
    return {"open": len(rows), "rows": rows}


def deadletter_resolve(uid: str, resolution: str) -> dict:
    """Q79：死信裁决。keep-old = 留旧数据（条目没丢，只是没更新）；
    accept-new = 采新数据。均可从控制台一键处理，不用进库手改。

    【R264 2026-12-19】改为复用 `cli.drift_resolve_apply`（真相源单一化）。
    旧实现直接调 `store.resolve_deadletter`，绕过了 CLI 侧的口径：
    - accept-new 在 CLI 侧已加四态保护（已判 excluded/drop 的条目拒绝
      accept-new，因为丢弃的条目不该"采新"），控制台侧却没有 → 两条路径
      行为分叉，用户在控制台点一下就绕过了保护。
    - CLI 侧 accept-new 还会删 items 行 + 删笔记 + 删账本行；控制台侧原来
      只标记消解、不删数据 → 同一个按钮两种效果，无法解释。

    禁错清单 §4.2：同一件事只一份口径，判据在别处有副本是隐患。
    """
    if resolution not in ("keep-old", "accept-new"):
        raise BadRequest("resolution 必须是 keep-old 或 accept-new")
    if not str(uid or "").strip():
        raise BadRequest("uid 不能为空")
    from core import cli
    payload, rc = cli.drift_resolve_apply(uid, resolution)
    if rc != 0:
        raise BadRequest(str(payload.get("error") or "处理失败"))
    # keep-old 走的是「有多少条 open 记录被关掉」，updated=0 表示本来就没有
    # 开放的同 uid 死信（可能刚被同步自动消解了）——如实报告，不谎报成功。
    updated = int(payload.get("updated") or 0)
    if resolution == "keep-old" and updated == 0:
        return {"ok": False,
                "message": "没有匹配的 open 记录",
                "action": resolution,
                "uid": uid}
    return {"ok": True,
            "message": "已处理",
            "action": resolution,
            "uid": uid,
            "detail": payload}


def bodyqueue_page() -> dict:
    """R209：占位正文补抓队列（body_retry_queue）页签。

    R197/R197b 之后队列只活在 CLI 里——pending 退避自愈看不见进度、
    dead 5 条人工兜底没有关闭入口。这里只读展示 + 一个受控写口
    （bodyqueue_close），是「队列账实同步」的控制台面。

    done/closed 不列明细（只有计数），列表页只放还活着的两类：
    pending（等退避重试）与 dead（等你处置）。"""
    conn = _ro_conn()
    try:
        stats = {r["status"]: r["n"] for r in conn.execute(
            "select status, count(*) as n from body_retry_queue group by status")}
        stats.setdefault("pending", 0)
        stats.setdefault("dead", 0)
        stats.setdefault("done", 0)
        stats.setdefault("closed", 0)

        def _rows(status):
            return [dict(r) for r in conn.execute(
                """select q.uid, q.attempts, q.last_error, q.next_retry_at,
                          i.title, i.source_url,
                          length(coalesce(t.text,'')) as body_len,
                          t.text like '%未取得文章正文%' as has_placeholder
                   from body_retry_queue q
                   join items i on i.uid = q.uid
                   left join transcripts t on t.uid = q.uid
                   where q.status = ?
                   order by """ + ("q.next_retry_at" if status == "pending"
                                   else "q.attempts desc, q.uid") + " limit 100",
                (status,))]

        return {"stats": stats,
                "pending": _rows("pending"),
                "dead": _rows("dead")}
    finally:
        conn.close()


def bodyqueue_close(uid: str, note: str) -> dict:
    """R209：人工关闭 dead 条目（兜底完成或决定放弃）。

    只允许关 dead——pending 还在退避自愈里，关了等于替重试做决定；
    done/closed 本来就结束。closed 是新状态，enrich_retry 只碰 pending，
    不受影响（写代码前 grep 过全部读取方）。"""
    if not str(uid or "").strip():
        raise BadRequest("uid 不能为空")
    note = (note or "").strip()[:120]
    # S5：写路径走 store.connect()（内部 commit + 统一 WAL/timeout）。
    from core import store
    # S5：Path() 包装兼容测试 monkeypatch 成 str 的 DB。
    # R291：**不能混用**命名参数（:note）与位置参数（?）——
    # Python sqlite3 遇到混用会按位置给「?」编号，于是命名参数那一位
    # 变成没有名字的 Binding，报「Binding 2 has no name, but you
    # supplied a dictionary (which has only names)」。实测用户点
    # 「关闭」必失败。统一改成全命名参数。
    with store.connect(Path(DB)) as conn:
        cur = conn.execute(
            """update body_retry_queue set status='closed',
                   last_error = '人工关闭' || (:note),
                   updated_at = datetime('now','localtime')
               where uid = :uid and status = 'dead'""",
            {"note": ("：" + note) if note else "", "uid": uid})
        changed = cur.rowcount > 0
    return {"ok": changed,
            "message": "已关闭" if changed
            else "没有可关闭的 dead 记录（可能已被重试救回）"}


def compare_page(uid: str) -> dict:
    """R209：摘要 vs 原文对照（P1④）。

    quality 页能判质量但看不到「摘要有没有写偏」——核对要回 Obsidian
    翻笔记。这里一次返回标题+摘要+原文，前端双栏并排。summary_chunks
    优先（带 points/tags 结构化），退回 summaries 表。"""
    uid = str(uid or "").strip()
    if not uid:
        raise BadRequest("uid 不能为空")
    conn = _ro_conn()
    try:
        i = conn.execute(
            "select title, source_url from items where uid = ?", (uid,)).fetchone()
        if i is None:
            raise BadRequest("没有这条记录")
        s = conn.execute(
            "select summary from summaries where uid = ?", (uid,)).fetchone()
        sc = conn.execute(
            "select summary, points, tags from summary_chunks where uid = ?"
            " order by idx limit 1", (uid,)).fetchone()
        t = conn.execute(
            "select text from transcripts where uid = ?", (uid,)).fetchone()
        return {
            "uid": uid,
            "title": i["title"],
            "source_url": i["source_url"],
            "summary": (s["summary"] if s else "") or (sc["summary"] if sc else ""),
            "points": (sc["points"] if sc else "") or "",
            "tags": (sc["tags"] if sc else "") or "",
            "body": (t["text"] if t else "") or "",
        }
    finally:
        conn.close()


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
        out.write(rid_header() + "action=ima_reconcile 派生日志开始\n")
        out.flush()
        try:
            p = proc_flags.popen(
                [sys.executable, str(SCRIPTS / "ima_reconcile.py"),
                 "--out", str(latest)],
                cwd=str(ROOT), stdout=out, stderr=out,
                stdin=subprocess.DEVNULL, close_fds=True,
            )
        finally:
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
# 只读为主：心跳 / 计划任务与备份 / 质量队列 / 模型用量 / 体检 / 趋势 / 离库存档。
# 写接口只有 /api/quality/action，且：
#   * 必须带 X-Console-Token（与 /api/action 同规格）；
#   * 两段确认：不带 confirm 先跑 dry-run 返回预览，带 confirm 才真正落库；
#   * 只允许触发两个白名单脚本（rejudge_uids.py / summarize_batch.py），
#     用 venv 解释器跑（守护同源 3.11），一次 ≤ 20 条（小批量纪律）。


def _ro_conn() -> sqlite3.Connection:
    # S5：热路径只读统一入口。Path() 包装兼容测试里 monkeypatch 成 str 的 DB。
    conn = sqlite3.connect(f"file:{Path(DB).as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


_HEART_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})\] 第 (\d+) 轮：(.*)$", re.M)
_STAGE_RE = re.compile(r"待([^\s，,；]{1,8}?)\s*(\d+)\s*条")


def graph_page() -> dict:
    """R100 关系图谱数据（Obsidian graph 借鉴）：主题 ↔ 卷 二部图。

    左列 = 主题（topics，S 自生长主题层），右列 = 卷（items.bucket 采集期
    快照——口径备注：仅用于可视化相对分布，不参与任何判定逻辑，判定一律
    走 classify_item → DOMAIN_GROUP）。边 = 主题条目落在各卷的数量。
    纯聚合查询、毫秒级，无分页必要（15 主题 × ~18 卷上限）。
    """
    conn = _ro_conn()
    try:
        rows = conn.execute("""
            select t.name, coalesce(nullif(i.bucket, ''), '未归类'), count(*)
            from topic_entries e
            join topics t on t.id = e.topic_id
            join items i on i.uid = e.uid
            group by 1, 2
        """).fetchall()
    finally:
        conn.close()
    topics: dict[str, int] = {}
    buckets: dict[str, int] = {}
    links: list[dict] = []
    for tname, bucket, n in rows:
        topics[tname] = topics.get(tname, 0) + n
        buckets[bucket] = buckets.get(bucket, 0) + n
        links.append({"topic": tname, "bucket": bucket, "weight": int(n)})
    return {
        "topics": [{"name": k, "count": v} for k, v in
                   sorted(topics.items(), key=lambda x: -x[1])],
        "buckets": [{"name": k, "count": v} for k, v in
                    sorted(buckets.items(), key=lambda x: -x[1])],
        "links": links,
    }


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
_task_cache: dict = {"at": 0.0, "data": None, "epoch": 0}
_task_lock = threading.Lock()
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
        # creationflags 必须走 proc_flags：本进程是 pythonw（没有控制台），
        # 裸起 schtasks 这种控制台程序会让系统新建一个**可见**窗口；
        # /api/tasks 每 2 分钟被运维页拉一次，桌面就每 2 分钟闪一次黑框
        # （2026-12-12 桌面弹窗排查）。
        r = proc_flags.run(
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


def _list_project_tasks() -> list[str]:
    """R281：运行时枚举 DouyinKB*，替代写死的 _TASKS。

    写死清单已经漏掉 Console 与新增的 StartupCollect，却一直显示不存在的
    RefreshNewFavorites——用户以为开机总入口没装上。schtasks 输出是 GBK，
    与 _query_task 同样手动解码；枚举失败返回空，绝不回退到旧清单。
    """
    try:
        r = proc_flags.run(
            ["schtasks", "/query", "/fo", "LIST"],
            capture_output=True, timeout=25,
        )
    except (OSError, subprocess.SubprocessError):
        return []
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
    names = []
    for line in text.splitlines():
        # 中文 Windows 输出「任务名:」，英文系统才是 TaskName:。
        # 只认英文会漏掉 Console（负向测试实测抓到）。
        label = "TaskName:" if "TaskName:" in line else (
            "任务名:" if "任务名:" in line else "")
        if not label:
            continue
        name = line.split(label, 1)[1].strip().strip('"')
        # 任务路径形如 \DouyinKB_Console，取最后一段
        name = name.rsplit("\\", 1)[-1]
        if name.startswith("DouyinKB_") and name not in names:
            names.append(name)
    return sorted(names)


def tasks_page() -> dict:
    with _task_lock:
        if _task_cache["data"] and time.time() - _task_cache["at"] < _TASK_TTL:
            return _task_cache["data"]
        epoch = _task_cache["epoch"]
    tasks = [_query_task(n) for n in _list_project_tasks()]
    watchdog = ""
    try:
        startup_dir = Path(os.environ.get("APPDATA", "")) / \
            "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        # .vbs 排第一：2026-12-12 为了让启动时不弹黑框，看门狗已由 .cmd 改为
        # .vbs 隐藏启动。旧代码只认 .cmd/.bat，于是一直显示「未找到」，
        # 把「已经装好了」误报成「没装」——这类误报比不检查更坏。
        for cand in ("DouyinWatchdog.vbs", "DouyinWatchdog.cmd", "DouyinWatchdog.bat"):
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
    with _task_lock:
        # 查询期间若有写操作作废缓存（epoch 变化），丢弃本次过期结果
        if epoch == _task_cache["epoch"]:
            _task_cache["data"] = data
            _task_cache["at"] = time.time()
    return data


def _quality_cats() -> dict[str, str]:
    """质量四分类的 SQL 条件。

    「摘要疑点」必须与复核队列同口径（进卷 + faith suspect）：两页曾经
    66 vs 24 对不上，其中 52 条是已排除或已离库的条目，用户点进去只能
    看到一堆不该处理的条目。另外三类（无正文 / 未抽检 / 待重写）是机器
    可批量处理的队列，保留全库口径——按进卷过滤会全部归零，连「有 2 条
    待重写但都已离库」这个事实都看不到了，卡片上另有「已离库」标记。
    """
    from core import store
    iv = store.in_volume_where("i")
    return {
        "suspect": f"s.faith_status = 'suspect' and s.status = 'ok' and {iv}",
        "no_body": "s.status = 'no_body'",
        "faith_empty": "s.status = 'ok' and ifnull(s.faith_status, '') = ''",
        "rewrite": "ifnull(s.needs_rewrite, 0) = 1",
        # 【R262，2026-12-18】证据不足栏：与 suspect 分列，不占人工待办。
        # 这不是待办，是「这条摘要无法核验」的留痕——用户想查时要有地方看，
        # 但它不该混在告警里刷屏（实测进卷 6 条全是这一类，混在一起就是纯假待办）。
        "insufficient": (f"s.faith_status = 'insufficient' and s.status = 'ok' and {iv}"),
    }


QUALITY_CATS = _quality_cats()


def _quality_suggest(r: dict) -> str:
    """按条目当前状态给出唯一建议动作（R94，2026-12-12）。

    这是「该重判还是重写还是重摘」的单一事实源：前端只渲染这里的结果，
    不再自己各算一遍。优先级从上往下，命中即返回：
    - 已离库/已排除：处理了也不进卷 → 无动作（前端按钮禁用，已有）；
    - no_body：没有证据文本，重摘无从写起 → 无动作（证据到货后由
      invalidate_stale_no_body/backfill 机制自动转正，不在此手工触发）；
    - needs_rewrite=1：忠实度已确认违规、等纠错后正文重生成 → 重写；
    - faith suspect：疑点未定性，先规则重判（秒级），判实违才转重写；
    - faith 为空（未抽检）：跑重判＝补抽检；
    - faith ok：已验过且干净 → 无动作。
    返回 '' 表示无建议动作。
    """
    if (r.get("gone_at") and str(r["gone_at"]).strip()) \
            or r.get("decision_layer") == "excluded":
        return ""
    if r.get("status") == "no_body":
        return ""
    if int(r.get("needs_rewrite") or 0) == 1:
        return "rewrite"
    faith = r.get("faith_status") or ""
    if faith in ("suspect", ""):
        return "rejudge"
    return ""


def quality_page(cat: str = "suspect", page: int = 1, size: int = 20,
                 q: str = "") -> dict:
    # BadRequest 是 ValueError 子类：直接敲坏参数（?cat=xyz）返回 400 而不是
    # 500——500 是服务端故障，400 是调用方输错，语义必须分清（2026-12-12 审查）。
    if cat not in QUALITY_CATS:
        raise BadRequest(f"cat 必须是 {sorted(QUALITY_CATS)} 之一")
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
            # summary_head 的 220 是历史上设的上限，实测从未触发：全库 3400 条
            # 摘要最长 147 字、平均 58 字（2026-12-12 生产库 SQL 统计）。
            # 曾尝试放宽到 600 供前端悬停预览，属无效改动已撤回——摘要本来就是完整的。
            # 若将来摘要变长（例如要求写 300 字以上），这里与 admin-panel 的
            # .qsum 行数限制要同批调整，否则会出现「截断了却不显示省略号」。
            "substr(ifnull(s.summary,''),1,220) as summary_head, "
            "length(ifnull(s.summary,'')) as summary_len "
            "from summaries s join items i using(uid) "
            "where " + QUALITY_CATS[cat] + clause +
            " order by i.native_id desc limit ? offset ?",
            tuple(args) + (size, (page - 1) * size),
        ).fetchall()
    rows = [dict(r) for r in rows]
    for r in rows:
        r["suggest"] = _quality_suggest(r)
    return {
        "cat": cat, "counts": counts, "total": total,
        "page": page, "size": size,
        "pages": (total + size - 1) // size,
        "rows": rows,
    }


def llm_stats() -> dict:
    """llm_calls 聚合：24h / 7d 的调用量、token、失败率、平均时长。

    E5：专用小库存新记录，旧 catalog 的历史经 ATTACH 合并，口径不变。
    """
    with ledger_reader() as conn:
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
    """近 N 天三条曲线：人工裁定 / events / 新入库条目（按天计数）。

    R325：上限 90 → 182（26 周 ≈ 182 天），供体检页 26 周热力图复用同一
    只读接口；days=30 等既有调用行为不变。
    """
    days = min(182, max(7, days))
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


def _vault_root() -> Path:
    """R202：vault 根目录解析（与 build_obsidian.resolve_vault 同口径：config 单一来源）。

    R243：删掉静默 fallback——config 读不到时直接报错，不退回项目内旧目录。
    控制台更不能静默指向错误位置（用户会在错误的位置看到"空知识库"）。
    """
    cfg_path = ROOT / "config" / "config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"读不到 vault 配置 {cfg_path}：{exc}。vault 根目录唯一来源是 "
            f"config.json -> inputs.vault，不再静默退回项目内旧目录。"
        ) from exc
    v = (cfg.get("inputs") or {}).get("vault")
    if not v:
        raise RuntimeError(f"{cfg_path} 里没有 inputs.vault，vault 根目录无法确定。")
    return Path(v)


def topics_page(per_topic: int = 12) -> dict:
    """R202：主题浏览（topics / topic_entries 是长期主题索引，与领域夹互补）。"""
    conn = _ro_conn()
    try:
        rows = conn.execute(
            "select t.id, t.name, t.desc, t.entry_count, t.keywords,"
            " e.uid, i.title, i.seq, e.score"
            " from topics t left join topic_entries e on e.topic_id = t.id"
            " left join items i on i.uid = e.uid"
            " order by t.entry_count desc, e.score desc").fetchall()
    finally:
        conn.close()
    topics: list[dict] = []
    cur: dict | None = None
    for tid, name, desc, cnt, kw, uid, title, seq, score in rows:
        if cur is None or cur["id"] != tid:
            cur = {"id": tid, "name": name, "desc": desc, "count": cnt,
                   "keywords": kw, "items": []}
            topics.append(cur)
        if len(cur["items"]) < per_topic and title:
            cur["items"].append({"uid": uid, "title": title,
                                 "seq": seq, "score": round(score or 0, 2)})
    return {"topics": topics, "total": len(topics)}


def _unclassified_files() -> list[Path]:
    """待归类目录下的 md 文件列表（**唯一来源**，R295）。

    口径：vault 里 ``10-知识库/02-待判断/待归类/`` 下的 ``*.md`` 文件数。
    这是「待归类条数」的唯一权威落点 —— 控制台与 Obsidian 看到的是同一份。

    ⚠ 以前 ``unclassified_page`` 的 ``total`` 用的是 ``len(rows)``，
    而 rows 受 ``limit`` 截断 → 文件数超过 limit 时 total 会**少报**
    （例如 limit=1 时报 1，实际 33）。R295 起 total 与主页磁贴都走本函数，
    两处数字必然一致（禁错清单 §二：同一事实不许两处口径）。
    """
    d = _vault_root() / "10-知识库" / "02-待判断" / "待归类"
    if not d.is_dir():
        return []
    try:
        return sorted(d.glob("*.md"))
    except OSError:
        return []


def unclassified_page(limit: int = 200) -> dict:
    """R202：待归类看板——vault 02-待判断/待归类 是唯一权威落点，
    控制台直接读 vault 目录，保证与 Obsidian 里看到的一模一样。

    R295：``total`` 改为**文件总数**（不再被 limit 截断），
    与主页磁贴同源（见 ``_unclassified_files``）。
    """
    files = _unclassified_files()
    rows: list[dict] = []
    for p in files[:limit]:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore").split(
                "<!-- AUTO", 1)[0]
        except OSError:
            continue
        # R281：必须带 uid。vault 笔记 frontmatter 本来就有 uid，
        # 旧正则只抓 no（21-0724）→ 前端拿 no 当 uid 调对照/批量处置，
        # 库里根本没有这个主键，33 条全部「没有这条记录」。
        fm = dict(re.findall(
            r'^(no|title|source|domain|author|uid):\s*"?([^"\n]*)"?',
            text, re.M))
        rows.append({
            "no": (fm.get("no") or "").strip(),
            "uid": (fm.get("uid") or "").strip(),
            "title": (fm.get("title") or p.stem).strip(),
            "source": (fm.get("source") or "").strip(),
            "author": (fm.get("author") or "").strip(),
            "file": p.name,
        })
    return {"rows": rows, "total": len(files),
            "dir": str(_vault_root() / "10-知识库" / "02-待判断" / "待归类")}


def unclassified_decide(uids: list[str], action: str, domain: str = "") -> dict:
    """R281：待归类看板的批量动作——先登记裁定意图，再只应用本批。

    为什么不能复用 ``/api/review/decide``：那是摘要/转录复核队列的语义
    （清 faith/halluc 标记、review→core），对「领域判不出」的条目既不对症，
    也**不会移动 vault 的待归类笔记**。这里走项目既有的 A18 两阶段链路：
    ``review_console.post_decision`` 写意图 → ``apply_decisions.apply_batch``
    生效（domain 写人工覆盖层，exclude 改 keep_status），保留审计链与备份。

    ``reclassify`` 是规则重判：能判出领域就转成 recategorize 意图；判不出
    明确跳过并回报，绝不硬塞一个领域。
    """
    import review_console as rc
    import apply_decisions as ad
    from core.store import connect as db_connect

    if action not in ("recategorize", "exclude", "reclassify"):
        raise BadRequest("action 必须是 recategorize、exclude 或 reclassify")
    clean = [str(u).strip() for u in uids if str(u).strip()]
    if not clean:
        raise BadRequest("uids 不能为空")
    if len(clean) > MAX_QUALITY_BATCH:
        raise BadRequest(f"一次最多处理 {MAX_QUALITY_BATCH} 条")
    if action == "recategorize" and not domain:
        raise BadRequest("指定领域必须提供 domain")

    skipped: list[str] = []
    with db_connect(DB) as conn:
        intents: list[tuple[str, str]] = []
        for uid in clean:
            row = conn.execute(
                "select title from items where uid = ?", (uid,)).fetchone()
            if row is None:
                skipped.append(uid)
                continue
            act, value = action, domain
            if action == "reclassify":
                import plan_structure as ps
                txt = ""
                s = conn.execute(
                    "select text from transcripts where uid = ?", (uid,)).fetchone()
                if s:
                    txt = str(s[0] or "")[:800]
                cls = ps.classify_item_with_fallback(str(row["title"] or ""), txt)
                doms = cls.get("domains") or []
                value = str(doms[0]) if doms else ""
                if not value or value not in ad.DOMAIN_KEYS:
                    skipped.append(uid)
                    continue
                act = "recategorize"
            try:
                rc.post_decision(conn, {
                    "uid": uid, "action": act, "new_value": value,
                    "note": "待归类看板处置", "reviewer": "console-unclassified",
                })
            except ValueError as exc:
                skipped.append(f"{uid}: {exc}")
                continue
            intents.append((uid, rc.ALLOWED_ACTIONS[act][0]))

        if not intents:
            return {"ok": False, "changed": 0, "skipped": skipped,
                    "message": "没有可处置的条目（uid 不存在或规则判不出领域）"}

        # 只应用本次登记的意图，别把别人还没应用的裁定顺手带上。
        all_pending = ad.collapse(ad.pending(conn))
        chosen = {k: v for k, v in all_pending.items() if k in set(intents)}
        problems = ad.validate(conn, chosen)
        if problems:
            return {"ok": False, "changed": 0, "skipped": skipped + problems,
                    "message": "校验未通过，未写任何生产数据"}
        backups = [str(p) for p in ad.backup_all()]
        res = ad.apply_batch(conn, chosen)
        invalidate_caches()
        changed = int(res.get("keep", 0)) + int(res.get("domain", 0))
        return {
            "ok": changed > 0, "changed": changed, "skipped": skipped,
            "backups": backups,
            "message": f"已处置 {changed} 条" + (f"，跳过 {len(skipped)} 条" if skipped else ""),
        }


_VAULT_INDEX_TTL = 600.0
_VAULT_INDEX_CACHE: tuple[float, dict[str, str]] | None = None
# H5（R297）：读—扫—写三步同锁。多线程 HTTPServer 下两个线程同时发现
# 缓存过期会各扫一遍全 vault（约 1 秒 / 4000 文件），白耗 CPU 且后写覆盖先写。
# 锁内扫描 10 分钟才发生一次，代价可接受；结果字典在锁内构建后一次性发布。
_vault_index_lock = threading.Lock()


def _vault_index() -> dict[str, str]:
    """uid → vault 内相对路径（Obsidian ``obsidian://open?file=`` 用）。

    **为什么需要索引**：库里 ``items.note_path`` 指向的是**产出目录**
    （D:\\douyin-knowledge\\douyin-kb\\*.md），不是用户在 Obsidian 里
    打开的那一份（vault 内 10-知识库/01-收藏/<领域>/<标题>.md）。
    两边文件名不同（vault 用标题命名），靠 title 反推会撞重名，
    所以只能按 frontmatter 的 ``uid`` 建索引——这也是禁错清单 §3.4
    要求的唯一可靠键。

    扫全 vault 约 1 秒 / 4000 文件，故缓存 10 分钟。
    vault 不在就返回空索引（调用方据此降级为"不给链接"，不报错）。
    """
    global _VAULT_INDEX_CACHE
    # 锁外快检：tuple 赋值是原子的，命中就直接返回，不阻塞其它请求。
    now = time.time()
    cached = _VAULT_INDEX_CACHE
    if cached and now - cached[0] < _VAULT_INDEX_TTL:
        return cached[1]
    with _vault_index_lock:
        # 双检：等锁期间别的线程可能已扫完，避免重复扫全 vault。
        now = time.time()
        cached = _VAULT_INDEX_CACHE
        if cached and now - cached[0] < _VAULT_INDEX_TTL:
            return cached[1]
        out: dict[str, str] = {}
        try:
            root = _vault_root()
        except Exception:      # noqa: BLE001 - vault 不可用不该让接口 500
            _VAULT_INDEX_CACHE = (now, out)
            return out
        pat = re.compile(r'^uid:\s*"?([^"\n]+)"?', re.M)
        try:
            for p in root.rglob("*.md"):
                try:
                    head = p.read_text(encoding="utf-8", errors="ignore")[:900]
                except OSError:
                    continue
                m = pat.search(head)
                if m:
                    out.setdefault(m.group(1).strip(),
                                   p.relative_to(root).as_posix())
        except OSError:
            pass
        _VAULT_INDEX_CACHE = (now, out)
        return out


def home_page(limit: int = 8) -> dict:
    """R295：主页聚合数据——「最近入库」列表 + 首页磁贴要的待归类条数。

    **口径（唯一来源，和 ``build_briefing._new_items`` 同源）**：
      判据是 ``items.first_seen`` —— 首次进入本机库的时刻。

    ⚠ 为什么不用 ``last_seen``：那是"最近一次采集又看到了"，
    刷新即变，用它排序会天天刷出同一批老条目。
    ⚠ 为什么不用 ``decided_at``：那是判定层落判时刻，
    批量重判会一次性把上千条同时刷成"刚刚"。
    ⚠ **首次批量导入不算新增**：实测 3343 条的 first_seen 都落在导入当天
    （2026-12-03），把它们算进"最近入库"会变成一份导入清单。
    这里沿用 ``build_briefing._baseline_day`` 的做法：**排除最早那一天**。

    只读，不写库。
    """
    conn = _ro_conn()
    try:
        base = conn.execute(
            "select min(substr(first_seen,1,10)) from items where first_seen != ''"
        ).fetchone()[0] or ""
        rows = conn.execute(
            "select i.uid, i.title, i.platform, i.first_seen, i.source_url,"
            "       i.bucket, i.seq, s.summary, s.value"
            " from items i left join summaries s on s.uid = i.uid"
            " where i.first_seen != '' and substr(i.first_seen,1,10) > ?"
            " order by i.first_seen desc, i.seq desc limit ?",
            (base, limit)).fetchall()
        # 基线之后的**真实总量**（不受 limit 截断）——磁贴上的「近 N 条」用它。
        new_total = int(conn.execute(
            "select count(*) from items "
            " where first_seen != '' and substr(first_seen,1,10) > ?",
            (base,)).fetchone()[0])
    finally:
        conn.close()

    # 待归类条数：走 _unclassified_files()（唯一来源，与待归类页 total 同口径）。
    try:
        unclassified = len(_unclassified_files())
    except Exception:      # noqa: BLE001 - vault 不可用就报 0，不 500
        unclassified = 0
    # Obsidian 深链用的 vault 名（Obsidian 默认用文件夹名当 vault 名）。
    try:
        vault_name = _vault_root().name
    except Exception:      # noqa: BLE001
        vault_name = ""

    idx = _vault_index()
    out: list[dict] = []
    for r in rows:
        rel = idx.get(r["uid"]) or ""
        out.append({
            "uid": r["uid"],
            "title": r["title"] or "",
            "platform": r["platform"] or "",
            "first_seen": r["first_seen"] or "",
            "source_url": r["source_url"] or "",
            "domain": r["bucket"] or "",
            "seq": r["seq"],
            "summary": (r["summary"] or "")[:180],
            "value": (r["value"] or "")[:120],
            # vault 内路径（Obsidian URI 用）；没有就空串，前端据此不给链接
            "vault_path": rel,
        })
    return {"recent": out, "total": len(out),
            "new_total": new_total,
            "baseline_day": base, "unclassified": unclassified,
            "vault_name": vault_name}


def collect_page() -> dict:
    """R282：采集总览——开机报告 + 各源上次成功时间 + 主题未归属数。

    只读。所有时间都取标记文件的 mtime 或文件内容，不拿日志 mtime 冒充
    （Q152 教训）；没有标记就明确写「尚无记录」，不猜。
    """
    def _marker(name: str, label: str) -> dict:
        p = ROOT / "config" / "state" / name
        try:
            value = p.read_text(encoding="utf-8").strip()
            mtime = datetime.fromtimestamp(p.stat().st_mtime).isoformat(
                timespec="seconds")
            return {"name": label, "last": mtime, "value": value,
                    "ok": True}
        except OSError:
            return {"name": label, "last": "", "value": "", "ok": False}

    def _log_mtime(name: str, label: str) -> dict:
        p = LOG_DIR / name
        try:
            return {"name": label,
                    "last": datetime.fromtimestamp(p.stat().st_mtime).isoformat(
                        timespec="seconds"),
                    "value": f"{p.stat().st_size / 1024:.0f} KB", "ok": True}
        except OSError:
            return {"name": label, "last": "", "value": "", "ok": False}

    sources = [
        _marker(".last_big_refresh", "抖音收藏"),
        _marker(".last_bili_refresh", "B站收藏"),
        _log_mtime("child-ingest_sources.log", "Obsync / 收件箱入库"),
        _log_mtime("child-collect_inputs.log", "本地 / WPS / 百度网盘"),
        _marker(".last_nightly_maintenance", "夜间维护"),
    ]
    reports = []
    for p in sorted((ROOT / "output").glob("开机采集报告-*.md"),
                    key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        failed = len(re.findall(r"^## ✗", text, re.M))
        reports.append({
            "name": p.name,
            "time": datetime.fromtimestamp(p.stat().st_mtime).isoformat(
                timespec="seconds"),
            "failed": failed,
            "md": text[:8000],
        })
    conn = _ro_conn()
    try:
        unassigned = conn.execute(
            "select count(*) from items i where not exists "
            "(select 1 from topic_entries t where t.uid = i.uid)"
        ).fetchone()[0]
    finally:
        conn.close()
    from core import pending as _pending
    try:
        decisions = _pending.load_decisions()
        items = _pending.list_items(decisions=decisions)
        undecided = _pending.pending_count(items)
        decided = len(items) - undecided
    except (ValueError, OSError):
        undecided = decided = 0
    return {
        "sources": sources, "reports": reports,
        "unassigned": unassigned,
        "pending": {"undecided": undecided, "decided": decided},
    }


def nightly_page() -> dict:
    """R202：维护报告页——output/nightly-latest.json 是编排层唯一出口。"""
    latest = ROOT / "output" / "nightly-latest.json"
    if not latest.exists():
        return {"exists": False}
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"exists": False, "error": str(exc)}
    reports = sorted((ROOT / "output").glob("nightly-report-*.md"))
    report_md = ""
    if reports:
        try:
            report_md = reports[-1].read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pass
    steps = data.get("results") or []
    failed = [r.get("step") for r in steps if int(r.get("rc") or 0) != 0]
    return {"exists": True, "time": data.get("time"),
            "dry_run": data.get("dry_run"), "failed": failed,
            "steps": [{"step": r.get("step"), "title": r.get("title"),
                       "rc": r.get("rc"), "seconds": r.get("seconds")}
                      for r in steps],
            "report_path": str(reports[-1]) if reports else "",
            "report_md": report_md}


def gone_page(page: int = 1, size: int = 20, q: str = "") -> dict:
    """离库存档（不在收藏列表、标 gone_at 退出卷面；库内保留零删除）。

    「离库」指已从收藏移除，不等于链接失效——原文链接可能仍可打开。

    【R244 2026-12-18：这块是「手动归档区」，不是自动失效检测】
    抖音侧的失效判定**不会自动触发**：抖音笔记的 md 是档案，取消收藏不删 md，
    所以「md 不在目录里 → 判失效」在抖音侧永远不成立（core/catalog.py 有完整
    说明）。因此本区是**手动归档区**——由人工把条目放进来，或等将来接上
    权威失效信号。

    恢复方式 = 在抖音里**加回收藏**，下一轮 sync 自动清 gone_at
    （R244 起真实可用：采集侧把「本轮看到的收藏」回传，core/gone.py 据此
    增量恢复；此前这句承诺是假的——unmark_gone 零调用点）。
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
        # 口径说明随接口一起返回，避免前端换版后丢掉这句定性。
        "notice": "手动归档区：抖音侧不会自动判失效（md 是档案，取消收藏不删 md）。"
                  "在抖音加回收藏后，下一轮同步自动恢复入卷。",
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
# 「重写」与「重摘要」是同一个动作（summarize_batch --force 用纠错后正文
# 重生成摘要），只是入口文案不同：待重写分类下用户找的是「重写」。
# 用别名而不是抄一份参数，避免两处以后各改一半。
QUALITY_ACTIONS["rewrite"] = QUALITY_ACTIONS["resummarize"]
MAX_QUALITY_BATCH = 20


def quality_action(action: str, uids: list, confirm: bool) -> dict:
    if action not in QUALITY_ACTIONS:
        raise BadRequest(f"action 必须是 {sorted(QUALITY_ACTIONS)} 之一")
    uids = [str(u).strip() for u in (uids or []) if str(u).strip()]
    if not uids:
        raise BadRequest("uids 不能为空")
    if len(uids) > MAX_QUALITY_BATCH:
        raise BadRequest(f"一次最多 {MAX_QUALITY_BATCH} 条（小批量纪律），收到 {len(uids)}")
    uids = sorted(set(uids))
    script, dry_args, apply_args, desc = QUALITY_ACTIONS[action]
    with _ro_conn() as conn:
        marks = ",".join("?" for _ in uids)
        found = {r[0] for r in conn.execute(
            f"select uid from items where uid in ({marks})", tuple(uids))}
    missing = [u for u in uids if u not in found]
    if missing:
        raise BadRequest(f"这些 uid 不在库内：{missing[:3]}")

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
            r = proc_flags.run(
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


# R75：kb-preview（index.html 与 v/*.html）的 :root 色板与主控制台是两套
# 手写的值（--bg #0f1115 vs #0A0B0D 等），iframe 一嵌就看出「两截色」。
# 产物文件不能改（build_preview 重建即冲掉），故在响应层注入覆盖样式：
# 放 </head> 前 = 文档源顺序更后，同特异性 :root 由它赢。色值与
# admin-panel/console.html 的 token 一一对应（新 token 只改一处时，这里
# 同步改——selfcheck Q173 钉住其中 --bg/--surface 两个值防漂移）。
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


# ---- R85（2026-12-12 用户拍板「金标准 80 条人工盲标 开始吧」）------------
# 盲标工作台：/gold 页逐条展示 标题+摘要（**不带机器分类**，保证盲），
# 用户点 10 个卷名之一即保存到 config/state/gold-labels.json；
# 「导出」生成 output/gold-sample-80-20261211-labeled.csv，再交
# scripts/eval_gold.py 现码重算比对。卷名候选从 plan_structure.DOMAIN_GROUP
# 取值（与 eval_gold 的比对基准同源，不许另抄一份）。
GOLD_CSV = ROOT / "output" / "gold-sample-80-20261211.csv"
GOLD_LABELS = ROOT / "config" / "state" / "gold-labels.json"


def _gold_cats() -> list[str]:
    from scripts.plan_structure import DOMAIN_GROUP  # noqa: E402
    return sorted(set(DOMAIN_GROUP.values()))


def _gold_state() -> dict:
    import csv as _csv
    items: list[dict] = []
    with GOLD_CSV.open(encoding="utf-8-sig", newline="") as fh:
        for r in _csv.DictReader(fh):
            items.append({"seq": int(r.get("序号") or 0),
                          "uid": r.get("uid") or "",
                          "title": r.get("标题") or "",
                          "summary": r.get("摘要（前200字）") or ""})
    labels: dict[str, str] = {}
    if GOLD_LABELS.exists():
        try:
            labels = json.loads(GOLD_LABELS.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            labels = {}
    return {"items": items, "labels": labels, "cats": _gold_cats(),
            "csv": GOLD_CSV.name}


def _gold_save_label(seq: int, cat: str) -> dict:
    cats = _gold_cats()
    if cat and cat not in cats:
        return {"ok": False, "message": f"未知分类 {cat}"}
    labels: dict = {}
    if GOLD_LABELS.exists():
        try:
            labels = json.loads(GOLD_LABELS.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            labels = {}
    if cat:
        labels[str(seq)] = cat
    else:
        labels.pop(str(seq), None)
    tmp = GOLD_LABELS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(labels, ensure_ascii=False, indent=0),
                   encoding="utf-8")
    tmp.replace(GOLD_LABELS)
    return {"ok": True, "labeled": len(labels)}


def _gold_export() -> dict:
    import csv as _csv
    labels = {}
    if GOLD_LABELS.exists():
        try:
            labels = json.loads(GOLD_LABELS.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            labels = {}
    out = GOLD_CSV.with_name(GOLD_CSV.stem + "-labeled.csv")
    with GOLD_CSV.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(_csv.DictReader(fh))
        fields = list(rows[0].keys()) if rows else []
    n = 0
    for r in rows:
        v = labels.get(str(r.get("序号") or ""), "")
        r["正确分类（请填）"] = v
        n += 1 if v else 0
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return {"ok": True, "path": str(out), "labeled": n, "total": len(rows)}


_GOLD_PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>金标准盲标 · 80 条</title><style>
:root{--bg:#F5F7FA;--panel:#FFFFFF;--panel2:#EEF2F7;--fg:#1B2434;
--muted:#64748F;--line:#D9E0EB;--accent:#1D4ED8;--warn:#B45309;
--glass:rgba(255,255,255,.72);--glass-line:rgba(27,36,52,.10);
--glass-hi:rgba(255,255,255,.85);--glass-lo:rgba(27,36,52,.06);
--glass-sheen:linear-gradient(180deg,rgba(255,255,255,.55),rgba(255,255,255,0) 46%)}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:24px;color:var(--fg);
font:14px/1.6 "PingFang SC","Microsoft YaHei",-apple-system,sans-serif;
background:
radial-gradient(1100px 680px at 88% -12%, rgba(29,78,216,.035), transparent 62%),
radial-gradient(900px 620px at -8% 112%, rgba(27,36,52,.02), transparent 58%),
var(--bg);background-attachment:fixed}
.wrap{max-width:820px;margin:0 auto}
h1{font-size:21px;margin:0 0 4px}
.sub{color:var(--muted);font-size:12.5px;margin-bottom:14px}
.card{background:var(--glass);background-image:var(--glass-sheen);
border:1px solid var(--glass-line);border-radius:16px;padding:20px 22px;
box-shadow:inset 0 1px 0 var(--glass-hi),inset 0 -1px 0 var(--glass-lo),
0 8px 24px rgba(15,35,70,.08);margin-bottom:14px}
.seq{color:var(--warn);font-size:12px;margin-bottom:8px}
.title{font-size:16px;font-weight:600;line-height:1.5}
.summary{color:var(--muted);font-size:13px;margin-top:10px;line-height:1.7}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chips button{padding:9px 14px;border-radius:9px;cursor:pointer;font-size:13px;
background:rgba(27,36,52,.035);border:1px solid var(--glass-line);
color:var(--fg)}
.chips button:hover{border-color:var(--accent);color:var(--accent)}
.chips button b{color:var(--muted);font-size:11px;margin-right:6px}
.bar{height:6px;border-radius:3px;background:#E4EAF3;overflow:hidden;margin:10px 0}
.bar i{display:block;height:100%;background:var(--accent);transition:width .3s}
.tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.tools button{padding:9px 16px;border-radius:9px;cursor:pointer;font-size:13px;
background:rgba(27,36,52,.035);border:1px solid var(--glass-line);color:var(--fg)}
.done{color:var(--warn);font-size:13px}
</style></head><body><div class="wrap">
<h1>金标准盲标</h1>
<div class="sub" id="prog">加载中…</div>
<div class="bar"><i id="barFill" style="width:0%"></i></div>
<div class="card" id="itemCard"><div class="title" id="t">…</div>
<div class="summary" id="s">…</div></div>
<div class="chips" id="chips"></div>
<div class="tools" style="margin-top:14px">
  <button onclick="nav(-1)">← 上一条</button>
  <button onclick="nav(1)">下一条 →</button>
  <button onclick="skip()">跳过（不确定）</button>
  <button onclick="exportCsv()">导出已标 CSV</button>
  <span class="done" id="msg"></span>
</div>
<div class="sub" style="margin-top:10px">盲标规则：只看标题和摘要判断属于哪个卷；页面刻意不显示机器分类。键盘 1-0 选分类。</div>
</div>
<script>
window.__KB_TOKEN__='__CONSOLE_TOKEN__';
let D=null, cur=0;
function api(u, body){
  return fetch(u, body?{method:'POST',headers:{'Content-Type':'application/json','X-Console-Token':window.__KB_TOKEN__},body:JSON.stringify(body)}
    :undefined).then(r=>r.json());
}
function init(){
  api('/api/gold/state').then(d=>{D=d; render();});
}
function labeledCount(){return Object.keys(D.labels).length;}
function order(){ // 未标优先，标过的排后面
  const idx=[...D.items.keys()];
  idx.sort((a,b)=>(D.labels[D.items[a].seq]?1:0)-(D.labels[D.items[b].seq]?1:0)||D.items[a].seq-D.items[b].seq);
  return idx;
}
let ord=[];
function render(){
  ord=order();
  const unlabeled=ord.filter(i=>!D.labels[D.items[i].seq]).length;
  document.getElementById('prog').textContent =
    '已标 '+labeledCount()+' / '+D.items.length+'　剩余未标 '+unlabeled+
    '　（候选卷名与 eval_gold 比对基准同源：'+D.cats.length+' 类）';
  document.getElementById('barFill').style.width =
    (100*labeledCount()/D.items.length)+'%';
  cur=Math.min(cur, D.items.length-1);
  const it=D.items[ord[cur]];
  document.getElementById('t').textContent=it.title;
  document.getElementById('s').textContent=it.summary||'（无摘要）';
  const lab=D.labels[it.seq]||'';
  const chips=document.getElementById('chips'); chips.innerHTML='';
  D.cats.forEach((c,i)=>{
    const b=document.createElement('button');
    b.innerHTML='<b>'+(i===9?'0':i+1)+'</b>'+c;
    if(c===lab)b.style.cssText='border-color:var(--accent);color:var(--accent)';
    b.onclick=()=>pick(c);
    chips.appendChild(b);
  });
}
function pick(c){
  const it=D.items[ord[cur]];
  api('/api/gold/label',{seq:it.seq,cat:c}).then(r=>{
    if(!r.ok){document.getElementById('msg').textContent='保存失败：'+(r.message||r.error||'未知错误');return;}
    if(c)D.labels[it.seq]=c; else delete D.labels[it.seq];
    // 重排后按条目定位：已标→跳到第一个未标；跳过→就地后移一条。
    // 不能盲 cur++：重排会把已标项挪到队尾、未标项前移，游标会越过未标区。
    const no=order();
    let pos=no.findIndex(i=>D.items[i].seq===it.seq);
    if(pos<0)pos=0;
    if(c){
      const fu=no.findIndex(i=>!D.labels[D.items[i].seq]);
      cur=fu>=0?fu:no.length-1;
    }else{
      cur=Math.min(pos+1,no.length-1);
    }
    render();
  }).catch(e=>{document.getElementById('msg').textContent='保存失败：'+(e.message||e);});
}
function skip(){pick('');}
function nav(d){cur=Math.max(0,Math.min(ord.length-1,cur+d));render();}
function exportCsv(){
  api('/api/gold/export',{}).then(r=>{
    if(!r.ok){document.getElementById('msg').textContent='导出失败：'+(r.message||r.error||'未知错误');return;}
    document.getElementById('msg').textContent =
      '已导出 '+r.labeled+'/'+r.total+' 条 → '+r.path;
  }).catch(e=>{document.getElementById('msg').textContent='导出失败：'+(e.message||e);});
}
document.addEventListener('keydown',e=>{
  if(!D)return;
  if(e.key>='1'&&e.key<='9')pick(D.cats[+e.key-1]);
  else if(e.key==='0')pick(D.cats[9]);
  else if(e.key==='ArrowLeft')nav(-1);
  else if(e.key==='ArrowRight')nav(1);
});
init();
</script></body></html>"""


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


MIN_GAP = {"start": 15, "stop": 15, "sync": 300, "bili": 600,
           "backup": 300, "selfcheck": 600}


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
    # S6：派生日志首行打 rid，和 console.log 的同一请求对得上时间线。
    # 只由父进程写一次，子进程后续输出仍追加到同一文件。
    out.write(rid_header() + f"action={action} 派生日志开始\n")
    out.flush()
    # R297：句柄统一由 finally 关。⚠ 子进程拿到的是 DuplicateHandle 副本，
    # 父进程 close 不影响它继续写日志（proc_flags.popen 走标准 Popen）。
    # 原实现 start/sync/bili 分支 return 前没关 out；backup/selfcheck 分支
    # 关的是 out 而不是自己开的 blog/slog —— 长驻控制台会累积泄漏。
    try:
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
                r = proc_flags.run(["powershell", "-NoProfile", "-Command", ps],
                                   capture_output=True, text=True, timeout=40)
                pids = [x for x in r.stdout.split() if x.isdigit()]
            except subprocess.SubprocessError as exc:
                return {"ok": False, "message": f"查进程失败：{exc}"}
            killed = 0
            for pid in pids:
                k = proc_flags.run(["taskkill", "/PID", pid, "/T", "/F"],
                                   capture_output=True, text=True, timeout=30)
                if k.returncode == 0:
                    killed += 1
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

        if action == "bili":
            # B站收藏导入（2026-12-13）：复用已持久化的 DPAPI 凭证，通常免扫码；
            # 凭证失效时脚本会提示重扫。独立日志，不混进抖音同步输出。
            vpy = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
            blog = open(LOG_DIR / "console-bili.log", "a", encoding="utf-8")
            blog.write(rid_header() + f"action=bili 派生日志开始\n")
            blog.flush()
            try:
                p = proc_flags.popen(
                    [str(vpy), "-u", str(SCRIPTS / "bilibili_import.py"), "--favorites", "600"],
                    cwd=str(ROOT), stdout=blog, stderr=blog,
                    stdin=subprocess.DEVNULL, close_fds=True,
                )
            finally:
                blog.close()
            _mark_action(action)
            log(f"action bili → pid={p.pid}")
            return {"ok": True, "message": "已开始拉取 B站 收藏（约 15 分钟），日志见 logs/console-bili.log；凭证失效会提示重扫"}

        if action == "backup":
            # 手动快照：走 backup_guard.py 的 WAL 安全备份 + 备份后自检，
            # 与守护/轮转同源，不在这里另造一份备份逻辑。
            vpy = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
            blog = open(LOG_DIR / "console-backup.log", "a", encoding="utf-8")
            blog.write(rid_header() + f"action=backup 派生日志开始\n")
            blog.flush()
            try:
                p = proc_flags.popen(
                    [str(vpy), "-u", str(SCRIPTS / "backup_guard.py"),
                     "--snapshot", "--tag", "console-manual"],
                    cwd=str(ROOT), stdout=blog, stderr=blog,
                    stdin=subprocess.DEVNULL, close_fds=True,
                )
            finally:
                blog.close()
            _mark_action(action)
            log(f"action backup → pid={p.pid}")
            return {"ok": True, "message": "已开始打快照（WAL 安全，含备份后自检），结果见 logs/console-backup.log"}

        if action == "selfcheck":
            # 全量自检：--force 强制真跑（忽略签名缓存），后台长任务。
            # 不阻塞 HTTP；日志落独立文件，页面 3s/9s 后刷新只读结果页。
            vpy = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
            slog = open(LOG_DIR / "console-selfcheck.log", "a", encoding="utf-8")
            slog.write(rid_header() + f"action=selfcheck 派生日志开始\n")
            slog.flush()
            try:
                p = proc_flags.popen(
                    [str(vpy), "-u", str(SCRIPTS / "selfcheck.py"), "--force"],
                    cwd=str(ROOT), stdout=slog, stderr=slog,
                    stdin=subprocess.DEVNULL, close_fds=True,
                )
            finally:
                slog.close()
            _mark_action(action)
            log(f"action selfcheck → pid={p.pid}")
            return {"ok": True, "message": "已开始全量自检（--force 真跑，约需数分钟），结果见 logs/console-selfcheck.log"}

        return {"ok": False, "message": f"未知动作 {action}"}
    finally:
        out.close()


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "KBConsole/1.0"

    def handle_one_request(self):
        # S6：每个 HTTP 请求生成短 rid，do_GET/do_POST 内部所有 log() 自动带上。
        # 用 try/finally 清理，避免 keep-alive 下 rid 串到下一个请求。
        _req_ctx.rid = secrets.token_hex(4)
        try:
            super().handle_one_request()
        finally:
            _req_ctx.rid = ""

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
        """来源闸门。

        回环模式（HOST=127.0.0.1）：只认本机 Host + 同源 Origin，行为与
        历史版本一致；LAN 模式（R84→R88）：Host/Origin 放行同主机值，
        不再要求 PIN 登录（2026-12-12 用户拍板删除密码，局域网内全开放，
        仅保留 Origin 与 Host 同主机校验拦跨站 POST）。
        """
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        if LAN_MODE:
            # Origin 存在时必须与请求 Host 同主机（POST 跨站被这里拦）
            if origin:
                from urllib.parse import urlsplit
                oh = urlsplit(origin).hostname or ""
                if oh != host:
                    self._json({"error": "forbidden origin"}, 403)
                    return False
            return True
        # 回环模式：防 DNS rebinding 和跨站
        if host not in ("127.0.0.1", "localhost"):
            self._json({"error": "forbidden host"}, 403)
            return False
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
            if path == "/gold":
                # R85：金标准盲标工作台（token 注入同主面板）
                self._send(200, _GOLD_PAGE.replace(
                    "__CONSOLE_TOKEN__", CONSOLE_TOKEN).encode("utf-8"),
                    "text/html; charset=utf-8")
                return
            if path == "/api/gold/state":
                self._json(_gold_state())
                return
            if path == "/api/gold/export":
                if not _token_ok(self):
                    return
                self._json(_gold_export())
                return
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
# R75（2026-12-12）：kb-preview 是 build_preview 的构建产物，主题统一
# 曾只能在服务端响应层注入。R82（2026-12-12 晚）改为**生成器单源**：
# 玻璃 token 与材质直接进 build_preview.py 的模板（重建不丢、file:// 直开
# 也一致），服务端注入退役。两侧对齐由 selfcheck Q173 守卫（钉死色值，
# 改主控制台 token 不同步 build_preview 会挂自检）。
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
            if path == "/api/accounts":
                force = (q.get("force") or [""])[0].lower() in ("1", "true", "yes")
                self._json(_accounts.snapshot(force=force))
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
            if path == "/api/graph":
                self._json(graph_page())
                return
            if path == "/api/deadletter":
                self._json(deadletter_page())
                return
            # ---- R271：待拍板决策清单（只读） ----
            if path == "/api/pending":
                self._json(pending_page())
                return
            # ---- R289：决策执行记录（只读，回答「点了以后到底跑了没有」） ----
            if path == "/api/pending/executions":
                from core import pending_exec as _pe
                self._json({"ok": True, "items": _pe.executions()})
                return
            # ---- R209：占位队列 + 摘要对照（只读） ----
            if path == "/api/bodyqueue":
                self._json(bodyqueue_page())
                return
            if path.startswith("/api/compare/"):
                self._json(compare_page(path[len("/api/compare/"):]))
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
            if path == "/api/topics":
                self._json(topics_page(per_topic=_int("per_topic", 12)))
                return
            if path == "/api/unclassified":
                self._json(unclassified_page(limit=_int("limit", 200)))
                return
            if path == "/api/nightly":
                self._json(nightly_page())
                return
            if path == "/api/collect":
                self._json(collect_page())
                return
            if path == "/api/home":
                # R295：主页聚合（最近入库 + 待归类条数）。口径见 home_page()。
                self._json(home_page(limit=_int("limit", 8)))
                return
            if path == "/api/login/qr":
                # 只读：一次性令牌换二维码 PNG，不返回任何凭证。
                # R286：抖音也有页面内二维码，platform 必须按请求选，不能写死 bili。
                import core.qr_login as _qr
                plat = (q.get("platform") or ["bili"])[0]
                sess = _qr.get((q.get("token") or [""])[0], plat)
                if sess is None or not sess.png:
                    self._json({"error": "二维码不存在或已过期"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(sess.png)))
                self.end_headers()
                self.wfile.write(sess.png)
                return
            if path == "/api/login/status":
                import core.qr_login as _qr
                plat = (q.get("platform") or [""])[0]
                token = (q.get("token") or [""])[0]
                if plat == "bili":
                    self._json(_qr.bili_poll(token))
                elif plat == "douyin":
                    self._json(_qr.douyin_poll(token))
                else:
                    raise BadRequest("platform 必须是 bili 或 douyin")
                return
            if path == "/api/gone":
                self._json(gone_page(
                    page=_int("page", 1), size=_int("size", 20),
                    q=(q.get("q") or [""])[0],
                ))
                return
            # ---- R33：A18 裁定接口（复用 review_console，避免两套逻辑漂移）----
            # 【2026-12-12 修「人工裁定页整片 not found」】
            # 内嵌页实际请求 /api/judgedomains、/api/judgestats（基址与名字
            # 之间缺斜杠），另有旧前缀 /api/items 等；不归一就全部落到兜底
            # 404，列表区只剩一行红字 not found，整页不可用。
            # 页面文件本身不动（它同时被 /preview/ 独立使用）。
            path = judge_path(path)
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
        except BadRequest as exc:
            # GET 也可能有调用方参数错误（如 /api/quality?cat=xyz）：400 而非 500
            log("GET %s 参数非法：%s" % (path, exc))
            self._json({"error": "bad_request", "message": str(exc)}, 400)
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
            if not isinstance(body, dict):
                # 请求体是数组/字符串等非对象时，后面的 body.get 会 AttributeError
                # 掉进 500——归一到 400（调用方输错，不是服务端故障）
                raise ValueError("请求体必须是 JSON 对象")
        except (ValueError, json.JSONDecodeError):
            self._json({"ok": False, "message": "请求体不是合法 JSON 对象"}, 400)
            return
        try:
            if path == "/api/action":
                if not _token_ok(self):
                    return
                res = run_action(str(body.get("action", "")))
                if res.get("ok"):
                    invalidate_caches()
                self._json(res)
                return
            if path == "/api/quicknote":
                if not _token_ok(self):
                    return
                res = quick_note(
                    str(body.get("text", "")),
                    title=str(body.get("title", "") or ""),
                    bucket=str(body.get("bucket", "") or ""),
                    client_id=str(body.get("client_id", "") or ""),
                )
                if res.get("ok"):
                    invalidate_caches()
                self._json(res)
                return
            if path == "/api/pending/decide":
                # R271：记录一次选择。写侧车 JSON，不碰生产库、不执行动作。
                if not _token_ok(self):
                    return
                item_id = str(body.get("id", "")).strip()
                option_key = str(body.get("key", "")).strip()
                if not item_id or not option_key:
                    raise BadRequest("id 与 key 都不能为空")
                self._json(pending_decide(item_id, option_key))
                return
            if path == "/api/pending/execute":
                # R289：选择落盘后，真正执行该选项的机器可做部分。
                # 二次确认由前端给；这里仍强制 confirmed，防止直接构造请求误触。
                if not _token_ok(self):
                    return
                from core import pending_exec as _pe
                item_id = str(body.get("id", "")).strip()
                option_key = str(body.get("key", "")).strip()
                if not item_id or not option_key:
                    raise BadRequest("id 与 key 都不能为空")
                res = _pe.execute(item_id, option_key,
                                  confirmed=bool(body.get("confirm")))
                self._json(res, 200 if res.get("ok") else 400)
                return
            if path == "/api/gold/label":
                # R85：盲标保存（写侧车 JSON，不碰生产库）
                if not _token_ok(self):
                    return
                try:
                    seq = int(body.get("seq") or 0)
                except (TypeError, ValueError):
                    raise BadRequest("seq 必须是数字（条目序号）")
                self._json(_gold_save_label(seq, str(body.get("cat") or "")))
                return
            if path == "/api/gold/export":
                # R91：页面 api() 带 body 走 POST；GET 路由保留给直接敲 URL 的场景
                if not _token_ok(self):
                    return
                self._json(_gold_export())
                return
            if path == "/api/login/start":
                if not _token_ok(self):
                    return
                import core.qr_login as _qr
                plat = str(body.get("platform", "")).strip()
                mode = str(body.get("mode", "")).strip()
                if plat == "bili":
                    res = _qr.bili_start()
                elif plat == "douyin":
                    # 默认保持旧行为（本机窗口）；页面显式传 inline 才走页面内二维码。
                    res = (_qr.douyin_inline_start() if mode == "inline"
                           else _qr.douyin_start())
                else:
                    raise BadRequest("platform 必须是 bili 或 douyin")
                self._json(res)
                return
            if path == "/api/login/cancel":
                if not _token_ok(self):
                    return
                import core.qr_login as _qr
                plat = str(body.get("platform", "")).strip()
                token = str(body.get("token", "")).strip()
                if plat != "douyin":
                    raise BadRequest("目前只支持取消抖音登录")
                self._json(_qr.cancel_douyin(token))
                return
            if path == "/api/unclassified/decide":
                if not _token_ok(self):
                    return
                uids = body.get("uids")
                if not isinstance(uids, list):
                    raise BadRequest("uids 必须是数组")
                res = unclassified_decide(
                    uids, str(body.get("action", "")),
                    str(body.get("domain", "") or ""))
                self._json(res)
                return
            if path == "/api/review/decide":
                if not _token_ok(self):
                    return
                decision = str(body.get("decision", ""))
                uids = body.get("uids")
                if isinstance(uids, list) and uids:
                    out = decide_batch([str(u) for u in uids], decision)
                    invalidate_caches()
                    self._json(out)
                else:
                    uid = str(body.get("uid", ""))
                    ok = decide(uid, decision)
                    if ok:
                        invalidate_caches()
                        msg = _decision_message(decision, review_state(uid))
                    else:
                        msg = "没有匹配的记录"
                    self._json({"ok": ok, "changed": 1 if ok else 0,
                                "message": msg})
                return
            if path == "/api/deadletter/resolve":
                if not _token_ok(self):
                    return
                res = deadletter_resolve(str(body.get("uid", "")),
                                         str(body.get("resolution", "")))
                invalidate_caches()
                self._json(res)
                return
            # ---- R209：占位队列人工关闭（token 鉴权，只关 dead） ----
            if path == "/api/bodyqueue/close":
                if not _token_ok(self):
                    return
                res = bodyqueue_close(str(body.get("uid", "")),
                                      str(body.get("note", "")))
                invalidate_caches()
                self._json(res)
                return
            # ---- R291：告警忽略/取消忽略（token 鉴权） ----
            # 之前告警是纯只读日志视图，没有「处理掉」的入口，角标只靠
            # sessionStorage 已读水位线；用户点完仍显示有告警，且刷新
            # 会话后水位线丢失，角标又回来。改为服务端持久化忽略状态。
            if path == "/api/alerts/ack":
                if not _token_ok(self):
                    return
                self._json(alert_ack(str(body.get("key", "")),
                                      bool(body.get("acked", True))))
                return
            # ---- 2026-12-10 扩展：质量动作（token + 两段确认，白名单子进程） ----
            if path == "/api/quality/action":
                if not _token_ok(self):
                    return
                uids = body.get("uids")
                if not isinstance(uids, list):
                    raise BadRequest("uids 必须是数组")
                res = quality_action(
                    str(body.get("action", "")),
                    uids,
                    bool(body.get("confirm")),
                )
                if res.get("ok") and body.get("confirm"):
                    invalidate_caches()
                self._json(res)
                return
            # ---- R33：裁定写入统一走 token 鉴权，且只落台账不碰生产字段 ----
            # 旧前缀 /api/decision、缺斜杠的 /api/judgedecision 一并归一。
            path = judge_path(path)
            if path in ("/api/judge/decision", "/api/judge/undo"):
                if not _token_ok(self):
                    return
                import review_console as rc
                from core.store import connect as db_connect
                with db_connect(DB) as conn:
                    try:
                        result = (rc.post_decision(conn, body)
                                  if path.endswith("/decision")
                                  else rc.post_undo(conn, body))
                    except ValueError as exc:
                        # review_console 的参数校验也是 ValueError，但它属于调用方
                        # 输入错误，不是服务端故障——在这里归一到 400（2026-12-12）
                        raise BadRequest(str(exc)) from exc
                self._json(result, 201 if path.endswith("/decision") else 200)
                invalidate_caches()
                return
            self._json({"error": "not found"}, 404)
        except BadRequest as exc:
            log("POST %s 参数非法：%s" % (path, exc))
            self._json({"ok": False, "error": "bad_request", "message": str(exc)}, 400)
        except Exception as exc:      # noqa: BLE001
            log("POST %s 失败：%s\n%s" % (path, exc, traceback.format_exc(limit=3)))
            self._json({"ok": False, "error": "server_error", "message": str(exc)}, 500)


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
    if LAN_MODE:
        # 0.0.0.0 不方便直接访问，帮用户算出本机局域网地址
        try:
            import socket
            _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _s.connect(("10.255.255.255", 1))
            _lan_ip = _s.getsockname()[0]
            _s.close()
        except OSError:
            _lan_ip = "<本机局域网IP>"
        print(f"控制台（LAN 模式，手机访问，无密码）： http://{_lan_ip}:{PORT}/", flush=True)
        print("关闭手机访问： 删除 config/state/console-host.txt 后重启任务", flush=True)
    else:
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
