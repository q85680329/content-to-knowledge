#!/usr/bin/env python
"""图文卡片：一条纯图文收藏 = 一张带说明的 md 卡片。

为什么不是「一堆裸图」（2026-12-05 实测）：
- 裸图丢在夹里只有文件名，没有标题、没有摘要、没有上下文，等于把知识
  拆散成看不懂的碎片。
- ima 的 markdown 导入器**会自己下载远程图片、存进 ima 自己的库，
  并对图片做 OCR**（实测回读到 `<img src="ima内部路径" alt="OCR全文">`）。
  所以卡片里写 `![](原图直链)` 就行：图能显示、永久有效、还能被文字检索，
  不需要把图片单独传一遍。

产出：ima-export-cards/<分类>/<标题> · 图文卡片.md
投递：抖音/<NN 分类名>/图文卡片/

默认只生成本地卡片并出清单；加 --apply 才投递（ima 没有删除接口，
投进去就是永久的，必须过人工检查）。
"""
from __future__ import annotations

import argparse
import json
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
from core.ima_target import kb_id as resolve_kb_id  # noqa: E402  Q90：kb_id 单一来源
from core.textutil import ocr_lead as textutil_ocr_lead  # noqa: E402
from core.upload_gate import require_confirm  # noqa: E402
from plan_structure import DOMAIN_GROUP, classify_item  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
CARD_DIR = ROOT / "ima-export-cards"
STATE_FILE = ROOT / "config" / "state" / "ima_cards.json"
SUB_FOLDER = "图文卡片"
PLATFORM = "抖音"
MAX_IMAGES = 30

