#!/usr/bin/env python
"""【已弃用】把原图直传到 ima 的「图片素材」独立夹。

为什么弃用（2026-12-05，用户拍板）
----------------------------------
原图在 ima 里以 272 张**裸图**形式躺在「<分类>/图片素材/」子夹里，代价有三：

1. 裸图没有上下文——搜得到图，读不出「这张图在讲什么」；
2. 同一个信息出现两次（md 卷 + 裸图夹），检索时互相稀释；
3. ima 没有删除接口，一旦投进去就是永久污染（只能靠人工在客户端删）。

现在的口径：**图片一律以 md 形式交付**
- 图文收藏 → 「图文卡片 md」（`scripts/build_image_cards.py`）：
  标题 + 元信息表 + 逐图 OCR + 内嵌原图；
- 正文卷 → `scripts/build_kb.py` 在条目里内嵌原图与封面。

所以本脚本不再进入投递流程，保留它只是因为
`config/state/ima_images.json` 台账要靠它解释来历（哪些裸图投过、投到哪）。
**不要再用 --apply。** 脚本里保留 --apply 分支只为不破坏历史调用，
但已不在 R 批次的投递清单内。

技术细节见 `docs/ima-capability-map.md` 2.5.1（文件线实测）。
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
from core.ima_target import kb_id as resolve_kb_id  # noqa: E402  Q90：kb_id 单一来源
from build_kb import GROUP_SLOT, GROUP_TITLE, SLOT_BUY_TOOL, NAME_BUY_TOOL  # noqa: E402
from plan_structure import DOMAIN_GROUP, classify_item  # noqa: E402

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
    """判定这条图文该进哪个分类夹。判不出领域就不进 ima（与 build_kb 同口径）。

    统一走 plan_structure.classify_item：标签从标题提，与 build_kb 一致。
    """
    cls = classify_item(item.get("title") or "")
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


def write_manifest(plan: list[tuple[dict, int, str, list[Path]]],
                   state: dict) -> Path:
    """生成投递清单（只写本地，不联网）。

    ima 没有删除接口，投进去就是永久的。所以默认只出清单让人过目，
    确认无误再加 --apply 真传——闸门做进命令行，不靠自觉。
    """
    lines = [
        "# 图文原图投递清单（待确认）",
        "",
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"可投递条目 **{len(plan)}** 条，图片 **{sum(len(x[3]) for x in plan)}** 张。",
        f"已成功投递（台账记账）：{len(state['uploaded'])} 张"
        + (f"，失败 {len(state['failed'])} 张" if state["failed"] else ""),
        "",
        "确认无误后执行：",
        "",
        "```bash",
        "cd /d/douyin-knowledge && python scripts/ima_upload_images.py --apply",
        "```",
        "",
        "---",
        "",
    ]
    current = None
    for item, slot, title, imgs in plan:
        if (slot, title) != current:
            current = (slot, title)
            lines.append(f"## {slot:02d} {title} / 图片素材")
            lines.append("")
        base = clean_name(item["title"]) or f"图文-{item['native_id']}"
        done = 0
        pending = []
        for index, img in enumerate(imgs, 1):
            key = f"{item['native_id']}/{img.name}"
            if key in state["uploaded"]:
                done += 1
            else:
                pending.append(f"{base} · 图 {index:02d}{img.suffix.lower()}")
        if done:
            lines.append(f"- {base}　（{done}/{len(imgs)} 张已投递）")
        for name in pending:
            lines.append(f"- {name}")
        lines.append("")
    out = ROOT / "config" / "state" / "ima_images_manifest.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="【已弃用】图文原图批量上传 ima")
    parser.add_argument("--limit", type=int, default=0, help="本次最多传多少张（0=不限）")
    parser.add_argument("--apply", action="store_true",
                        help="真投递。不加这个参数只出清单，不联网")
    parser.add_argument("--dry-run", action="store_true", help="只列出计划，不真传")
    parser.add_argument("--i-know-it-is-deprecated", action="store_true",
                        help="明确知道脚本已弃用仍然投递时才加（默认拒绝投递）")
    args = parser.parse_args()

    if args.apply and not args.i_know_it_is_deprecated:
        print("本脚本已弃用：裸图夹与「可读、可搜、有上下文」的目标冲突，"
              "且 ima 无删除接口。\n"
              "图片现在走 md 交付（图文卡片 md + 正文卷内嵌图）：\n"
              "  python scripts/build_image_cards.py --apply   # 图文卡片 md\n"
              "如确需恢复裸图投递，请显式加 --i-know-it-is-deprecated。")
        return 2

    kb_id = resolve_kb_id()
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

    # 默认只出清单：ima 没有删除接口，投进去就是永久的。
    # 确认无误再加 --apply。
    if not args.apply:
        manifest = write_manifest(plan, state)
        pending = sum(len(x[3]) for x in plan) - sum(
            1 for item, _, _, imgs in plan for img in imgs
            if f"{item['native_id']}/{img.name}" in state["uploaded"]
        )
        print(f"未指定 --apply，只出清单不投递。")
        print(f"清单：{manifest}")
        print(f"待投递 {pending} 张（已投递 {len(state['uploaded'])} 张）。")
        print("确认后执行：python scripts/ima_upload_images.py --apply")
        return 0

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
