#!/usr/bin/env python
"""Idempotent upload ledger for the ima export volumes.

The actual write to ima goes through ima OpenAPI (note-as-carrier, no COS,
no MCP). This script owns bookkeeping plus the deliver driver:

    plan            list volumes that are new or whose content changed
    put  <file> <url> <headers.json>   stream the file to the presigned URL
    mark <file> <media_id>             record a successful add_knowledge
    status          show what ima already holds
    deliver         plan -> upload -> mark 循环（D1 投递队列：失败保持待传，重跑幂等）

State lives in ima-export/.ima-state.json and is keyed by volume sha256, so a
re-export that changes nothing uploads nothing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

import ima_openapi  # noqa: E402
from core.ima_target import kb_id as resolve_kb_id  # noqa: E402  Q90：kb_id 单一来源

ROOT = Path(__file__).resolve().parent.parent
EXPORT_DIR = ROOT / "ima-export"
STATE = EXPORT_DIR / ".ima-state.json"
MANIFEST = EXPORT_DIR / "manifest.json"


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"knowledge_base_id": resolve_kb_id(), "volumes": {}}


def save_state(state: dict) -> None:
    """Q88：台账必须原子写。写坏 → 下次回退成空台账 → 全部重投 → ima 删不掉 → 重复文件。"""
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def load_manifest() -> dict:
    if not MANIFEST.exists():
        raise SystemExit("manifest.json missing; run export_ima.py first")
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def cmd_plan(_: argparse.Namespace) -> int:
    manifest = load_manifest()
    state = load_state()
    pending, current = [], []
    for volume in manifest["volumes"]:
        record = state["volumes"].get(volume["file"])
        if record and record.get("sha256") == volume["sha256"]:
            current.append(volume["file"])
            continue
        pending.append(
            {
                "file": volume["file"],
                "path": str(EXPORT_DIR / volume["file"]),
                "entries": volume["entries"],
                "bytes": volume["bytes"],
                "sha256": volume["sha256"],
                "reason": "changed" if record else "new",
            }
        )
    print(json.dumps({"pending": pending, "already_current": current}, ensure_ascii=False, indent=2))
    return 0


def cmd_put(args: argparse.Namespace) -> int:
    path = Path(args.path)
    payload = path.read_bytes()
    headers = json.loads(Path(args.headers).read_text(encoding="utf-8"))
    headers = {str(k): str(v) for k, v in headers.items()}
    request = urllib.request.Request(args.url, data=payload, headers=headers, method="PUT")
    with urllib.request.urlopen(request, timeout=180) as response:
        print(json.dumps({"file": path.name, "status": response.status, "bytes": len(payload)}))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    manifest = load_manifest()
    volume = next((v for v in manifest["volumes"] if v["file"] == args.file), None)
    if volume is None:
        # Derived documents (e.g. the digest) are not part of the export manifest.
        path = EXPORT_DIR / args.file
        if not path.exists():
            raise SystemExit(f"unknown volume: {args.file}")
        payload = path.read_bytes()
        volume = {"file": args.file, "sha256": hashlib.sha256(payload).hexdigest(), "entries": 1}
    state = load_state()
    state["volumes"][args.file] = {
        "sha256": volume["sha256"],
        "media_id": args.media_id,
        "entries": volume["entries"],
        "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_state(state)
    print(json.dumps({"marked": args.file, "media_id": args.media_id}, ensure_ascii=False))
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    manifest = load_manifest()
    state = load_state()
    done = [v for v in manifest["volumes"] if v["file"] in state["volumes"]]
    print(
        json.dumps(
            {
                "knowledge_base_id": state.get("knowledge_base_id"),
                "total_volumes": len(manifest["volumes"]),
                "uploaded": len(done),
                "uploaded_entries": sum(v["entries"] for v in done),
                "last_upload": max(
                    (r["uploaded_at"] for r in state["volumes"].values()), default=None
                ),
            },
            ensure_ascii=False,
        )
    )
    return 0


def pending_volumes(manifest: dict, state: dict) -> list[dict]:
    """plan 的核心判定：sha256 变了或没传过 = 待投递。"""
    pending = []
    for volume in manifest["volumes"]:
        record = state["volumes"].get(volume["file"])
        if record and record.get("sha256") == volume["sha256"]:
            continue
        pending.append(volume)
    return pending


def cmd_deliver(args: argparse.Namespace) -> int:
    """投递队列：plan -> upload_markdown -> mark，失败保持待传，重跑幂等。

    中断随时可以重来：已成功的卷 sha256 没变，plan 不会再选中它。
    """
    manifest = load_manifest()
    state = load_state()
    kb_id = args.kb or state.get("knowledge_base_id") or ""
    if not kb_id:
        raise SystemExit("不知道往哪个知识库传：用 --kb 或在 state 里补 knowledge_base_id")

    folder_id = ""
    if args.folder:
        folder_id = ima_openapi.ensure_folder(kb_id, args.folder)
        print(f"目标文件夹：{args.folder}（{folder_id}）")

    pending = pending_volumes(manifest, state)
    print(f"待投递 {len(pending)} / 共 {len(manifest['volumes'])} 卷")
    if args.dry_run:
        for v in pending:
            record = state["volumes"].get(v["file"])
            reason = "changed" if record else "new"
            print(f"  [{reason}] {v['file']}（{v['entries']} 条）")
        return 0

    ok = dup = fail = 0
    for index, volume in enumerate(pending, 1):
        if args.limit and ok >= args.limit:
            print(f"达到 --limit {args.limit}，停止（剩 {len(pending) - index + 1} 卷下次继续）")
            break
        path = EXPORT_DIR / volume["file"]
        if not path.exists():
            print(f"  ✗ [{index}/{len(pending)}] {volume['file']} 本地文件不存在")
            fail += 1
            continue

        media_id = ""
        last_err = ""
        for attempt in (1, 2):
            try:
                media_id = ima_openapi.upload_markdown(
                    kb_id, path, folder_id=folder_id, dedupe=True
                )
                break
            except ima_openapi.ImaError as exc:
                last_err = f"{exc.code}: {exc.msg}"
                print(f"  ↻ [{index}/{len(pending)}] {volume['file']} 第 {attempt} 次失败 {last_err}")
                time.sleep(3 * attempt)

        if media_id == "" and not last_err:
            # dedupe 查到同名已存在：内容大概率已在库里，记为 skip-dup，防止无限重试
            dup += 1
            media_id = "dedup-exists"
            print(f"  = [{index}/{len(pending)}] {volume['file']} 同名已存在，跳过")
        elif not media_id:
            fail += 1
            print(f"  ✗ [{index}/{len(pending)}] {volume['file']} 两次重试仍失败，保持待传")
            continue
        else:
            ok += 1
            print(f"  ✓ [{index}/{len(pending)}] {volume['file']} → {media_id}")

        state = load_state()  # 重读再写，避免覆盖别处刚记的账
        state["volumes"][volume["file"]] = {
            "sha256": volume["sha256"],
            "media_id": media_id,
            "entries": volume["entries"],
            "folder_id": folder_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        save_state(state)
        time.sleep(args.pause)

    print(f"\n本批：成功 {ok}，同名跳过 {dup}，失败 {fail}")
    if fail:
        print("失败的卷保持待传状态，直接重跑 deliver 即可（幂等）")
    return 0 if not fail else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan").set_defaults(func=cmd_plan)
    sub.add_parser("status").set_defaults(func=cmd_status)
    put = sub.add_parser("put")
    put.add_argument("path")
    put.add_argument("url")
    put.add_argument("headers")
    put.set_defaults(func=cmd_put)
    mark = sub.add_parser("mark")
    mark.add_argument("file")
    mark.add_argument("media_id")
    mark.set_defaults(func=cmd_mark)
    deliver = sub.add_parser("deliver", help="plan→上传→记账 循环，幂等可重跑")
    deliver.add_argument("--kb", default="", help="知识库 id，缺省用 state 里的")
    deliver.add_argument("--folder", default="", help="投递到的文件夹名（不存在会自动建）")
    deliver.add_argument("--limit", type=int, default=0, help="本批最多传几卷")
    deliver.add_argument("--pause", type=float, default=2.0, help="卷间隔秒数")
    deliver.add_argument("--dry-run", action="store_true")
    deliver.set_defaults(func=cmd_deliver)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