_BAD_CHARS = re.compile(r'[\r\n\t"\'<>|\\]')
# Windows 文件名的禁用字符集（比正文清洗更严）：< > : " / \ | ? *
# 以及结尾的点与空格。踩过：`人声齿音突出? 肥波ProDS…` 里的 ? 让 open() 报
# OSError Invalid argument——正文里保留原字符，只有**文件名**要洗。
_WIN_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def clean_name(text: str, limit: int = 46) -> str:
    """洗成合法的 Windows 文件名（正文里的原标题不动）。"""
    text = _BAD_CHARS.sub(" ", text or "").strip()
    text = re.sub(r"(?:\s*#\S*)+$", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    text = _WIN_BAD.sub(" ", text)
    if len(text) > limit:
        text = re.sub(r"#\S*$", "", text[:limit]).strip()
    text = re.sub(r"\s+", " ", text)
    text = text.strip(" #·、，,. ")
    return text or "未命名图文"


def load_items() -> list[dict]:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid, i.native_id, i.title, i.author, i.first_seen, i.source_url,"
        " i.ocr_text, i.image_urls,"
        " (select s.summary from summaries s where s.uid=i.uid and s.status='ok') as summary,"
        # 图文条目没有口播，summaries 里的摘要是拿空转录归纳出来的，
        # 结果是「转录内容语义混乱，无法提取具体要点」这种废话。
        # 有没有口播，用来判断这份摘要能不能用。
        " (select count(*) from transcripts t where t.uid=i.uid and t.status='ok') as n_transcript"
        " from items i where i.media_kind='image'"
        " and (i.keep_status is null or i.keep_status != 'drop')"
        " order by i.uid"
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["images"] = json.loads(d["image_urls"] or "[]")
        except (json.JSONDecodeError, TypeError):
            d["images"] = []
        d["ocr"] = (d["ocr_text"] or "").strip()
        # 图文条目的摘要一律以画面文字为准：抖音图文虽然可能带音轨，
        # 但那基本是背景音乐，ASR 出来的是「我要去看的最远的地方和你收租到了
        # 梦想像从来没有事过往事过上还像心甘非洲有天空那样」这种歌词，
        # 拿它归纳出来的摘要自然是「转录内容语义混乱，无法提取具体要点」。
        # 图文的知识本来就在画面里，所以导读取自 OCR。
        d["summary"] = ocr_lead(d["ocr"]) or (d.get("summary") or "")
        out.append(d)
    return out


def ocr_lead(ocr: str) -> str:
    """图文没有口播，摘要只能从画面文字里取。

    取前几行有实质内容的文字（跳过空行与「图 01.jpg」这类图注），
    拼成一句导读。宁可短，不要拿空转录硬凑一段废话。
    """
    return textutil_ocr_lead(ocr)


def target_slot(item: dict) -> tuple[int, str] | None:
    # 统一走 plan_structure.classify_item：从标题提 # 标签，与 build_kb 同口径。
    # 此前这里传 tags=[]，同一图文会落进和正文卷不同的分类。
    cls = classify_item(item.get("title") or "")
    if cls.get("intent") == "buy":
        return SLOT_BUY_TOOL, NAME_BUY_TOOL
    domains = cls.get("domains") or []
    if not domains:
        return None
    group = DOMAIN_GROUP.get(domains[0], "")
    slot = GROUP_SLOT.get(group)
    if not slot:
        return None
    return slot, GROUP_TITLE.get(group, group)


def card_markdown(item: dict) -> str:
    title = (item.get("title") or "").strip() or "（无标题）"
    images = item.get("images") or []
    ocr = item.get("ocr") or ""
    now = time.strftime("%Y-%m-%d %H:%M")
    # 元信息用引用块而不是 markdown 表格：没有证据表明 ima 会渲染表格，
    # 万一不渲染，卡片第一眼就是一堆竖线。引用块是实测能渲染的。
    lines = [
        f"# {title}",
        "",
        f"> 图文收藏 · 作者 {(item.get('author') or '未知')[:30]}"
        + (f" · 收录于 {(item.get('first_seen') or '')[:7]}" if item.get("first_seen") else "")
        + f" · {len(images)} 张图",
        f"> 类型：抖音图文分享（无口播，知识在画面里）· 画面文字 {len(ocr)} 字",
        f"> 原链接：{item.get('source_url') or '—'}",
        "",
    ]
    if item.get("summary"):
        lines += ["**讲了什么**：", "", item["summary"], ""]
    if ocr:
        lines += ["**画面文字**（逐图 OCR）：", "", ocr, ""]
    if images:
        lines += ["**原图**：", ""]
        for index, url in enumerate(images[:MAX_IMAGES], 1):
            lines.append(f"![图 {index}]({url})")
        lines.append("")
    lines += ["---", "",
              f"共 {len(images)} 张图 · 生成于 {now} · 源：抖音收藏", ""]
    return "\n".join(lines)


def build_cards() -> list[dict]:
    """生成卡片文件，返回 [{path, title, slot, cat, uid}]。"""
    items = load_items()
    CARD_DIR.mkdir(parents=True, exist_ok=True)
    plan: list[dict] = []
    used: set[str] = set()
    for item in items:
        slot_info = target_slot(item)
        if not slot_info:
            continue
        slot, cat = slot_info
        images = item.get("images") or []
        if not images:
            continue
        base = clean_name(item.get("title") or "")
        name = f"{base} · 图文卡片.md"
        # 同名冲突：加序号
        counter = 2
        while name in used:
            name = f"{base} · 图文卡片 {counter}.md"
            counter += 1
        used.add(name)
        folder = CARD_DIR / f"{slot:02d} {cat}"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(card_markdown(item), encoding="utf-8")
        plan.append({"path": str(path), "title": path.stem, "slot": slot,
                     "cat": cat, "uid": item["uid"], "images": len(images)})
    purge_stale_cards({str(Path(c["path"])) for c in plan})
    return plan


def purge_stale_cards(fresh: set[str]) -> None:
    """删掉本轮没再生成的旧卡片与空分类目录。

    条目被过滤掉（游戏内容、drop）后，旧卡片会留在目录里变成幽灵卡片——
    数量对不上，人工检查时也看不出它已经不该在库。
    """
    stale = sorted(
        str(p) for p in CARD_DIR.rglob("*.md") if str(p) not in fresh
    )
    for path in stale:
        Path(path).unlink(missing_ok=True)
    # 空分类目录（分类整体没卡片了）也清掉
    for folder in sorted(CARD_DIR.glob("*"), reverse=True):
        if folder.is_dir() and not any(folder.rglob("*.md")):
            folder.rmdir()
    if stale:
        print(f"清理过期卡片 {len(stale)} 张")


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"cards": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def ensure_tree(kb_id: str, slots: dict[int, str]) -> dict[int, str]:
    root = ima.list_folders(kb_id)
    plat_id = root.get(PLATFORM) or ima.create_folder(kb_id, PLATFORM)
    cats = ima.list_folders(kb_id, plat_id)
    out: dict[int, str] = {}
    for slot, title in sorted(slots.items()):
        cat_name = f"{slot:02d} {title}"
        cat_id = cats.get(cat_name) or ima.create_folder(kb_id, cat_name, plat_id)
        cats[cat_name] = cat_id
        subs = ima.list_folders(kb_id, cat_id)
        out[slot] = subs.get(SUB_FOLDER) or ima.create_folder(kb_id, SUB_FOLDER, cat_id)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="图文卡片生成与投递")
    parser.add_argument("--apply", action="store_true", help="真投递（不加只出卡片与清单）")
    parser.add_argument("--confirm-upload", action="store_true",
                        help="确认本地卡片已人工检查过。与 --apply 同时给才会真投递")
    parser.add_argument("--limit", type=int, default=0, help="本次最多投多少张卡")
    args = parser.parse_args()

    kb_id = resolve_kb_id()
    plan = build_cards()
    print(f"生成卡片 {len(plan)} 张 → {CARD_DIR}")
    if not plan:
        return 0

    state = load_state()
    pending = [c for c in plan if c["uid"] not in state["cards"]]
    print(f"待投递 {len(pending)} 张（已投 {len(state['cards'])} 张）")

    manifest = ROOT / "config" / "state" / "ima_cards_manifest.md"
    lines = ["# 图文卡片投递清单（待确认）", "",
             f"共 {len(plan)} 张卡片，待投递 {len(pending)} 张。", "",
             "每张卡片 = 一条图文收藏，含标题、作者、来源、元信息表、"
             "逐图 OCR 全文与内嵌原图（ima 会自动把图存进自己的库并做 OCR）。", "",
             "---", ""]
    for c in plan:
        mark = "✓ 已投" if c["uid"] in state["cards"] else "· 待投"
        lines.append(f"- [{mark}] {c['slot']:02d} {c['cat']} / {c['title']}"
                     f"（{c['images']} 张图）")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("\n".join(lines), encoding="utf-8")
    print(f"清单：{manifest}")

    if not args.apply:
        print("未指定 --apply，只生成本地卡片不投递。")
        print("确认后执行：python scripts/build_image_cards.py --apply --confirm-upload")
        return 0

    # 投递闸门：--apply 只是意图，还得确认「本地卡片已人工检查过」。
    if not require_confirm("build_image_cards.py", args.apply, args.confirm_upload):
        return 3

    slots = {c["slot"]: c["cat"] for c in plan}
    folders = ensure_tree(kb_id, slots)
    done = failed = 0
    for c in pending:
        folder_id = folders.get(c["slot"])
        if not folder_id:
            continue
        try:
            media_id = ima.upload_markdown(
                kb_id, c["path"], folder_id=folder_id, title=c["title"], dedupe=False
            )
        except ima.ImaError as exc:
            failed += 1
            print(f"  ✗ {c['title'][:40]} → {exc}")
            continue
        if not media_id:
            failed += 1
            print(f"  ✗ {c['title'][:40]} → 未返回 media_id")
            continue
        state["cards"][c["uid"]] = {
            "media_id": media_id, "title": c["title"],
            "folder": f"{c['slot']:02d} {c['cat']}/{SUB_FOLDER}",
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        save_state(state)
        done += 1
        print(f"  ✓ [{c['slot']:02d} {c['cat']}] {c['title'][:50]}")
        if args.limit and done >= args.limit:
            print(f"\n到达 --limit {args.limit}，停止。")
            return 0
    print(f"\n完成：成功 {done}，失败 {failed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
