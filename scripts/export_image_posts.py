#!/usr/bin/env python
"""把图文收藏（无视频）导出成本地图片卡片。

背景：
  43 条收藏是图文帖（transcript_status='skipped_no_video'），
  采集时只留了标题和 image_urls，图片从没下载过，OCR 跑过但没落进 md。

做法：
  - 下载 image_urls 到 media/images/<native_id>/NN.jpg（webp 统一转 jpeg）
  - 按 OCR 里的 [图 NN.jpg] 标记，把识别文字分给对应那张图
  - 渲染成 md：一图 + 一段识别文字，可本地阅读/检索

安全：
  只读数据库，只写 media/images 与输出文件；不改 catalog，不动笔记与转录。

用法：
  python scripts/export_image_posts.py --native-id 7190887234038418692 --out output/sample-image-note.md
  python scripts/export_image_posts.py --all --limit 43
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"
IMG_DIR = ROOT / "media" / "images"

TAG_RE = re.compile(r"#\S+")
NOISE = ("版本过低，升级后可展示全部信息", "版本过低,升级后可展示全部信息")
OCR_SPLIT = re.compile(r"\[图\s*(\d+)\.([A-Za-z]+)\]")


def clean_title(raw: str) -> str:
    text = TAG_RE.sub("", raw or "")
    for noise in NOISE:
        text = text.replace(noise, "")
    text = re.sub(r"\s+", " ", text).strip(" ｜|·-")
    return text or "（无标题）"


def split_ocr(ocr: str) -> dict[int, str]:
    """把 OCR 全文按 [图 NN.jpg] 切成 {序号: 文字}。"""
    parts = OCR_SPLIT.split(ocr or "")
    blocks: dict[int, str] = {}
    # split 结果形如 ['前言', '01', 'jpg', '文字1', '02', 'jpg', '文字2', ...]
    for i in range(1, len(parts) - 2, 3):
        try:
            index = int(parts[i])
        except ValueError:
            continue
        blocks[index] = parts[i + 2].strip()
    return blocks


def download(url: str, dest: Path) -> bool:
    if dest.exists() and dest.stat().st_size > 2048:
        return True
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Referer": "https://www.douyin.com/",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
        if len(data) < 1024:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        # webp/png 统一落成 jpg，避免渲染器挑格式
        try:
            from io import BytesIO
            from PIL import Image
            img = Image.open(BytesIO(data)).convert("RGB")
            img.save(dest, format="JPEG", quality=88)
        except Exception:
            dest.write_bytes(data)
        return True
    except Exception:
        return False


def render(native_id: str, out_dir_rel: str) -> str:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "select native_id,title,author,source_url,observed_at,image_urls,ocr_text "
        "from items where native_id=? limit 1",
        (native_id,),
    ).fetchone()
    conn.close()
    if row is None:
        raise SystemExit(f"未找到 {native_id}")

    try:
        urls = json.loads(row["image_urls"] or "[]")
    except json.JSONDecodeError:
        urls = []
    ocr = split_ocr(row["ocr_text"] or "")

    folder = IMG_DIR / native_id
    saved: list[tuple[int, Path]] = []
    for index, url in enumerate(urls, 1):
        dest = folder / f"{index:02d}.jpg"
        if download(url, dest):
            saved.append((index, dest))

    title = clean_title(row["title"])
    out: list[str] = []
    out.append("---")
    out.append(f'native_id: "{native_id}"')
    out.append(f'title: "{title}"')
    out.append(f'author: "{row["author"] or ""}"')
    out.append(f'observed_at: "{row["observed_at"] or ""}"')
    out.append(f'image_count: {len(urls)}')
    out.append('media_kind: "image"')
    out.append("---")
    out.append("")
    out.append(f"# {title}")
    out.append("")
    out.append(f"{len(urls)} 张图 · 来源：{row['author'] or '未知'}"
               + (f" · 收藏于 {str(row['observed_at'])[:10]}" if row["observed_at"] else ""))
    out.append("")

    for index, path in saved:
        rel = f"../media/images/{native_id}/{path.name}"
        out.append(f"## 第 {index} 张")
        out.append("")
        out.append(f"![图 {index:02d}]({rel})")
        out.append("")
        text = ocr.get(index, "").strip()
        if text:
            for line in text.splitlines():
                line = line.strip()
                if line:
                    out.append(f"> {line}")
            out.append("")

    if row["ocr_text"] and not ocr:
        out.append("## 图上文字（未分图）")
        out.append("")
        for line in str(row["ocr_text"]).splitlines()[:20]:
            if line.strip():
                out.append(f"> {line.strip()}")
        out.append("")

    if row["source_url"]:
        out.append(f"[原帖]({row['source_url']})")
        out.append("")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--native-id", default="")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    if args.native_id:
        text = render(args.native_id, "")
        if args.out:
            path = Path(args.out)
            if not path.is_absolute():
                path = ROOT / path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"已写入 {path}（{len(text)} 字）")
        else:
            print(text)
        return 0

    if not args.all:
        parser.error("需要 --native-id 或 --all")

    conn = sqlite3.connect(DB)
    rows = conn.execute(
        "select native_id from items where transcript_status='skipped_no_video' "
        "order by observed_at desc"
    ).fetchall()
    conn.close()
    ids = [r[0] for r in rows]
    if args.limit:
        ids = ids[: args.limit]
    ok = 0
    for nid in ids:
        try:
            text = render(nid, "")
            dest = ROOT / "douyin-kb" / f"image-{nid}.md"
            dest.write_text(text, encoding="utf-8")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"{nid} 失败: {type(exc).__name__} {exc}")
    print(f"完成 {ok}/{len(ids)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
