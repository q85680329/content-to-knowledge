#!/usr/bin/env python
"""从抖音收藏列表重抓图片地址，只补图地址字段，不改内容哈希/笔记/转录。

为什么需要它：
  老版本采集器不抓 image_urls，库里 3335 条全部为空。新采集器能抓了，
  但普通 sync 会把带新字段的条目判成「内容漂移」直接跳过（image_urls 不在
  METADATA_FIELDS 白名单里），图地址补不进来。
  本脚本直接调采集器拿原始数据，绕开 sync 的漂移判定，只 UPDATE 图地址列。

安全约束：
  - 只更新 image_urls / media_kind / aweme_type 痕迹，不碰 content_sha256、
    title、note_path、transcript_*，所以不会触发重转录、不会让账本漂移。
  - 只补「库里已有且当前 image_urls 为空」的条目，不覆盖已有地址。
  - 浏览器 profile 有排他锁：转录在跑时必须等，否则两边抢同一个 profile。

用法
----
  python scripts/backfill_image_urls.py --dry-run          # 只抓不写，看能补多少
  python scripts/backfill_image_urls.py --max-items 3500   # 真补
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
PKG = ROOT / "douyin-favorites-to-knowledge" / "src"
LOG = ROOT / "logs" / "backfill-images.log"


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def transcriber_busy() -> bool:
    """转录或采集在跑 = 浏览器/显存都别碰。

    原实现用 wmic，本环境 wmic 无输出导致检测永不生效；
    改用 PowerShell Get-CimInstance。
    """
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\").CommandLine"],
            capture_output=True, text=True, timeout=30,
        ).stdout or ""
    except Exception:
        return False
    return any(k in out for k in ("transcribe_batch", "refresh_play_urls", "backfill_image_urls"))


def wait_for_idle(max_wait_minutes: int) -> bool:
    deadline = time.time() + max_wait_minutes * 60
    first = True
    while transcriber_busy():
        if time.time() > deadline:
            return False
        if first:
            log("转录/采集中，等待浏览器空闲…")
            first = False
        time.sleep(20)
    return True


def download_covers(limit: int = 4000) -> None:
    """把 cover_url 落盘到 media/covers/<native_id>.jpg。

    抖音 CDN 的图片 URL 带签名、会过期，所以补完地址后要立刻下载。
    6 并发，失败条目保留 URL 不重试（下次抓取会拿新签名）。
    """
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    out_dir = ROOT / "media" / "covers"
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    rows = conn.execute(
        "select native_id, cover_url from items "
        "where cover_url != '' limit ?",
        (limit,),
    ).fetchall()
    conn.close()

    jobs = []
    for nid, url in rows:
        dest = out_dir / f"{nid}.jpg"
        if dest.exists() or not url:
            continue
        jobs.append((nid, url, dest))
    log(f"待下载封面 {len(jobs)} 张（已有 {len(rows) - len(jobs)} 张在盘）")

    ok = fail = 0

    def fetch(job):
        nid, url, dest = job
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://www.douyin.com/",
        })
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            if len(data) < 1024:
                raise ValueError(f"响应过小 {len(data)}B")
            dest.write_bytes(data)
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"  封面失败 {nid}: {type(exc).__name__}")
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        for done in pool.map(fetch, jobs):
            ok += 1 if done else 0
            fail += 0 if done else 1
            if (ok + fail) % 200 == 0:
                log(f"  封面进度 {ok + fail}/{len(jobs)}（成功 {ok}，失败 {fail}）")
    log(f"封面下载完成：成功 {ok}，失败 {fail}")


def main() -> int:
    parser = argparse.ArgumentParser(description="补图地址（不碰内容哈希）")
    parser.add_argument("--dry-run", action="store_true", help="只抓不写")
    parser.add_argument("--max-items", type=int, default=3500)
    parser.add_argument("--max-wait-minutes", type=int, default=40)
    parser.add_argument("--source", choices=("collection", "like"), default="collection")
    parser.add_argument("--download-covers", action="store_true",
                        help="补完地址后把封面图下载到 media/covers/（趁 CDN 签名有效）")
    args = parser.parse_args()

    if not wait_for_idle(args.max_wait_minutes):
        log("等待超时：转录/采集仍在跑，本轮放弃（下轮再试）")
        return 1

    sys.path.insert(0, str(PKG))
    from douyin_favorites_knowledge.browser_collector import collect_browser_favorites  # noqa: E402

    log(f"开始抓取 {args.source} 列表（最多 {args.max_items} 条）…")
    raw = collect_browser_favorites(
        max_items=args.max_items, interactive_login=False, headed=False, source=args.source,
    )
    log(f"抓到 {len(raw)} 条原始记录")

    # native_id -> (image_urls, is_image, cover_url)
    incoming: dict[str, tuple[list[str], bool, str]] = {}
    for item in raw:
        nid = str(item.get("aweme_id") or "").strip()
        if not nid:
            continue
        urls = [str(u).strip() for u in (item.get("image_urls") or []) if str(u).strip()]
        cover = str(item.get("cover_url") or "").strip()
        try:
            aweme_type = int(item.get("aweme_type") or 0)
        except (TypeError, ValueError):
            aweme_type = 0
        image_count = int(item.get("image_count") or 0)
        is_image = bool(urls) or aweme_type in (2, 68, 201) or image_count > 0
        incoming[nid] = (urls, is_image, cover)

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    # 只处理库里已有、且当前没图地址的条目
    rows = conn.execute(
        "select uid, native_id, media_kind from items where image_urls='' or image_urls is null"
    ).fetchall()

    would_fill = 0
    image_posts = 0
    cover_fills = 0
    updates: list[tuple[str, str, str, str]] = []
    for row in rows:
        nid = row["native_id"]
        if nid not in incoming:
            continue
        urls, is_image, cover = incoming[nid]
        if not urls and not cover:
            continue
        if urls:
            would_fill += 1
            if is_image:
                image_posts += 1
        if cover:
            cover_fills += 1
        updates.append((json.dumps(urls[:6], ensure_ascii=False),
                        "image" if is_image else (row["media_kind"] or "video"),
                        cover, row["uid"]))

    log(f"库中缺图地址 {len(rows)} 条，本次可补图 {would_fill} 条（图文 {image_posts}）、补封面 {cover_fills} 条")
    if args.dry_run:
        for urls, kind, cover, uid in updates[:5]:
            log(f"  [试算] {kind}: {urls[:80]} cover={cover[:60]}")
        conn.close()
        return 0

    conn.executemany(
        "update items set image_urls=?, media_kind=?, cover_url=? where uid=?", updates
    )
    conn.commit()
    conn.close()
    log(f"已补 {len(updates)} 条（未改内容哈希/笔记/转录）")

    if args.download_covers:
        download_covers()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
