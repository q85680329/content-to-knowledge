"""knowledge 命令行：统一编目、漂移处理、同步封装。

用法：
  python -m core.cli status
  python -m core.cli rebuild
  python -m core.cli drift list
  python -m core.cli drift resolve --uid douyin:7575555294013558059 --action accept-new
  python -m core.cli sync --max-items 300
  python -m core.cli enrich plan --limit 200
  python -m core.cli ima ingest --file ima-page1.json
  python -m core.cli ima search --keyword 混音
  python -m core.cli ima status
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import catalog, gone, store

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import load_settings, set_config_key  # noqa: E402
from .ima_target import kb_id as default_kb_id  # noqa: E402  Q90：kb_id 单一来源

CONFIG_PATH = ROOT / "config" / "config.json"
DB_PATH = ROOT / "config" / "state" / "catalog.sqlite3"
BACKUP_DIR = ROOT / "config" / "backup"
PYTHON = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
SYNC_EXE = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "douyin-favorites-knowledge.exe"


def _load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def knowledge_dir() -> Path:
    # Q83（2026-12-05）：改走 config.settings 单一入口（缺字段回默认值）
    return load_settings().knowledge_dir


# 【P1 2026-12-14】其它平台的笔记根：只参与失效判定，不回写库。
# B站笔记在 bilibili-kb/，由 scripts/bilibili_import.py 从字幕生成、转录脚本
# 再补正文到库；md 是库的派生产物。把它当 upsert 源会用 md 的
# source=bilibili-subtitle 盖掉库内 bilibili-whisper（丢溯源），所以只取 uid。
# 加新平台时在这里加一行，并同步 scanned_platforms。
def extra_note_roots() -> tuple[tuple[Path, str], ...]:
    bili = knowledge_dir().parent / "bilibili-kb"
    return ((bili, "bilibili"),) if bili.is_dir() else ()


def scanned_platforms() -> tuple[str, ...]:
    return ("douyin", "generic") + tuple(p for _, p in extra_note_roots())


def ledger_path() -> Path:
    return load_settings().ledger_path


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=1))


def cmd_status(args: argparse.Namespace) -> int:
    with store.connect(DB_PATH) as conn:
        total = conn.execute("select count(*) from items").fetchone()[0]
        platforms = {
            row["platform"]: row["n"]
            for row in conn.execute(
                "select platform, count(*) as n from items group by platform order by n desc"
            )
        }
        transcribed = conn.execute(
            "select count(*) from items where transcript_len > 0"
        ).fetchone()[0]
        dead = len(store.open_deadletters(conn))
        queue = conn.execute(
            "select count(*) from enrich_queue where state='pending'"
        ).fetchone()[0]
        last_run = conn.execute(
            "select * from runs order by id desc limit 1"
        ).fetchone()

    notes_on_disk = len(list(knowledge_dir().glob("*.md")))
    payload = {
        "status": "ok",
        "notes_on_disk": notes_on_disk,
        "catalog_items": total,
        "catalog_in_sync": notes_on_disk == total,
        "platforms": platforms,
        "with_transcript": transcribed,
        "transcript_ratio": round(transcribed / total, 4) if total else 0.0,
        "deadletter_open": dead,
        "enrich_pending": queue,
        "last_run": dict(last_run) if last_run else None,
    }
    _print(payload)
    return 0 if payload["catalog_in_sync"] else 1


def cmd_rebuild(args: argparse.Namespace) -> int:
    result = catalog.rebuild(DB_PATH, knowledge_dir(),
                             scanned_platforms=scanned_platforms(),
                             extra_note_roots=extra_note_roots())
    _print({"status": "rebuilt", **result})
    return 0


def cmd_drift_list(args: argparse.Namespace) -> int:
    with store.connect(DB_PATH) as conn:
        rows = store.open_deadletters(conn)
    _print({"status": "ok", "count": len(rows), "items": rows})
    return 0


def _ledger_key(native_id: str) -> str | None:
    path = ledger_path()
    if not path.exists():
        return None
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "select aweme_id from promotions where aweme_id like ?", (f"%:{native_id}",)
        ).fetchone()
    return row[0] if row else None


def drift_resolve_apply(uid: str, action: str) -> tuple[dict[str, Any], int]:
    """死信裁决的核心逻辑（Q79 起控制台复用，避免两处逻辑漂移）。

    返回 (payload, return_code)。rc=0 成功；2 参数/账本问题。

    【R264 2026-12-19】函数级加 action 白名单校验（纵深防御）。
    此前只有调用方校验：CLI 的 argparse 有 choices、控制台的 deadletter_resolve
    有 `resolution not in (...)` 守卫 → 两条现有路径都安全。但函数本身不校验，
    意味着**任何新增调用点传错值都会落进 accept-new 分支**——而 accept-new 是
    不可逆操作（删 items 行 + 删账本行 + 删笔记文件）。实测传 `bogus` 会直接
    走 accept-new 路径。函数是「真相源」，白名单必须写在它自己身上。
    """
    if action not in ("keep-old", "accept-new"):
        return {
            "status": "error",
            "uid": uid,
            "error": f"action 必须是 keep-old 或 accept-new，收到 {action!r}",
        }, 2
    _, _, native_id = uid.partition(":")
    if not native_id:
        return {"status": "error", "error": "uid 需要形如 douyin:<native_id>"}, 2

    if action == "keep-old":
        with store.connect(DB_PATH) as conn:
            changed = store.resolve_deadletter(conn, uid, "keep-old")
        return {"status": "resolved", "uid": uid, "action": "keep-old", "updated": changed}, 0

    # accept-new：删账本行 + 备份并移除旧笔记，下次同步会按新内容重新入库
    #
    # 【R264 2026-12-19】加四态保护：已判 excluded/drop 的条目**拒绝** accept-new。
    # 旧逻辑无保护 → 对 drop 条目执行 accept-new 会删 items 行 + 删笔记 +
    # 删账本行，但值过滤已判它不要正文，删完同步还会重新导入 → 死循环。
    # 实测 douyin:7715478667152854307（excluded/drop）因此在 12-16/17/18
    # 连开 3 条 content 死信。drop 条目的正确处置是 keep-old（留旧数据、
    # 不重采），而不是 accept-new。
    with store.connect(DB_PATH) as conn:
        if store.body_not_required(conn, uid):
            return {
                "status": "error",
                "uid": uid,
                "error": "该条目已判丢弃/排除，正文非必需，不适用 accept-new；"
                         "请用 keep-old（保留旧数据，不重新采集）",
            }, 2

    key = _ledger_key(native_id)
    if key is None:
        return {"status": "error", "error": f"账本里找不到 {native_id}"}, 2

    note = knowledge_dir() / f"{key.split(':')[0]}-{native_id}.md"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if note.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(note, BACKUP_DIR / f"{note.stem}.{stamp}.md")

    with sqlite3.connect(ledger_path()) as conn:
        conn.execute("delete from promotions where aweme_id=?", (key,))
        conn.commit()
    if note.exists():
        note.unlink()

    with store.connect(DB_PATH) as conn:
        store.resolve_deadletter(conn, uid, "accept-new")
        conn.execute("delete from items where uid=?", (uid,))
        # 条目被移除 → 交付卷需要重建（Q79 联动）
        store.set_app_state(conn, "needs_rebuild", uid)

    payload = {
        "status": "resolved",
        "uid": uid,
        "action": "accept-new",
        "ledger_row_removed": key,
        "note_removed": note.name,
        "backup_dir": str(BACKUP_DIR),
        "next": "运行 knowledge.cmd sync 即可按新内容重新入库",
    }
    return payload, 0


def cmd_drift_resolve(args: argparse.Namespace) -> int:
    payload, rc = drift_resolve_apply(args.uid, args.action)
    _print(payload)
    return rc


def _run_sync(max_items: int, list_drift: bool) -> tuple[dict[str, Any], int]:
    env = {**os.environ, "DOUYIN_SKIP_PLAY_URL_REFRESH": "1", "DOUYIN_PAGE_DELAY": "2.0"}
    command = [str(SYNC_EXE), "sync", "--max-items", str(max_items), "--no-login-prompt"]
    if list_drift:
        command.append("--list-drift")
    process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
    stdout = (process.stdout or "").strip()
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line), process.returncode
            except ValueError:
                continue
    return {}, process.returncode


def record_content_drifts(conn: sqlite3.Connection, drifts: list[dict[str, Any]]) -> tuple[int, int]:
    """content 漂移只给「确实缺正文」的条目记死信，已有正文的自动消解。

    R30（2026-12-06）：sync 每次都会报同一批 content 字段缺失（该 aweme 的
    采集结果本来就没有 desc），旧逻辑无条件 add_deadletter，于是
    id=2 在 02:46 人工消解 → 05:18 同 uid 又开出 id=5，死信清不干净。
    判断依据与知识库一致：有转录正文（ok）或已有摘要（ok/no_body），
    就说明内容已经补齐，采集侧字段空只是老毛病，不影响入库。

    【R264 2026-12-19】补第三种情形：**正文非必需**的条目不记死信。
    已判 `excluded/drop` 的条目永远不会有正文（价值过滤已决定不要它），
    旧逻辑只认「有正文」才消解 → 这类条目每天都被判成「缺正文」→ 每天
    新开一条 content 死信。实测 douyin:7715478667152854307 在
    12-16/17/18 连续开了 3 条（该条四态 excluded/drop），且每条当天被
    消解、次日又新开——消解不改变根因，只是把问题挪到明天。

    现在这类条目直接自动消解（理由写明「已判丢弃，正文非必需」），
    同步不再为它开信。判据在 store.body_not_required()（单一真相源）。

    返回 (新增死信数, 自动消解数)。
    """
    recorded = resolved = 0
    for item in drifts:
        if item.get("kind") != "content":
            continue
        native_id = str(item.get("aweme_id", ""))
        uid = f"douyin:{native_id}"
        has_body = conn.execute(
            "select 1 from items i "
            "left join summaries s on s.uid=i.uid and s.status in ('ok','no_body') "
            "where i.uid=? and (i.transcript_status='ok' or s.uid is not null) limit 1",
            (uid,),
        ).fetchone()
        if has_body:
            resolved += store.resolve_deadletter(
                conn, uid,
                "已有转录/摘要正文，采集侧 content 字段缺失不影响入库（R30 自动消解）",
            )
            continue
        # R264：正文非必需（已判 excluded/drop，或条目已不存在）→ 不记死信。
        if store.body_not_required(conn, uid):
            resolved += store.resolve_deadletter(
                conn, uid,
                "已判丢弃/排除，正文非必需，采集侧 content 字段缺失不影响入库"
                "（R264 自动消解）",
            )
            continue
        if store.add_deadletter(
            conn, uid=uid, platform="douyin", native_id=native_id,
            kind="content", detail=json.dumps(item, ensure_ascii=False),
        ):
            recorded += 1
    return recorded, resolved


def cmd_sync(args: argparse.Namespace) -> int:
    if not SYNC_EXE.exists():
        _print({"status": "error", "error": f"找不到 {SYNC_EXE}"})
        return 2

    with store.connect(DB_PATH) as conn:
        run_id = store.start_run(conn, "sync")

    payload, returncode = _run_sync(args.max_items, args.list_drift)
    if not payload:
        with store.connect(DB_PATH) as conn:
            store.finish_run(conn, run_id, status="error", detail="同步未返回可解析 JSON")
        _print({"status": "error", "error": "同步没有返回可解析的 JSON", "returncode": returncode})
        return 1

    status = str(payload.get("status", "unknown"))
    drift = int(payload.get("content_drift_count") or 0)

    # 【R244 2026-12-18】用户「加回收藏」→ 自动清 gone_at。
    # 采集侧是唯一权威信号（抖音 md 是档案，取消收藏不删 md；采集侧还会因
    # 账本命中跳过重新收藏的条目，所以宿主从文件系统拿不到「收藏夹现状」）。
    # 用**第一次**同步的 payload：下面的漂移明细查询会另开一次浏览器，
    # 那次只列漂移、不做入库，用它判恢复会让「谁触发恢复」变得不可预测。
    # 只清 gone_at，不动四态/归卷/摘要（core/gone.py 里有完整说明）。
    restored_gone: list[str] = []
    try:
        with store.connect(DB_PATH) as conn:
            restored_gone = gone.restore_from_sync_payload(conn, payload)
    except Exception as exc:  # 恢复失败绝不能中断同步主流程
        print(f"警告：gone 恢复失败（不影响同步）: {type(exc).__name__}", file=sys.stderr)

    # 普通同步只报漂移条数、不给 ID；一旦有漂移，补一次明细查询，
    # 换取可执行的 uid 列表（只在出问题时多花一次采集时间）。
    # 明细查询要再开一次浏览器：上一轮 Edge 往往还没退干净，立刻重启会拿不到
    # profile 锁而秒失败。失败就等于漂移明细永久丢失（drift list 显示 0，误报无漂移），
    # 所以这里退避重试，仍失败则显式告警，绝不静默。
    drift_detail_missing = False
    if drift and not args.list_drift:
        detailed: dict[str, Any] = {}
        for delay in (3.0, 8.0):
            time.sleep(delay)
            detailed, _ = _run_sync(args.max_items, True)
            if detailed:
                break
        if detailed:
            payload = {**detailed, "status": status, "promoted_count": payload.get("promoted_count", 0)}
        else:
            drift_detail_missing = True

    with store.connect(DB_PATH) as conn:
        recorded, auto_resolved = record_content_drifts(
            conn, payload.get("drifts") or []
        )
        store.finish_run(
            conn,
            run_id,
            status=status,
            input_count=int(payload.get("input_count") or 0),
            promoted=int(payload.get("promoted_count") or 0),
            drift=drift,
            detail=json.dumps(
                {key: payload[key] for key in ("promoted_count", "skipped_count", "content_drift_hint") if key in payload},
                ensure_ascii=False,
            ),
        )

    index = catalog.rebuild(DB_PATH, knowledge_dir(),
                            scanned_platforms=scanned_platforms(),
                            extra_note_roots=extra_note_roots())
    result = {
        "status": status,
        "promoted_count": payload.get("promoted_count", 0),
        "skipped_count": payload.get("skipped_count", 0),
        "content_drift_count": drift,
        "deadletter_recorded": recorded,
        "deadletter_auto_resolved": auto_resolved,
        "gone_restored": len(restored_gone),
        "catalog": index,
        "notes_on_disk": len(list(knowledge_dir().glob("*.md"))),
    }
    if restored_gone:
        result["gone_restored_uids"] = restored_gone[:20]
    if drift_detail_missing:
        result["content_drift_detail"] = "unavailable"
        print(
            "警告：漂移明细采集失败，drift list 可能为空（不代表无漂移）。"
            "请稍后手动运行 knowledge.cmd sync --max-items 300 --list-drift",
            file=sys.stderr,
        )
    _print(result)
    return 0


def cmd_enrich_plan(args: argparse.Namespace) -> int:
    with store.connect(DB_PATH) as conn:
        # R30：先收尾僵尸行，再按现行状态机重排。旧口径写的是
        # ('skipped_image','success')——这两个值在 transcript_status 里根本
        # 不存在（终态是 skipped_no_video / ok），等于「不过滤」，
        # 已转录、已 drop 的条目会被反复塞回队列。
        closed = store.close_finished_enrich(conn)
        rows = conn.execute(
            f"""
            select uid, platform, native_id from items
            where transcript_len = 0
              and transcript_status in ('not_requested', 'failed')
              and {store.in_volume_where('')}
            order by observed_at desc
            limit ?
            """,
            (args.limit,),
        ).fetchall()
        now = store.utc_now()
        for row in rows:
            conn.execute(
                "insert into enrich_queue (uid, platform, native_id, state, updated_at)"
                " values (?,?,?, 'pending', ?)"
                " on conflict(uid) do update set state='pending', updated_at=excluded.updated_at",
                (row["uid"], row["platform"], row["native_id"], now),
            )
        pending = conn.execute(
            "select count(*) from enrich_queue where state='pending'"
        ).fetchone()[0]

    payload = {
        "status": "planned",
        "enqueued": len(rows),
        "pending_total": pending,
        "closed_stale": closed,
        "batch": [dict(row) for row in rows[:20]],
        "next": "本步只做登记；实际转录由 transcribe_batch / 常驻链路负责，"
                "队列 pending 仅表示 still 待补正文（R30）",
    }
    if args.out:
        out = Path(args.out)
        out.write_text(
            json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        payload["out"] = str(out)
    _print(payload)
    return 0


def cmd_ima_ingest(args: argparse.Namespace) -> int:
    """把 agent 会话里 get_knowledge_list 的原始响应灌进本地镜像表。

    MCP 是远程服务、token 由客户端托管，脚本无法直连，所以采集在 agent 里做、
    落盘成 JSON，再由本命令负责入库。一个文件可含单页响应或响应数组。
    """
    path = Path(args.file)
    if not path.exists():
        _print({"status": "error", "error": f"找不到 {path}"})
        return 2

    payload = json.loads(path.read_text(encoding="utf-8"))
    pages = payload if isinstance(payload, list) else [payload]

    written = 0
    alive: set[str] = set()
    with store.connect(DB_PATH) as conn:
        for page in pages:
            if not isinstance(page, dict):
                continue
            rows = page.get("knowledge_list") or []
            written += store.upsert_ima_items(
                conn, args.kb, rows, folder_id=args.folder_id
            )
            for row in rows:
                if row.get("media_id"):
                    alive.add(row["media_id"])
        pruned = (
            store.prune_ima_items(conn, args.kb, alive) if args.prune and alive else 0
        )
        stats = store.ima_stats(conn)

    _print(
        {
            "status": "ingested",
            "pages": len(pages),
            "rows_written": written,
            "unique_in_payload": len(alive),
            "pruned": pruned,
            "mirror": stats,
        }
    )
    return 0


def cmd_ima_search(args: argparse.Namespace) -> int:
    with store.connect(DB_PATH) as conn:
        rows = store.search_ima_title(
            conn, args.keyword, limit=args.limit, kb_id=args.kb
        )
    _print(
        {
            "status": "ok",
            "keyword": args.keyword,
            "count": len(rows),
            "note": "标题/简介的本地匹配；语义检索请用 search_knowledge_chunk_pro",
            "items": rows,
        }
    )
    return 0


def cmd_ima_status(args: argparse.Namespace) -> int:
    with store.connect(DB_PATH) as conn:
        stats = store.ima_stats(conn)
    _print({"status": "ok", **stats})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="knowledge", description="抖音知识库统一层")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看编目、死信、上次运行")
    sub.add_parser("rebuild", help="从 Markdown 全量重建编目")

    drift = sub.add_parser("drift", help="漂移死信处理")
    drift_sub = drift.add_subparsers(dest="drift_command", required=True)
    drift_sub.add_parser("list", help="列出未处理的漂移")
    resolve = drift_sub.add_parser("resolve", help="处理一条漂移")
    resolve.add_argument("--uid", required=True, help="形如 douyin:7575555294013558059")
    resolve.add_argument(
        "--action", choices=("accept-new", "keep-old"), default="keep-old"
    )

    sync = sub.add_parser("sync", help="封装同步并用结果更新编目")
    # Q83：默认值改由 config.settings 提供（config.json 的 sync.max_items）
    sync.add_argument("--max-items", type=int, default=load_settings().sync_max_items)
    sync.add_argument("--list-drift", action="store_true")

    enrich = sub.add_parser("enrich", help="富化队列")
    enrich_sub = enrich.add_subparsers(dest="enrich_command", required=True)
    plan = enrich_sub.add_parser("plan", help="把待转录条目加入队列")
    # Q83：默认值改由 config.settings 提供（config.json 的 enrich.plan_limit）
    plan.add_argument("--limit", type=int, default=load_settings().enrich_plan_limit)
    plan.add_argument("--out", default="")

    config = sub.add_parser("config", help="查看/修改生效配置（Q83 单一入口）")
    config.add_argument("--set", dest="set", default="", metavar="K=V",
                        help="如 --set transcription.whisper_model=small")

    ima = sub.add_parser("ima", help="ima 知识库本地镜像与标题检索")
    ima_sub = ima.add_subparsers(dest="ima_command", required=True)

    ingest = ima_sub.add_parser("ingest", help="灌入 get_knowledge_list 的响应 JSON")
    ingest.add_argument("--file", required=True, help="agent 抓下来的响应文件")
    ingest.add_argument("--kb", default=default_kb_id(), help="知识库 ID")
    ingest.add_argument("--folder-id", default="", help="本次遍历所属文件夹")
    ingest.add_argument("--prune", action="store_true", help="清掉 payload 里已不存在的条目")

    search = ima_sub.add_parser("search", help="按标题/简介检索本地镜像")
    search.add_argument("--keyword", required=True)
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--kb", default="")

    ima_sub.add_parser("status", help="查看镜像规模")

    return parser


def cmd_config(args: argparse.Namespace) -> int:
    """Q83：查看生效配置 / --set 修改。修改即时写盘并回显生效值。"""
    if args.set:
        key, sep, raw_value = args.set.partition("=")
        if not sep:
            _print({"status": "error", "error": "--set 需要 K=V 形式，"
                    "如 --set transcription.whisper_model=small"})
            return 2
        try:
            effective = set_config_key(key.strip(), raw_value.strip())
        except (KeyError, ValueError) as exc:
            _print({"status": "error", "error": str(exc)})
            return 2
        _print({"status": "ok", "action": "set", "key": key.strip(),
                "value": raw_value.strip(), "effective": effective})
        return 0
    settings = load_settings()
    problems = settings.validate()
    payload: dict[str, Any] = {"status": "ok", "effective": settings.summary()}
    if problems:
        payload["warnings"] = problems
    _print(payload)
    return 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "rebuild":
        return cmd_rebuild(args)
    if args.command == "drift":
        return cmd_drift_list(args) if args.drift_command == "list" else cmd_drift_resolve(args)
    if args.command == "sync":
        return cmd_sync(args)
    if args.command == "enrich":
        return cmd_enrich_plan(args)
    if args.command == "ima":
        if args.ima_command == "ingest":
            return cmd_ima_ingest(args)
        if args.ima_command == "search":
            return cmd_ima_search(args)
        return cmd_ima_status(args)
    if args.command == "config":
        return cmd_config(args)
    raise SystemExit(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
