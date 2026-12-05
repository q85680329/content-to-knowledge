#!/usr/bin/env python
"""投递前差异审查：ima 现状 vs 本地待投内容。

为什么需要它：ima **没有删除接口**。投进去的条目删不掉（只能改名），
夹也删不掉。所以「先本地改好 → 人检查 → 再投递」必须是流程的一部分，
而不是靠记性。本脚本把两边的差异列清楚，供人工过目。

对照三件事：
1. **结构**：ima 根目录与平台夹下有哪些文件夹、各有多少条目；
2. **卷**：本地 ima-export/ 的卷 vs ima 上的同名卷，内容指纹是否一致；
3. **图**：图文原图待投递清单（台账里已成功的算已投）。

输出 Markdown 报告到 docs/，同时打印摘要。全程只读，不改 ima。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import ima_openapi as ima  # noqa: E402
from build_kb import SLOT_REVIEW  # noqa: E402  唯一来源，避免两处硬编码不同步
from core.ima_target import kb_id as resolve_kb_id  # noqa: E402  Q90：kb_id 单一来源

sys.stdout.reconfigure(encoding="utf-8")

OUT_DIR = ROOT / "ima-export"
STATE_FILE = ROOT / "ima-export" / "upload-state.json"
IMG_STATE = ROOT / "config" / "state" / "ima_images.json"
REPORT = ROOT / "docs" / "ima-review.md"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def local_volumes() -> dict[str, dict]:
    """本地卷：文件 → {title, size, hash, review_only}。

    `review_only` = 待复核卷。**待复核卷不进 ima**（build_kb 投递时跳过
    SLOT_REVIEW）：这些条目是质检判定为不可信的内容（疑似幻觉、数字漂移、
    摘要不忠实），ima 的语义检索是全库范围的，混进去会污染正常答案。
    复核在本机控制台做，不需要在 ima 里看。
    """
    plan_path = OUT_DIR / "plan.json"
    titles: dict[str, str] = {}
    review_files: set[str] = set()
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        for f in plan.get("folders") or []:
            slot = f.get("slot")
            for v in f.get("volumes") or []:
                titles[v["file"]] = v.get("title") or v["file"]
                if slot == SLOT_REVIEW:
                    review_files.add(v["file"])
    out: dict[str, dict] = {}
    for p in sorted(OUT_DIR.glob("*.md")):
        out[p.name] = {
            "title": titles.get(p.name, p.stem),
            "size": p.stat().st_size,
            "hash": digest(p),
            "path": str(p),
            "review_only": p.name in review_files,
        }
    return out


def remote_tree(kb_id: str) -> dict:
    """ima 现状：根目录夹 + 平台夹下的二级夹与条目数。"""
    root = ima.list_folders(kb_id)
    tree: dict = {"root": root, "platform": {}, "root_items": []}
    try:
        items = ima.list_knowledge(kb_id, limit=200)
        tree["root_items"] = [
            {"title": it.get("title"), "type": it.get("media_type")}
            for it in items if it.get("media_type") != ima.FOLDER_TYPE
        ]
    except ima.ImaError as exc:
        tree["root_items"] = [{"error": str(exc)}]
    for name, fid in root.items():
        try:
            children = ima.list_folders(kb_id, fid)
        except ima.ImaError:
            children = {}
        entry: dict = {"folders": children, "items": {}, "child_items": {}}
        try:
            items = ima.list_knowledge(kb_id, folder_id=fid, limit=200)
            entry["items"] = {
                str(it.get("title")): str(it.get("media_id"))
                for it in items if it.get("media_type") != ima.FOLDER_TYPE
            }
        except ima.ImaError:
            pass
        # 二级夹（分类夹）里的条目——卷就装在这一层，不能只扫一层
        # （早期版本只扫平台夹直属，导致 20 个已投卷被判成「新增」）。
        for cname, cfid in children.items():
            try:
                citems = ima.list_knowledge(kb_id, folder_id=cfid, limit=200)
            except ima.ImaError:
                continue
            entry["child_items"][cname] = {
                str(it.get("title")): str(it.get("media_id"))
                for it in citems if it.get("media_type") != ima.FOLDER_TYPE
            }
        tree["platform"][name] = entry
    return tree


def reset_ledgers() -> int:
    """清空投递台账。

    ima 没有删除接口，远端条目只能人工在客户端删。删完之后台账必须一起清，
    否则下次重跑会认为「这些已经投过了」而跳过——你删掉的内容就永远回不来。
    """
    targets = [
        ROOT / "ima-export" / "upload-state.json",
        ROOT / "config" / "state" / "ima_images.json",
        ROOT / "config" / "state" / "ima_cards.json",
    ]
    for path in targets:
        if path.exists():
            backup = path.with_suffix(path.suffix + ".bak")
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            if path.name == "upload-state.json":
                path.write_text(json.dumps({"volumes": {}, "failed": []},
                                           ensure_ascii=False, indent=2),
                                encoding="utf-8")
            else:
                key = "cards" if "cards" in path.name else "uploaded"
                path.write_text(json.dumps({key: {}, "failed": {}},
                                           ensure_ascii=False, indent=2),
                                encoding="utf-8")
            print(f"已清空 {path.name}（旧版备份到 {backup.name}）")
        else:
            print(f"跳过 {path.name}（不存在）")
    print("\n台账已清零，下次 --apply 会重新投递全部内容。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ima 投递前差异审查")
    parser.add_argument("--kb", default=resolve_kb_id())
    parser.add_argument("--out", default=str(REPORT))
    parser.add_argument("--reset-ledger", action="store_true",
                        help="清空投递台账（远端条目已被手动删除后用，"
                             "否则重跑会以为「已投递」而跳过，你删的就回不来了）")
    args = parser.parse_args()

    if args.reset_ledger:
        return reset_ledgers()

    kb_id = args.kb
    lines: list[str] = []
    add = lines.append

    add("# ima 投递前差异审查")
    add("")
    add(f"知识库：`{kb_id}`")
    add("")

    # ---------------- 1. ima 现状 ----------------
    add("## 一、ima 当前结构")
    add("")
    tree = remote_tree(kb_id)
    add("### 根目录")
    add("")
    add(f"- 文件夹 {len(tree['root'])} 个")
    add(f"- 直属条目 {len(tree['root_items'])} 条")
    if tree["root_items"]:
        for it in tree["root_items"][:20]:
            add(f"  - {it.get('title')}")
    add("")
    add("### 平台夹下的二级夹")
    add("")
    add("| 夹 | 直属条目 | 子夹 |")
    add("|---|---|---|")
    for name, entry in sorted(tree["platform"].items()):
        add(f"| {name} | {len(entry['items'])} | {len(entry['folders'])} |")
    add("")

    # ---------------- 2. 卷差异 ----------------
    add("## 二、卷投递差异")
    add("")
    local = local_volumes()
    state = {}
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("volumes", {})

    # 远端所有条目（平台夹直属 + 二级分类夹里的）→ 标题 → 所在夹
    remote_titles: dict[str, str] = {}
    for pname, entry in tree["platform"].items():
        for title in entry["items"]:
            remote_titles[title] = pname
        for cname, items in entry["child_items"].items():
            for title in items:
                remote_titles[title] = f"{pname}/{cname}"

    pending = []
    unchanged = []
    archived = []
    review_only = []
    for fname, meta in sorted(local.items()):
        title = meta["title"]
        record = state.get(title) or {}
        if meta.get("review_only"):
            review_only.append(title)
            continue
        if record.get("hash") == meta["hash"] and title in remote_titles:
            unchanged.append(title)
        elif title in remote_titles:
            archived.append(title)      # 远端有旧版 → 需改名归档后重投
        else:
            pending.append(title)       # 远端没有 → 新投

    add(f"- 本地待投卷：**{len(pending)}** 个")
    add(f"- 内容已变（需归档旧版后重投）：**{len(archived)}** 个")
    add(f"- 内容未变（跳过）：**{len(unchanged)}** 个")
    add(f"- ⛔ 待复核卷（**不进 ima**）：**{len(review_only)}** 个")
    add("")
    add("> **待复核卷为什么不投**：这些条目是质检判定为不可信的内容"
        "（疑似幻觉、数字漂移、摘要不忠实）。ima 的语义检索是全库范围的，"
        "混进去会污染正常答案。复核在本机控制台做（`/api/review`），"
        "不需要在 ima 里看——本地 md 照常生成，照样能读。")
    add("")
    if archived:
        add("需重投的卷（旧版会改名成「[归档] 原名」并移进该分类的「· 归档」子夹）：")
        add("")
        for t in archived:
            add(f"- {t}")
        add("")
    if pending:
        add("新增的卷：")
        add("")
        for t in pending:
            add(f"- {t}")
        add("")

    # ---------------- 3. 图片 ----------------
    add("## 三、图文卡片投递差异")
    add("")
    card_state = {}
    card_path = ROOT / "config" / "state" / "ima_cards.json"
    if card_path.exists():
        card_state = json.loads(card_path.read_text(encoding="utf-8"))
    cards_done = len(card_state.get("cards") or {})
    add(f"- 图文卡片 md：**162** 张（图文收藏逐图 OCR + 内嵌原图）")
    add(f"- 已投递：**{cards_done}** 张")
    add(f"- 待投递：**{max(0, 162 - cards_done)}** 张")
    add("")
    add("**⛔ 不再投递裸图。** 原图一律以 md 形式交付——"
        "图文收藏走「图文卡片 md」，正文卷里也内嵌原图与封面。")
    add("")
    add("> ⚠️ ima 里现有的「图片素材」独立夹是 **428 张无上下文的裸图**，"
        "与「可读、可搜、有上下文」的目标冲突，且 ima 无删除接口——"
        "**需要你在 ima 客户端手工删掉该夹**（9 个分类夹下各一个），"
        "删完再执行 `python scripts/ima_review.py --reset-ledger` 清台账。")
    add("")

    # ---------------- 4. 建议动作 ----------------
    add("## 四、建议动作")
    add("")
    add("**投递闸门**：`--apply`（意图）+ `--confirm-upload`（本地已人工检查）"
        "**两个开关同时给**才真投递。只给 `--apply` 会被拦下。")
    add("")
    add("```bash")
    add("cd /d/douyin-knowledge")
    add("python scripts/build_kb.py --export            # 重建本地卷（不联网）")
    add("python scripts/build_image_cards.py            # 重建图文卡片 md（不投递）")
    add("python scripts/ima_review.py                   # 出差异报告")
    add("# —— 人工检查通过后 ——")
    add("python scripts/build_kb.py --apply --confirm-upload"
        "      # 归档旧卷 + 投递新卷")
    add("python scripts/build_image_cards.py --apply --confirm-upload"
        " # 投递图文卡片 md")
    add("```")
    add("")
    add("**投递前你需要在 ima 客户端手工做的两件事**：")
    add("")
    add("1. 删掉 9 个分类夹下的「图片素材」子夹（428 张裸图）→ "
        "然后 `python scripts/ima_review.py --reset-ledger`")
    add("2. 删掉 20:45 那一版的旧卷（卷名是 `NN-分类名-N` 那种，"
        "新卷名是 `分类名 · n/m`，标题对不上不会自动归档）")
    add("")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告：{out}")
    print(f"待投卷 {len(pending)}，需重投 {len(archived)}，未变 {len(unchanged)}，"
          f"待复核不进 ima {len(review_only)}，图文卡片已投 {cards_done}/162")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
