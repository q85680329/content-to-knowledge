#!/usr/bin/env python
"""A18 人工裁定控制台 · 本地服务（方案 A：先裁定后应用）。

用户 2026-12-06 22:32 问「之前设计的前端能不能操作误杀找回 / 分类纠正」，
并拍板方案 A。现有 ``docs/kb-preview/index.html`` 是纯静态只读页（iframe
看卷），file:// 下 JS 既读不了 SQLite 也写不了本地文件，所以必须加这一层。

本服务的边界（写死在代码里，自检 Q11–Q16 会守）：
  * 只 bind 127.0.0.1，默认端口 18737。**不能再用 18735/18736**：
    pipeline_daemon.py 的 LOCK_PORT=18735、pipeline_supervisor.py 的
    SUP_LOCK_PORT=18736 都是守护链单实例互斥端口。冲突后果是双向的——
    看护在跑时本服务 bind 失败；本服务先起时看护会误判「已有实例」而退出，
    直接掐断守护链（2026-12-06 23:09 实测发现，自检 Q12 现做交叉校验）。
  * **写操作只落 v13 的 human_decisions 表 + events 审计**，
    绝不 update items 的任何生产字段（keep_status / bucket / …）；
  * 不重建卷、不投递 ima、不调 LLM、不重启守护、不触发任何子进程；
  * 真正「应用裁定」在 scripts/apply_decisions.py，且需 --apply --confirm-apply
    双开关（与 ima 投递同规格），本服务不提供该入口。

用法：
  python scripts/review_console.py                # 启动，浏览器开 http://127.0.0.1:18737/
  python scripts/review_console.py --port 18738  # 换端口（须避开 18735/18736）
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.store import connect, log_event, utc_now  # noqa: E402
from plan_structure import DOMAIN_CN, DOMAIN_GROUP, DOMAIN_KEYS  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
CONSOLE_HTML = ROOT / "docs" / "kb-preview" / "console.html"
DEFAULT_PORT = 18737  # 避开守护链 18735(daemon) / 18736(supervisor)，见 docstring
MAX_BODY = 64 * 1024
MAX_PAGE_SIZE = 50

# action -> (目标字段, 允许的 new_value 集合；None 表示按 domain key 校验)
# field 只有两种真实落点：keep_status（items 列）、domain（human_classify.json）。
# seen/note 的 field 为空串，不参与应用，仅作人工阅卷记录。
ALLOWED_ACTIONS: dict[str, tuple[str, frozenset[str] | None]] = {
    "restore": ("keep_status", frozenset({"keep"})),
    "exclude": ("keep_status", frozenset({"drop"})),
    "recategorize": ("domain", None),   # new_value 必须是 DOMAIN_KEYS 的 key
    "seen": ("", frozenset({""})),
    "note": ("", frozenset({""})),
}

VIEWS: dict[str, str] = {
    "drop": "i.keep_status = 'drop'",
    "unclassified": "(i.bucket = '未归类' or i.bucket = '')",
    "hold": "i.decision_status = 'hold'",
    "all": "1 = 1",
}

SELECT_BASE = """
    select i.uid, i.native_id, i.title, i.bucket,
           coalesce(i.keep_status, '')       as keep_status,
           coalesce(i.keep_score, -1)       as keep_score,
           coalesce(i.keep_reason, '')      as keep_reason,
           coalesce(i.transcript_status, '') as transcript_status,
           coalesce(i.media_kind, '')       as media_kind,
           coalesce(i.cover_url, '')        as cover_url,
           coalesce(i.decision_layer, '')   as decision_layer,
           coalesce(i.decision_status, '')  as decision_status,
           coalesce(i.reason_codes, '')     as reason_codes,
           coalesce(i.policy_version, '')   as policy_version,
           coalesce(t.text, '')             as transcript_text,
           coalesce(s.summary, '')          as summary,
           coalesce(i.ocr_text, '')         as ocr_text
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
"""


def _clip(text: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s[:n] + ("…" if len(s) > n else "")


def _item_payload(row: sqlite3.Row, latest: dict[str, sqlite3.Row]) -> dict:
    uid = row["uid"]
    body = (row["transcript_text"] or "") + "\n" + (row["summary"] or "")
    d = latest.get(uid)
    return {
        "uid": uid,
        "native_id": row["native_id"] or "",
        "title": row["title"] or "",
        "bucket": row["bucket"] or "",
        "keep_status": row["keep_status"] or "",
        "keep_score": row["keep_score"],
        "keep_reason": row["keep_reason"] or "",
        "transcript_status": row["transcript_status"] or "",
        "media_kind": row["media_kind"] or "",
        "cover_url": row["cover_url"] or "",
        "decision_layer": row["decision_layer"] or "",
        "decision_status": row["decision_status"] or "",
        "reason_codes": row["reason_codes"] or "",
        "policy_version": row["policy_version"] or "",
        "evidence": _clip(body, 180) or _clip(row["ocr_text"], 180),
        "ocr_excerpt": _clip(row["ocr_text"], 120),
        "has_text_evidence": bool(body.strip()) or bool((row["ocr_text"] or "").strip()),
        "decision": ({
            "id": d["id"], "action": d["action"], "field": d["field"],
            "new_value": d["new_value"], "note": d["note"],
            "applied": d["applied"], "undone": d["undone"],
            "decided_at": d["decided_at"],
        } if d is not None else None),
    }


def _latest_decisions(conn: sqlite3.Connection, uids: list[str]) -> dict[str, sqlite3.Row]:
    if not uids:
        return {}
    marks = ",".join("?" for _ in uids)
    rows = conn.execute(
        f"select h.* from human_decisions h join ("
        f"  select uid, max(id) as mid from human_decisions "
        f"  where undone = 0 and uid in ({marks}) group by uid"
        f") x on x.mid = h.id",
        tuple(uids),
    ).fetchall()
    return {r["uid"]: r for r in rows}


def api_stats(conn: sqlite3.Connection) -> dict:
    def one(sql: str, args: tuple = ()) -> int:
        return int(conn.execute(sql, args).fetchone()[0])

    return {
        "total": one("select count(*) from items"),
        "dropped": one("select count(*) from items where keep_status = 'drop'"),
        "unclassified": one(
            "select count(*) from items where bucket = '未归类' or bucket = ''"
        ),
        "hold": one("select count(*) from items where decision_status = 'hold'"),
        "excluded_layer": one(
            "select count(*) from items where decision_layer = 'excluded'"
        ),
        "decisions": one("select count(*) from human_decisions where undone = 0"),
        "pending_apply": one(
            "select count(*) from human_decisions "
            "where applied = 0 and undone = 0 and field != ''"
        ),
        "applied": one(
            "select count(*) from human_decisions where applied = 1 and undone = 0"
        ),
        "ima_items": one("select count(*) from ima_items"),
        "generated_at": utc_now(),
    }


def api_items(conn: sqlite3.Connection, params: dict) -> dict:
    view = params.get("view", "drop")
    if view not in VIEWS:
        raise ValueError(f"view 必须是 {sorted(VIEWS)} 之一")
    try:
        page = max(1, int(params.get("page", 1)))
        size = min(MAX_PAGE_SIZE, max(1, int(params.get("size", 20))))
    except (TypeError, ValueError):
        raise ValueError("page / size 必须是整数")

    where = [VIEWS[view]]
    args: list = []
    q = (params.get("q") or "").strip()
    if q:
        where.append("(i.title like ? or i.uid like ? or i.native_id like ? "
                     "or i.keep_reason like ?)")
        args += [f"%{q}%"] * 4
    reason = (params.get("reason") or "").strip()
    if reason:
        where.append("(i.reason_codes like ? or i.keep_reason like ?)")
        args += [f"%{reason}%"] * 2
    clause = " where " + " and ".join(where)

    total = int(conn.execute(
        "select count(*) from items i" + clause, tuple(args)
    ).fetchone()[0])
    rows = conn.execute(
        SELECT_BASE + clause + " order by i.uid limit ? offset ?",
        tuple(args) + (size, (page - 1) * size),
    ).fetchall()
    latest = _latest_decisions(conn, [r["uid"] for r in rows])
    return {
        "view": view, "page": page, "size": size, "total": total,
        "pages": (total + size - 1) // size,
        "items": [_item_payload(r, latest) for r in rows],
    }


def api_domains() -> dict:
    return {
        "domains": [
            {"key": k, "cn": DOMAIN_CN.get(k, k),
             "group": DOMAIN_GROUP.get(k, "其他")}
            for k in DOMAIN_KEYS
        ]
    }


def api_actions(conn: sqlite3.Connection, limit: int = 60) -> dict:
    rows = conn.execute(
        "select id, uid, action, field, old_value, new_value, note, "
        "reviewer, decided_at, applied, applied_at, undone "
        "from human_decisions order by id desc limit ?",
        (min(200, max(1, limit)),),
    ).fetchall()
    events = conn.execute(
        "select id, kind, ref, detail, at from events "
        "where kind = 'review' order by id desc limit ?",
        (min(200, max(1, limit)),),
    ).fetchall()
    return {
        "decisions": [dict(r) for r in rows],
        "events": [dict(r) for r in events],
    }


def post_decision(conn: sqlite3.Connection, payload: dict) -> dict:
    uid = str(payload.get("uid") or "").strip()
    action = str(payload.get("action") or "").strip()
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"action 必须是 {sorted(ALLOWED_ACTIONS)} 之一")
    field, allowed = ALLOWED_ACTIONS[action]
    new_value = str(payload.get("new_value") or "").strip()

    row = conn.execute(
        "select uid, keep_status, bucket, reason_codes from items where uid = ?",
        (uid,),
    ).fetchone()
    if row is None:
        raise ValueError(f"uid 不存在：{uid}")
    if allowed is None:
        if new_value not in DOMAIN_KEYS:
            raise ValueError(f"domain 必须是合法领域 key，收到 {new_value!r}")
    elif new_value not in allowed:
        raise ValueError(f"{action} 的 new_value 必须是 {sorted(allowed)}，收到 {new_value!r}")

    # old_value 一律服务端从库里读，绝不信任前端传值。
    old_value = str(row["keep_status"] or "") if field == "keep_status" \
        else str(row["bucket"] or "")
    note = str(payload.get("note") or "").strip()[:500]
    reviewer = str(payload.get("reviewer") or "local").strip()[:60]
    reason_codes = str(row["reason_codes"] or "")

    cur = conn.execute(
        "insert into human_decisions "
        "(uid, action, field, old_value, new_value, reason_codes, note, "
        " reviewer, decided_at, applied, applied_at, undone) "
        "values (?,?,?,?,?,?,?,?,?,0,'',0)",
        (uid, action, field, old_value, new_value, reason_codes,
         note, reviewer, utc_now()),
    )
    did = int(cur.lastrowid or 0)
    log_event(
        conn, "review", uid,
        f"裁定#{did} action={action} field={field or '(无)'} "
        f"{old_value} -> {new_value}" + (f" note={note}" if note else ""),
    )
    conn.commit()
    return {"ok": True, "id": did, "uid": uid, "action": action,
            "field": field, "old_value": old_value, "new_value": new_value,
            "applied": 0}


def post_undo(conn: sqlite3.Connection, payload: dict) -> dict:
    try:
        did = int(payload.get("id"))
    except (TypeError, ValueError):
        raise ValueError("id 必须是整数")
    row = conn.execute(
        "select id, uid, action, applied, undone from human_decisions where id = ?",
        (did,),
    ).fetchone()
    if row is None:
        raise ValueError(f"裁定 #{did} 不存在")
    if row["applied"]:
        raise ValueError("已应用的裁定不能单条撤销；请用 apply_decisions.py --undo-batch")
    if row["undone"]:
        return {"ok": True, "id": did, "already_undone": True}
    conn.execute("update human_decisions set undone = 1 where id = ?", (did,))
    log_event(conn, "review", row["uid"], f"撤销裁定#{did} action={row['action']}")
    conn.commit()
    return {"ok": True, "id": did, "undone": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "A18ReviewConsole/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[console] " + (fmt % args) + "\n")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        try:
            if path in ("/", "/console.html"):
                if not CONSOLE_HTML.exists():
                    self._json({"error": "console.html 尚未生成"}, 404)
                    return
                self._send(200, CONSOLE_HTML.read_bytes(),
                           "text/html; charset=utf-8")
                return
            if path == "/api/health":
                self._json({"ok": True, "db": str(DB), "version": "a18-console-1"})
                return
            if path == "/api/domains":
                self._json(api_domains())
                return
            with connect(DB) as conn:
                if path == "/api/stats":
                    self._json(api_stats(conn))
                elif path == "/api/items":
                    self._json(api_items(conn, params))
                elif path == "/api/actions":
                    self._json(api_actions(conn, int(params.get("limit", 60))))
                else:
                    self._json({"error": f"未知路径 {path}"}, 404)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001  服务不能因单请求崩掉
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._json({"error": "请求体过大"}, 413)
                return
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象")
            with connect(DB) as conn:
                if path == "/api/decision":
                    self._json(post_decision(conn, payload), 201)
                elif path == "/api/undo":
                    self._json(post_undo(conn, payload))
                else:
                    self._json({"error": f"未知路径 {path}"}, 404)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except json.JSONDecodeError as exc:
            self._json({"error": f"JSON 解析失败：{exc}"}, 400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)


def main() -> int:
    ap = argparse.ArgumentParser(description="A18 人工裁定控制台（本地）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()
    if not DB.exists():
        raise SystemExit(f"数据库不存在：{DB}")
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"A18 控制台已启动 → http://127.0.0.1:{args.port}/")
    print("  只读：/api/stats /api/items /api/actions /api/domains")
    print("  写入：POST /api/decision /api/undo（只写 human_decisions + events）")
    print("  应用裁定请用 scripts/apply_decisions.py（双开关），本服务不提供该入口")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
