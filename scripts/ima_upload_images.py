#!/usr/bin/env python
"""把图文收藏的原图直传进 ima（批次 D / L3）。

背景（2026-12-05 实测修正）：
- 289 条 media_kind='image' 的收藏此前只以标题进卷，画面内容完全没进知识库。
- ima 的笔记线（note）装不了图片；文件线（media）可以：
  create_media 拿 COS 临时凭证 → PUT 二进制 → add_knowledge 入库。
  实测 add_knowledge **必须带 media_type**，否则报 220001 参数错误。
- 条目标题恒等于 file_name（传 title 参数无效），所以可读名字要塞进 file_name。

目标位置：`抖音/<NN 分类名>/图片素材/`。
分类沿用 build_kb 的口径（同一套 classify/DOMAIN_GROUP/GROUP_SLOT），
这样图片和卷一定落在同一个分类下，不会出现「卷在 A 夹、图片在 B 夹」。

只传保留条目（keep_status != 'drop'）——被判低价值的内容不进知识库。
本地图片缺失的条目跳过并记账，不猜、不补。

断点续传：台账 config/state/ima_images.json 逐条落盘，中断后重跑自动跳过已传。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import ima_openapi as ima  # noqa: E402
from build_kb import GROUP_SLOT, GROUP_TITLE, SLOT_BUY_TOOL, NAME_BUY_TOOL  # noqa: E402
from plan_structure import DOMAIN_GROUP, classify  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
STATE_FILE = ROOT / "config" / "state" / "ima_images.json"
MEDIA_DIR = ROOT / "media" / "douyin"
PLATFORM = "抖音"
SUB_FOLDER = "图片素材"

# ima 文件名不能带换行/引号，标题里的长句也要截断，否则列表会被长名撑爆
_BAD_CHARS = re.compile(r'[\r\n\t"\'<>|\\]')
MAX_TITLE_CHARS = 42


def clean_name(text: str, limit: int = MAX_TITLE_CHARS) -> str:
    """把条目标题洗成能当文件名的短名。

    抖音采集的标题尾部总挂一串话题标签，对文件名是纯噪声（标签在卷正文里
    已经单独成行），所以先去掉尾部的 #标签；再截断时若落在标签中间，
    把残缺的那截也删掉，别留下「…#建材#」这种断头标签。
    """
    text = _BAD_CHARS.sub(" ", text or "").strip()
    text = re.sub(r"(?:\s*#\S*)+$", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > limit:
        text = re.sub(r"#\S*$", "", text[:limit]).strip()
        text = re.sub(r"\s+", " ", text)
    text = text.strip(" #·、，,")
    return text or "未命名图文"


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"uploaded": {}, "failed": {}, "skipped": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_items() -> list[dict]:
    """取保留的图文条目。"""
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select uid, native_id, title, author, bucket, source_url,"
        " (select note_path from items i2 where i2.uid = items.uid) as note_path,"
        " keep_status from items where media_kind = 'image'"
        " and (keep_status is null or keep_status != 'drop')"
        " order by uid"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def row_for_classify(item: dict) -> dict:
    """构造 classify 需要的行。desc 取标题（图文没有独立的描述段）。"""
    title = (item.get("title") or "").strip()
    return {
        "title": title,
        "desc": title,
        "tags": [],
        "author": item.get("author") or "",
    }


def target_slot(item: dict) -> tuple[int, str] | None:
    """判定这条图文该进哪个分类夹。判不出领域就不进 ima（与 build_kb 同口径）。"""
    cls = classify(row_for_classify(item))
    domains = cls.get("domains") or []
    if not domains:
        return None
    if cls.get("intent") == "buy":
        return SLOT_BUY_TOOL, NAME_BUY_TOOL
    group = DOMAIN_GROUP.get(domains[0], "")
    slot = GROUP_SLOT.get(group)
    if not slot:
        return None
    title = GROUP_TITLE.get(group, group)
    return slot, title


def local_images(native_id: str) -> list[Path]:
    folder = MEDIA_DIR / str(native_id)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))


def ensure_tree(kb_id: str) -> dict[int, str]:
    """建出 平台夹 → 分类夹 → 图片素材 三层，返回 {slot: 图片素材 folder_id}。"""
    root = ima.list_folders(kb_id)
    plat_id = root.get(PLATFORM)
    if not plat_id:
        plat_id = ima.create_folder(kb_id, PLATFORM)
        print(f"  + 建平台夹 {PLATFORM}")
    cats = ima.list_folders(kb_id, plat_id)
    out: dict[int, str] = {}
    for slot, title in sorted(needed_slots().items()):
        name = f"{slot:02d} {title}"
        cat_id = cats.get(name)
        if not cat_id:
            cat_id = ima.create_folder(kb_id, name, plat_id)
            print(f"  + 建分类夹 {name}")
            cats[name] = cat_id
        subs = ima.list_folders(kb_id, cat_id)
        sub_id = subs.get(SUB_FOLDER)
        if not sub_id:
            sub_id = ima.create_folder(kb_id, SUB_FOLDER, cat_id)
            print(f"  + 建子夹 {name}/{SUB_FOLDER}")
        out[slot] = sub_id
    return out


_NEEDED: dict[int, str] = {}


def needed_slots() -> dict[int, str]:
    return _NEEDED


def main() -> int:
    parser = argparse.ArgumentParser(description="图文原图批量上传 ima")
    parser.add_argument("--limit", type=int, default=0, help="本次最多传多少张（0=不限）")
    parser.add_argument("--dry-run", action="store_true", help="只列出计划，不真传")
    parser.add_argument("--skip-existing", action="store_true",
                        help="跳过台账里已成功的条目（默认就会跳，此参数只为语义清晰）")
    args = parser.parse_args()

    kb_id = os.environ.get("IMA_KB_ID", "").strip() or "ima_kb_TZadH1yS"
    kb_file = ROOT / "config" / "ima_kb.txt"
    if kb_file.exists():
        kb_id = kb_file.read_text(encoding="utf-8").strip() or kb_id

    items = load_items()
    print(f"保留的图文条目：{len(items)} 条")

    # 先算出每个条目该去哪个分类夹
    plan: list[tuple[dict, int, str, list[Path]]] = []
    no_slot: list[str] = []
    for item in items:
        slot_info = target_slot(item)
        if not slot_info:
            no_slot.append(item["uid"])
            continue
        slot, title = slot_info
        imgs = local_images(item["native_id"])
        if not imgs:
            continue
        plan.append((item, slot, title, imgs))

    _NEEDED.clear()
    for _, slot, title, _ in plan:
        _NEEDED[slot] = title

    total_images = sum(len(x[3]) for x in plan)
    print(f"可上传条目 {len(plan)} 条，图片 {total_images} 张")
    print(f"跳过（领域判不出，不进 ima）：{len(no_slot)} 条")
    missing = len(items) - len(plan) - len(no_slot)
    if missing:
        print(f"跳过（本地无图）：{missing} 条")

    if args.dry_run:
        for item, slot, title, imgs in plan[:10]:
            print(f"  [{slot:02d} {title}] {clean_name(item['title'])[:30]}  {len(imgs)} 张")
        print("dry-run 结束，未上传。")
        return 0

    state = load_state()
    folders = ensure_tree(kb_id)

    done = 0
    failed = 0
    for item, slot, title, imgs in plan:
        folder_id = folders.get(slot)
        if not folder_id:
            continue
        base = clean_name(item["title"]) or f"图文-{item['native_id']}"
        for index, img in enumerate(imgs, 1):
            key = f"{item['native_id']}/{img.name}"
            if key in state["uploaded"]:
                done += 1
                continue
            file_name = f"{base} · 图 {index:02d}{img.suffix.lower()}"
            try:
                media_id = ima.upload_file(
                    kb_id, img, folder_id=folder_id, file_name=file_name
                )
            except ima.ImaError as exc:
                state["failed"][key] = str(exc)[:200]
                save_state(state)
                failed += 1
                print(f"  ✗ {file_name[:50]} → {exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                state["failed"][key] = f"{type(exc).__name__}: {exc}"[:200]
                save_state(state)
                failed += 1
                print(f"  ✗ {file_name[:50]} → {type(exc).__name__}: {exc}")
                continue
            state["uploaded"][key] = {
                "media_id": media_id,
                "folder": f"{slot:02d} {title}/{SUB_FOLDER}",
                "file_name": file_name,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            state["failed"].pop(key, None)
            save_state(state)
            done += 1
            print(f"  ✓ [{slot:02d} {title}] {file_name[:60]}")
            if args.limit and done >= args.limit:
                print(f"\n到达 --limit {args.limit}，停止。")
                return 0

    print(f"\n完成：成功 {done}，失败 {failed}，"
          f"累计已传 {len(state['uploaded'])} 张")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
