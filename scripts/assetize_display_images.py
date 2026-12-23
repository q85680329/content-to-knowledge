#!/usr/bin/env python
"""抖音 asset/keep 图片资产化（方案①）：视觉语义分类 + 资产卡，不改四态。

口径（单一来源）：
  - 输入：items WHERE decision_layer='asset' AND decision_status='keep' AND media_kind='image'
  - 视觉判类：qwen3.5:9b vision，输出 wallpaper / avatar / display 三态
  - 标题/OCR 规则纠偏：带教程、攻略、海报、商品等知识/展示信号的图不进壁纸
  - 落点：99-附件/手机壁纸 | 头像 | 展示图集 的资产卡 md（type: asset）
  - 封面复用 99-附件/图片存档 已存档原图，不复制图片、不写生产库、不投 ima

用法：
  python scripts/assetize_display_images.py --classify [--limit N]   # 视觉分类 → 缓存 JSON
  python scripts/assetize_display_images.py --reclassify             # 规则纠偏 → 缓存留痕
  python scripts/assetize_display_images.py --dry-run                # 只读看落点清单
  python scripts/assetize_display_images.py --apply [--force]        # 生成/覆盖资产卡（幂等）
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import sys
import urllib.request
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media" / "douyin"
CACHE = ROOT / "config" / "state" / "display_asset_classification.json"
VAULT = Path(r"F:/Obsidian仓库")
IMAGES = VAULT / "99-附件" / "图片存档"
DEST = {
    "wallpaper": VAULT / "99-附件" / "手机壁纸",
    "avatar": VAULT / "99-附件" / "头像",
    "display": VAULT / "99-附件" / "展示图集",
}
LABEL = {"wallpaper": "手机壁纸", "avatar": "头像", "display": "展示图集"}
HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"

# R305 修订：视觉模型只看画面会把带文字的教程/海报误判为壁纸。
# 标题或画面主体命中知识/展示信号时，一律降为 display（不改四态、不写生产库）。
TITLE_HINT_RE = re.compile(
    r"教程|攻略|食谱|咒语|PPT|设计大师|完全搞懂|怎么做|如何|配方|教学|技巧|"
    r"RELEASE|蒸馏|审美铁律|联名|书籍|测评|插件", re.I)
SUBJECT_HINT_RE = re.compile(
    r"海报|攻略|教程|商品|外设|键盘|鼠标|书籍|字体设计|食谱|PPT", re.I)


def apply_rule_override(result: dict, title: str, ocr: str = "") -> dict:
    """仅对视觉判为壁纸/头像的加规则复核；命中知识/展示词则降为 display。"""
    out = dict(result)
    if out.get("asset_type") == "display":
        return out
    hit = TITLE_HINT_RE.search(title or "") or SUBJECT_HINT_RE.search(out.get("subject", ""))
    if hit:
        out["asset_type"] = "display"
        out["reclassified_by"] = f"规则纠偏:{hit.group(0)}"
        out["visual_asset_type"] = result.get("asset_type")
    return out

PROMPT = """判断这组抖音图文图片属于哪一类资产，只输出一个 JSON 对象，不要解释：
{"asset_type": "wallpaper|avatar|display", "subject": "不超过20字的主体描述"}
判据：
- wallpaper：适合当手机/电脑壁纸的纯视觉画面（风景、氛围、球衣海报、艺术插画、文字少且无商品售卖信息）
- avatar：明确的人像头像、卡通头像或图标
- display：穿搭、商品展示、手办模型、外设、书籍、摄影作品集等展示型图集
若拿不准，选 display。"""


def ext_of(url: str) -> str:
    s = url.split("?", 1)[0].lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        if s.endswith(ext):
            return ext
    return ".jpg"


def local_of(url: str) -> str:
    return f"img_{hashlib.md5(url.encode()).hexdigest()[:12]}{ext_of(url)}"


def load_image(path: Path) -> bytes:
    """与 generate_image_captions.py 同源：统一转真 JPEG + 限边 1024。"""
    from PIL import Image

    image = Image.open(path).convert("RGB")
    if max(image.size) > 1024:
        ratio = 1024 / max(image.size)
        image = image.resize((int(image.width * ratio), int(image.height * ratio)))
    buf = BytesIO()
    image.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def find_images(row: sqlite3.Row) -> list[Path]:
    """优先用 vault 已存档图（image_urls 顺序），回退 media/douyin/<native_id>。"""
    out: list[Path] = []
    for url in json.loads(row["image_urls"] or "[]"):
        p = IMAGES / local_of(url)
        if p.exists():
            out.append(p)
    if not out and row["native_id"]:
        folder = MEDIA / row["native_id"]
        if folder.exists():
            out = sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.jpeg")) \
                + sorted(folder.glob("*.png"))
    return out


def classify(images: list[Path]) -> dict:
    payload = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": PROMPT,
            "images": [base64.b64encode(load_image(p)).decode() for p in images[:3]],
        }],
        "stream": False,
        "think": False,
        "options": {"temperature": 0.1, "num_predict": 80, "num_ctx": 4096},
    }
    req = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = ((data.get("message") or {}).get("content", "") or "").strip()
    m = re.search(r"\{[^{}]*\}", text, re.S)
    if not m:
        raise ValueError(f"非 JSON 输出：{text[:80]}")
    obj = json.loads(m.group(0))
    kind = str(obj.get("asset_type", "")).strip()
    if kind not in DEST:
        raise ValueError(f"非法 asset_type：{kind}")
    return {"asset_type": kind, "subject": str(obj.get("subject", "")).strip()[:40]}


def select_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT uid, native_id, title, image_urls, ocr_text, observed_at, first_seen "
        "FROM items WHERE decision_layer='asset' AND decision_status='keep' "
        "AND media_kind='image' ORDER BY observed_at DESC"
    ).fetchall()


def card_content(row: sqlite3.Row, result: dict, cover: Path) -> str:
    kind = result["asset_type"]
    subject = result["subject"] or (row["title"] or "展示图")[:40]
    # R305 修订：H1 用画面主体，不用原条目标题（避免「手机壁纸 · AI做PPT大结局」式图文错配）
    title = re.sub(r'[#*\[\]|`]', "", subject.strip())[:60]
    source_title = re.sub(r'[#*\[\]|`\n]', "", (row["title"] or "").strip())[:100]
    date = (row["observed_at"] or row["first_seen"] or "")[:10]
    uid = row["uid"]
    # cover 统一指向 vault 99-附件/图片存档 已存档原图；若来自 media 回退则不写死链接
    link = f"[[99-附件/图片存档/{cover.name}]]" if cover.parent == IMAGES else ""
    cover_line = f"cover: \"{link}\"\n" if link else ""
    embed = f"!{link}\n\n" if link else ""
    return (
        "---\n"
        "type: asset\n"
        f"asset_type: {kind}\n"
        + cover_line +
        f"uid: {uid}\n"
        "source: 抖音收藏\n"
        f"created: {date}\n"
        f"tags: [asset/{kind}, {LABEL[kind]}]\n"
        "---\n\n"
        f"# {LABEL[kind]} · {title}\n\n"
        + embed +
        f"画面：{subject}\n\n"
        + (f"来源标题：{source_title}\n\n" if source_title else "")
        + f"原条目：`{uid}`\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--classify", action="store_true", help="视觉分类并写缓存")
    ap.add_argument("--reclassify", action="store_true", help="规则纠偏并写缓存")
    ap.add_argument("--dry-run", action="store_true", help="只读输出落点清单")
    ap.add_argument("--apply", action="store_true", help="生成资产卡（幂等）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在资产卡并清理旧分类残留")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not (args.classify or args.reclassify or args.dry_run or args.apply):
        ap.error("需指定 --classify / --reclassify / --dry-run / --apply 之一")

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = select_rows(conn)
    if args.limit:
        rows = rows[: args.limit]
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}

    if args.classify:
        todo = [r for r in rows if r["uid"] not in cache]
        print(f"待视觉分类：{len(todo)} / {len(rows)} 条")
        ok = fail = 0
        for i, r in enumerate(todo, 1):
            imgs = find_images(r)
            if not imgs:
                cache[r["uid"]] = {"asset_type": "display", "subject": "无本地图", "error": "no_image"}
                fail += 1
                continue
            try:
                cache[r["uid"]] = classify(imgs)
                ok += 1
                print(f"  ✓ [{i}/{len(todo)}] {cache[r['uid']]['asset_type']:9s} "
                      f"{cache[r['uid']]['subject'][:24]} | {(r['title'] or '')[:30]}")
            except Exception as exc:
                cache[r["uid"]] = {"asset_type": "display", "subject": "分类失败",
                                   "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
                fail += 1
                print(f"  ✗ [{i}/{len(todo)}] {(r['title'] or '')[:30]} → {exc}")
            if i % 10 == 0:
                CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"分类完成：成功 {ok}，失败/无图 {fail}，缓存 {len(cache)} 条")
        return 0 if not fail else 1

    if args.reclassify:
        changed = 0
        for r in rows:
            cur = cache.get(r["uid"])
            if not cur:
                continue
            new = apply_rule_override(cur, r["title"] or "", r["ocr_text"] or "")
            if new != cur:
                cache[r["uid"]] = new
                changed += 1
                print(f"  纠偏 {r['uid']}: {cur['asset_type']} -> {new['asset_type']} "
                      f"({new.get('reclassified_by')}) | {(r['title'] or '')[:40]}")
        CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"规则纠偏完成：{changed} 条，缓存 {len(cache)} 条")
        return 0

    missing = [r["uid"] for r in rows if r["uid"] not in cache]
    if missing:
        print(f"⚠ 未分类 {len(missing)} 条，请先运行 --classify")
    counts = {"wallpaper": 0, "avatar": 0, "display": 0}
    created = 0
    expected: dict[str, set[str]] = {k: set() for k in DEST}
    for r in rows:
        res = cache.get(r["uid"])
        if not res:
            continue
        kind = res["asset_type"]
        counts[kind] += 1
        imgs = find_images(r)
        cover = imgs[0] if imgs else None
        name = f"{r['native_id'] or r['uid'].split(':')[-1]}.md"
        expected[kind].add(name)
        target = DEST[kind] / name
        exists = target.exists()
        if args.dry_run:
            print(f"  {kind:9s} | {'已存在' if exists else '将新建'} | {name} | "
                  f"{res.get('subject', '')[:24]} | {(r['title'] or '')[:30]}")
        elif args.apply and cover and (args.force or not exists):
            DEST[kind].mkdir(parents=True, exist_ok=True)
            target.write_text(card_content(r, res, cover), encoding="utf-8")
            created += 1
    removed = 0
    if args.apply and args.force:
        # 仅清理由本脚本生成的抖音资产卡（含 uid: douyin:），保留 Obsync 独立资产卡与图片
        for kind, d in DEST.items():
            for p in d.glob("*.md"):
                if p.name in expected[kind]:
                    continue
                t = p.read_text(encoding="utf-8", errors="replace")
                if "uid: douyin:" in t:
                    p.unlink()
                    removed += 1
    print(f"分布：{counts}｜总 {sum(counts.values())} 条"
          + (f"｜写入资产卡 {created} 份" if args.apply else "")
          + (f"｜清理旧分类残留 {removed} 份" if removed else ""))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
