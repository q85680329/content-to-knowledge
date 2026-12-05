#!/usr/bin/env python
"""图文条目：下载原图 → RapidOCR 提字 → ocr_text 入库。

对应 B2（图片落盘 + OCR）。三件事分开，各自可失败：
1. 落盘 media/douyin/<native_id>/01.jpg —— 解决"丢不丢"
2. RapidOCR 离线提字写入 items.ocr_text —— 解决"搜不搜得到"
3. ocr_text 为空且图上有字无法确认时，条目仍入库（标题级可用）

用法
----
  python scripts/download_albums.py --dry-run          # 看有多少图文条目待处理
  python scripts/download_albums.py --limit 5          # 先处理 5 条
  python scripts/download_albums.py --native-id <id> --refresh
      # 历史条目没存图片地址时，用浏览器登录态重新抓（需要 douyin 登录态，且
      # 不能与流水线的下载阶段并发，Playwright profile 有排他锁）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
MAX_IMAGES = 6           # 采集器只存前 3 张，原图阶段放宽到 6，够覆盖多数图集
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

_ocr = None


def get_ocr():
    """懒加载：模型初始化 3 秒，只有真有图要处理时才付出这个成本。"""
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    return _ocr


def download_image(url: str, dest: Path) -> int:
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": UA, "Referer": "https://www.douyin.com/"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read()
        if len(data) < 5000:  # 小于 5KB 多半是风控页或占位图
            return 0
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return len(data)
    except Exception:  # noqa: BLE001
        return 0


def ocr_image(path: Path) -> str:
    try:
        result, _ = get_ocr()(str(path))
    except Exception as exc:  # noqa: BLE001
        print(f"      OCR 失败 {type(exc).__name__}: {str(exc)[:60]}")
        return ""
    lines = [str(item[1]).strip() for item in (result or []) if len(item) > 1]
    return "\n".join(line for line in lines if line)


def parse_urls(raw: str) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return [str(u) for u in value if str(u).strip()] if isinstance(value, list) else []
    except ValueError:
        return [line.strip() for line in raw.split("\n") if line.strip()]


def process_one(conn: sqlite3.Connection, row: dict, dry_run: bool) -> tuple[bool, str]:
    """返回 (成功与否, 备注)。成功 = 至少一张图落盘（OCR 可为空）。"""
    native_id = row["native_id"]
    album_dir = MEDIA / "douyin" / native_id
    urls = parse_urls(row["image_urls"])
    if not urls:
        return False, "无图片地址（历史条目需 --refresh 重抓）"

    if dry_run:
        return True, f"{len(urls)} 张图待下载"

    saved = []
    for index, url in enumerate(urls[:MAX_IMAGES], 1):
        dest = album_dir / f"{index:02d}.jpg"
        if dest.exists() and dest.stat().st_size > 5000:
            saved.append(dest)
            continue
        if download_image(url, dest):
            saved.append(dest)

    texts = []
    for image in saved:
        text = ocr_image(image)
        if text:
            texts.append(f"[图 {image.name}]\n{text}")
    ocr_text = "\n\n".join(texts)

    if not saved:
        conn.execute(
            "update items set image_ocr_status='failed' where uid = ?", (row["uid"],)
        )
        return False, "图片全部下载失败（地址失效/风控）"
    conn.execute(
        "update items set ocr_text = ?, media_kind = 'image', image_ocr_status='done' where uid = ?",
        (ocr_text, row["uid"]),
    )
    note = f"{len(saved)} 张图落盘，OCR {len(ocr_text)} 字"
    return True, note


def load_pending(conn: sqlite3.Connection, limit: int) -> list[dict]:
    sql = """
        select uid, native_id, image_urls, ocr_text, title from items
        where media_kind = 'image'
          and image_urls != '' and image_urls is not null
          and (image_ocr_status = '' or image_ocr_status is null)
        order by observed_at desc
    """
    rows = [dict(r) for r in conn.execute(sql)]
    return rows[:limit] if limit else rows


def main() -> int:
    parser = argparse.ArgumentParser(description="图文条目下载原图 + OCR")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--native-id", default="", help="只处理指定条目")
    parser.add_argument("--refresh", action="store_true",
                        help="用浏览器登录态重抓图片地址（勿与流水线下载阶段并发）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    if args.native_id:
        row = conn.execute(
            "select uid, native_id, image_urls, ocr_text, title from items where native_id = ?",
            (args.native_id,),
        ).fetchone()
        if not row:
            print("没找到该条目")
            return 1
        pending = [dict(row)]
    else:
        pending = load_pending(conn, args.limit)

    no_url = conn.execute(
        "select count(*) from items where media_kind = 'image' and (image_urls = '' or image_urls is null)"
    ).fetchone()[0]
    print(f"图文条目待处理 {len(pending)} 条；另有 {no_url} 条图文无图片地址（历史条目，需 --refresh）")

    if args.dry_run or not pending:
        return 0

    if args.refresh:
        # 浏览器重抓是异步 + 需要登录态，独立路径，避免把同步逻辑混进来。
        # 实现推迟到真有历史图文条目需要抢救时（当前库里 0 条命中）。
        print("刷新模式需要 Playwright 登录态，请先运行 douyin.cmd login；"
              "当前库里没有已存地址的图文条目，跳过")
        return 0

    ok = fail = 0
    started = time.time()
    for index, row in enumerate(pending, 1):
        success, note = process_one(conn, row, dry_run=False)
        conn.commit()
        mark = "✓" if success else "✗"
        ok += success
        fail += not success
        title = (row["title"] or "")[:36]
        print(f"{mark} [{index}/{len(pending)}] {row['native_id']}  {note}  {title}")
    conn.close()
    print(f"\n完成：成功 {ok}，失败 {fail}，用时 {time.time() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
