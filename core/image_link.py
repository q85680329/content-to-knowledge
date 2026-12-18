#!/usr/bin/env python
"""图片直链的有效期判定（Q101）。

**为什么要有这个模块**：卷内嵌的图片全部是抖音 CDN 直链，形如

    https://p3-pc-sign.douyinpic.com/...~tplv-dy-aweme-images-v2:3000:3000:q75.webp
        ?lk3s=138a59ce&x-expires=1798898400&x-signature=...

`x-expires` 是**签名有效期**，到期后这条 URL 直接失效（403/404），
图片变成破图。2026-12-06 全量统计：713 张里有 456 张的 `x-expires`
落在 2027-01-02——**同一天集体失效**。

更麻烦的是：`items.image_urls` 存的是入库时抓到的**那一刻**的签名链接，
之后每次 `build_kb` 重建卷只是把它原样再抄一遍。也就是说 URL 过期后
重建不会自愈，只会把同一个死链接复制进新卷。

所以这里只做两件不产生副作用的事：
1. 判定某条 URL 是否已过期（或即将过期）；
2. 找到它的本地副本（`media/douyin/<native_id>/NN.jpg`）。

真正的降级/改写交给调用方：`build_kb` 把过期图改成可读的文字说明，
`build_preview` 优先用本地副本（本地预览不受 CDN 影响）。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE_ROOT = ROOT / "media" / "douyin"

# 抖音图床的签名参数。也有不带 x-expires 的（tplv-dy-cropcenter 这类
# 处理规格），那种视为长期链接，不做判定。
_EXPIRES_RE = re.compile(r"[?&]x-expires=(\d+)")

# 本地副本的命名：一位数序号补零到两位（01.jpg、02.jpg……），与
# items.image_urls 的数组顺序一一对应。这个规则由下载脚本固定，
# 改动必须两边同时改，否则「第 N 张图」会对到错的本地文件。
_LOCAL_NAME_RE = re.compile(r"^(\d{2})\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


def expires_at(url: str) -> datetime | None:
    """解析 URL 的签名过期时间；没有该参数（长期链接）返回 None。"""
    match = _EXPIRES_RE.search(url or "")
    if not match:
        return None
    try:
        return datetime.fromtimestamp(int(match.group(1)))
    except (ValueError, OSError, OverflowError):
        return None


def is_stale(url: str, *, now: datetime | None = None, warn_days: int = 0) -> bool:
    """链接是否已失效（或在 warn_days 天内即将失效）。

    warn_days=0 表示只判「已经过期」。没有 x-expires 的 URL 一律不算过期
    —— 宁可把它当长期链接显示一次，也不要误删可用的图。
    """
    deadline = expires_at(url)
    if deadline is None:
        return False
    now = now or datetime.now()
    return (deadline - now).total_seconds() <= warn_days * 86400


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=过期图旧文案；真相源 is_stale()+build_kb 渲染
def expiry_label(url: str) -> str:
    """给卷里的文字说明用：`2027-01-02`，无过期参数返回空串。"""
    deadline = expires_at(url)
    return f"{deadline:%Y-%m-%d}" if deadline else ""


def local_copy(native_id: str, index: int) -> Path | None:
    """第 index 张（从 1 开始）图在本地磁盘的副本路径；不存在返回 None。

    只在 `media/douyin/<native_id>/` 里找两位数字命名的图片，避免把
    封面、截图等其它文件误当原图。
    """
    if not native_id:
        return None
    folder = IMAGE_ROOT / str(native_id)
    if not folder.is_dir():
        return None
    wanted = f"{int(index):02d}"
    try:
        for path in folder.iterdir():
            match = _LOCAL_NAME_RE.match(path.name)
            if match and match.group(1) == wanted:
                return path if path.is_file() else None
    except OSError:
        return None
    return None


def local_count(native_id: str) -> int:
    """本地已存档的图片张数（用于审计：DB 说 N 张、本地只有 M 张）。"""
    if not native_id:
        return 0
    folder = IMAGE_ROOT / str(native_id)
    if not folder.is_dir():
        return 0
    try:
        return sum(1 for p in folder.iterdir()
                   if p.is_file() and _LOCAL_NAME_RE.match(p.name))
    except OSError:
        return 0


def relative_for_preview(path: Path) -> str:
    """本地预览页里的相对路径（相对 docs/kb-preview/index.html）。

    ROOT/media/... → ../../media/...
    """
    try:
        rel = path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        return path.as_posix()
    return "../../" + rel.as_posix()


def local_display_path(native_id: str, index: int) -> str:
    """卷里写给人看的本地存档位置（相对项目根）。

    卷是给 ima 读者看的，相对路径点不开，所以只写「东西在哪」，
    不写成可点击链接——写链接会让人以为点得开。
    """
    return f"media/douyin/{native_id}/{int(index):02d}.jpg"


def url_to_local(db_path: Path | None = None) -> dict[str, Path]:
    """image_url → 本地副本路径（只含原图，封面不在内）。

    **唯一口径**：审计脚本与预览页都用这一个函数，避免「审计说有副本、
    预览却按 URL 走」这种两套口径。没有本地副本的 URL 不出现在结果里。
    """
    import json
    import sqlite3

    db_path = db_path or (ROOT / "config" / "state" / "catalog.sqlite3")
    mapping: dict[str, Path] = {}
    if not db_path.exists():
        return mapping
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        for native_id, urls in conn.execute(
            "select native_id, image_urls from items "
            "where image_urls is not null and image_urls != ''"
        ):
            if not native_id:
                continue
            try:
                arr = json.loads(urls)
            except (TypeError, ValueError):
                continue
            if not isinstance(arr, list):
                continue
            for index, url in enumerate(arr, 1):
                if not isinstance(url, str) or not url.startswith("http"):
                    continue
                if url in mapping:
                    continue
                local = local_copy(native_id, index)
                if local is not None:
                    mapping[url] = local
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return mapping
