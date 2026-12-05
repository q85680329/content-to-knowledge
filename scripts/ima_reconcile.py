#!/usr/bin/env python
"""Q100：ima ↔ 本地 对账。

要解决的问题
------------
此前「ima 侧是什么状态」全靠人肉：`core/cli.py ima ingest` 要人把
`get_knowledge_list` 的响应 JSON 手工灌进本地镜像表，没有任何自动调用方。
于是镜像表长期停在 12-03 的状态，27 组同名重复从来没被对账过。

本脚本把「拉取 → 覆盖镜像 → 出差异报告」做成一条命令：
`python scripts/ima_reconcile.py`

安全边界（很重要）
------------------
1. **只读远端**。不建夹、不上传、不改名、不移动、不删除。
2. **不物理删除本地镜像行**。远端已不存在的条目标成「远端已删」
   （``gone_at`` 语义复用），保留历史痕迹——ima 侧的删除是人在客户端
   做的，我们只是「发现它没了」，不是「我们删了它」。
3. **保护用户的资料夹**。``工作`` / ``个人证件与资料`` / ``图片素材``
   在远端存在，但那是用户自己的东西——报告里**只统计数量，不列标题、
   不进差异清单**，避免把用户的私人资产混进「待处置」列表。

输出
----
一份 JSON 报告 + 一段人看的摘要：
- 本地卷数 / 远端条目数 / 待投 / 远端已删 / 同名重复组数
- 重复组清单（标题 + 出现次数 + media_id）——**这是要人决策的部分**
- 孤儿清单（远端有、本地台账没有）
- 疑似过期（本地有、远端已删）

用法
----
    python scripts/ima_reconcile.py                 # 拉取 + 出报告
    python scripts/ima_reconcile.py --dry-run       # 只算不写镜像
    python scripts/ima_reconcile.py --out report.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import store  # noqa: E402
from core.ima_target import (  # noqa: E402
    PROTECTED_ROOT_FOLDERS,
    kb_id as default_kb_id,
)

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
EXPORT_DIR = ROOT / "ima-export"

# 远端条目类型：99 = 文件夹，其余为内容条目
FOLDER_TYPE = 99


def _is_protected_path(path: str) -> bool:
    """远端路径是否落在用户的禁碰区内（保护用户自己的资料）。"""
    if not path:
        return False
    head = path.split(" / ")[0].strip()
    return head in PROTECTED_ROOT_FOLDERS


def _local_volume_titles() -> dict[str, str]:
    """本地卷标题 → 文件名（用于对账时把远端条目对上本地卷）。"""
    out: dict[str, str] = {}
    if not EXPORT_DIR.exists():
        return out
    for p in EXPORT_DIR.glob("*.md"):
        try:
            first = p.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError):
            continue
        title = first.lstrip("# ").strip()
        if title:
            out[title] = p.name
    return out


def pull_remote(kb_id: str) -> tuple[dict[str, dict], dict[str, dict], set[str]]:
    """拉取远端全量（单次遍历）。

    返回 (条目镜像, 文件夹树, 受保护区条目数)：
    - 条目镜像：media_id → {title, media_type, folder_id, path}（**只有我们区的**）
    - 文件夹树：folder_id → {name, path, parent_id}（含受保护区，但只记结构）
    - 受保护区 id 集合：只用来判定「远端是否还存在」，**不记标题、不落明细**

    **【2026-12-06 重写为单次遍历】**
    原写法先 `list_folder_tree()`（递归列一遍所有夹），再对每个夹
    `list_knowledge()` 拉一遍内容——**每个夹查了两遍**，
    178 个夹 × 2 次 × 0.4s 限流 = 实测 **9 分钟**。
    现在每个夹只查一次，从同一份响应里同时取
    「子夹条目（media_type=99）」与「内容条目」，子夹直接拿来递归。

    **两个必须注意的口径**：
    ① `list_knowledge(limit=50)` 会**截断**——单夹超过 50 条就数不全。
       旧版报告里的「远端 454 条 / 受保护区 427 条」就是这么来的，
       **数字偏小**。现在自己翻页取全（上限 200/夹）。
       实测完整遍历 = 178 夹 / 626 条内容（旧口径 454，少了 172 条）。
    ② 子夹条目（media_type=99）也是 media_id，会和内容混在一起，
       **必须按 media_id 去重**。
    """
    import ima_openapi as ima

    items: dict[str, dict] = {}
    folders: dict[str, dict] = {}
    protected_ids: set[str] = set()
    visited: set[str] = set()
    protected_folders = 0

    def list_dir(folder_id: str) -> list[dict]:
        """列一个目录，翻页取全（单夹上限 200）。"""
        out: list[dict] = []
        cursor = ""
        while True:
            body: dict = {"knowledge_base_id": kb_id, "cursor": cursor,
                          "limit": 50}
            if folder_id:
                body["folder_id"] = folder_id
            data = ima.call(f"{ima.WIKI}/get_knowledge_list", body)
            out.extend(data.get("knowledge_list") or [])
            cursor = data.get("next_cursor") or ""
            if data.get("is_end", True) or not cursor or len(out) >= 200:
                return out

    def walk(folder_id: str, path_prefix: str, depth: int = 0) -> None:
        """递归遍历。子夹与内容从同一次列表里取。"""
        nonlocal protected_folders
        if folder_id in visited or depth > 8:
            return
        visited.add(folder_id)
        # 路径首段落在禁碰清单里 → 整棵子树都是用户的东西
        protected = _is_protected_path(path_prefix)
        for row in list_dir(folder_id):
            media_id = str(row.get("media_id") or "")
            if not media_id:
                continue
            title = str(row.get("title") or "")
            media_type = int(row.get("media_type") or 0)
            if media_type == FOLDER_TYPE:
                if media_id in folders:
                    continue
                folders[media_id] = {
                    "name": title,
                    "folder_id": media_id,
                    "parent_id": folder_id,
                    "path": f"{path_prefix}{title}",
                    "depth": depth,
                }
                if protected:
                    protected_folders += 1
                walk(media_id, f"{path_prefix}{title} / ", depth + 1)
                continue
            # 内容条目
            if protected:
                # 用户区：只记 id 计数，不记标题、不落镜像
                protected_ids.add(media_id)
                continue
            items[media_id] = {
                "title": title,
                "media_type": media_type,
                "folder_id": folder_id,
                "path": path_prefix,
            }

    walk("", "")

    print(f"  遍历完成：{len(folders)} 个夹 / 我们区 {len(items)} 条内容 / "
          f"受保护区 {len(protected_ids)} 条", flush=True)
    return items, folders, protected_ids


def reconcile(kb_id: str, *, dry_run: bool) -> dict:
    items, folders, protected_ids = pull_remote(kb_id)
    protected_count = len(protected_ids)

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        # 覆盖镜像
        if not dry_run:
            for media_id, meta in items.items():
                store.upsert_ima_items(conn, kb_id, [dict(
                    media_id=media_id,
                    title=meta["title"],
                    introduction="",
                    media_type=meta["media_type"],
                    file_size=0,
                    created_at=0,
                    can_fetch=1,
                    folder_info={"folder_id": meta["folder_id"]},
                )], folder_id=meta["folder_id"])
            conn.commit()

        local = {
            row["media_id"]: dict(row)
            for row in conn.execute(
                "select * from ima_items where kb_id=?", (kb_id,)).fetchall()
        }

        # 同名重复组（只统计内容条目，文件夹不算）
        #
        # 【2026-12-06 修】必须排除用户自有资料区（工作 / 个人证件与资料 /
        # 图片素材）——那里的同名 xlsx/pptx 是**用户自己的业务文件**
        # （年报、销量表、联系人表），不是我们的投递产物。我们既不能改
        # 它们，也不该把它们列进「需要人工决定保留哪个」——
        # 那会让报告看起来像「我们的内容有 11 组重复待清理」，
        # 而实际上其中 10 组是用户的资料，1 组才是我们的。
        by_title: dict[str, list[str]] = defaultdict(list)
        protected_dup_count = 0
        for media_id, meta in items.items():
            if not meta["title"]:
                continue
            if _is_protected_path(meta["path"]):
                protected_dup_count += 1
                continue
            by_title[meta["title"]].append(media_id)
        dup_groups = {
            title: ids for title, ids in by_title.items() if len(ids) > 1
        }

        # 远端有、本地没有 → 孤儿（本地台账没记过）
        orphans = [
            {"media_id": mid, "title": meta["title"], "path": meta["path"]}
            for mid, meta in items.items()
            if mid not in local and not _is_protected_path(meta["path"])
        ]

        # 本地有、远端已删 → 标「远端已删」（不物理删）
        #
        # ⚠️ 比对基准必须是**远端全部 id**（我们区 + 受保护区），
        # 不能只用我们区的 items。否则本地镜像表里上一轮灌进去的
        # 用户区条目会被误判成「远端已删」——实测报出 505 条，
        # 而实际上那些文件好好地在用户目录里。
        remote_ids = set(items) | protected_ids
        gone = [
            {"media_id": mid, "title": row["title"]}
            for mid, row in local.items()
            if mid not in remote_ids
        ]
        # 用户区在本地镜像表里的行数（历史灌入的）——单列，不算「丢失」
        protected_local_rows = sum(
            1 for mid in local if mid in protected_ids)
        if gone and not dry_run:
            for g in gone:
                conn.execute(
                    "update ima_items set can_fetch=0, synced_at=? where media_id=?",
                    (store.utc_now(), g["media_id"]))
            conn.commit()

        # 受保护区的统计（只报数量，不列标题）。
        # 数量由 pull_remote 单独数出来（受保护区条目不进 items，
        # 见 pull_remote 里的提速说明）。
        local_titles = _local_volume_titles()
        remote_titles = {meta["title"] for meta in items.values() if meta["title"]}

        report = {
            "kb_id": kb_id,
            "dry_run": dry_run,
            "local_volumes": len(local_titles),
            "remote_items": len(items),
            "remote_folders": len(folders),
            "protected_items_count": protected_count,
            "protected_note": "用户自有资料区，只统计数量，不列标题、不进差异清单",
            "orphan_count": len(orphans),
            "orphans": orphans[:50],
            "gone_count": len(gone),
            "gone": gone[:50],
            "protected_local_rows": protected_local_rows,
            "protected_local_rows_note":
                "本地镜像表里属于用户资料区的行（历史灌入），远端都在，不算丢失",
            "duplicate_groups": len(dup_groups),
            "duplicates": [
                {"title": t, "count": len(ids), "media_ids": ids}
                for t, ids in sorted(dup_groups.items(),
                                     key=lambda kv: -len(kv[1]))
            ][:50],
            "protected_duplicate_groups_excluded": protected_dup_count,
            "local_titles_not_on_remote": sorted(
                set(local_titles) - remote_titles)[:50],
        }
        return report
    finally:
        conn.close()


def print_summary(report: dict) -> None:
    print(f"知识库：{report['kb_id']}")
    print(f"本地卷数        {report['local_volumes']}")
    print(f"远端内容条目    {report['remote_items']}")
    print(f"远端文件夹      {report['remote_folders']}")
    print(f"用户资料区条目  {report['protected_items_count']}"
          f"（{report['protected_note']}）")
    print(f"远端有本地无    {report['orphan_count']}  ← 本地台账没记过")
    print(f"本地有远端无    {report['gone_count']}  ← 远端已被人工删除")
    if report.get("protected_local_rows"):
        print(f"用户区镜像行    {report['protected_local_rows']}  "
              f"（{report['protected_local_rows_note']}）")
    print(f"同名重复组      {report['duplicate_groups']}  ← 需要人工决定保留哪个"
          f"（已排除用户资料区的 {report.get('protected_duplicate_groups_excluded', 0)} 组）")
    missing = report["local_titles_not_on_remote"]
    if missing:
        print(f"\n本地有远端无（按卷名）{len(missing)} 个："
              + "、".join(missing[:8]) + ("…" if len(missing) > 8 else ""))
        print("  → 这些卷本地已生成但远端没有。下次投递会新建同名卷；"
              "远端当前无同名残留，无冲突风险。")
    if report["duplicates"]:
        print("\n[同名重复明细]")
        for d in report["duplicates"][:10]:
            print(f"  ×{d['count']}  {d['title']}")
    if report["orphans"]:
        print("\n[孤儿明细（前 10）]")
        for o in report["orphans"][:10]:
            print(f"  {o['title']}（{o['path'] or '根级'}）")


def main() -> int:
    ap = argparse.ArgumentParser(description="ima ↔ 本地对账（只读远端）")
    ap.add_argument("--kb", default="", help="知识库 ID（默认取配置）")
    ap.add_argument("--dry-run", action="store_true", help="只算不写本地镜像")
    ap.add_argument("--out", default="", help="把 JSON 报告写到指定路径")
    args = ap.parse_args()

    kb_id = args.kb or default_kb_id()
    try:
        report = reconcile(kb_id, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"对账失败：{type(exc).__name__}: {exc}")
        return 1

    print_summary(report)
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    else:
        print("\n" + json.dumps(
            {k: v for k, v in report.items()
             if k not in ("orphans", "gone", "duplicates")},
            ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
