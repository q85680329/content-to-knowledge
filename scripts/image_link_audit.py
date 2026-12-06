#!/usr/bin/env python
"""图片链接体检（只读）。

卷内嵌图全部是抖音 CDN 签名直链（带 x-expires），过期后变破图。本脚本
扫一遍 `ima-export/*.md` 里的图片引用，回答三个问题：

1. 一共有多少张、分布在几卷；
2. 有多少张已经过期 / 什么时候集中过期；
3. 每张图本地有没有副本（`media/douyin/<native_id>/NN.jpg`），
   没有副本的过期后就是**彻底找不回**。

不修改、不删除任何文件，只出报告。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import image_link  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

EXPORT = ROOT / "ima-export"
OUT_DIR = ROOT / "output"
DB = ROOT / "config" / "state" / "catalog.sqlite3"

_IMG_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
_CARD_RE = re.compile(r"^###\s+(.+)$", re.MULTILINE)


def local_map() -> tuple[dict[str, tuple[str, int]], set[str]]:
    """返回 (原图映射, 封面 URL 集合)。

    原图映射 image_url → (native_id, 序号)：用 DB 的 image_urls 数组顺序
    反查，这样「第 N 张」和本地 0N.jpg 的口径与下载脚本完全一致。

    封面（cover_url）**必须单独认出来**：它是 `tplv-dy-cropcenter:323:430`
    这类裁切规格，本来就不会落本地，混进「缺本地副本」里会把 259 张封面
    误报成「图片丢了」——口径错一次，结论就全错。
    """
    import json

    mapping: dict[str, tuple[str, int]] = {}
    covers: set[str] = set()
    if not DB.exists():
        return mapping, covers
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        for native_id, urls, cover in conn.execute(
            "select native_id, image_urls, cover_url from items"
        ):
            if cover and cover.startswith("http"):
                covers.add(cover)
            if not urls:
                continue
            try:
                arr = json.loads(urls)
            except (TypeError, ValueError):
                continue
            if not isinstance(arr, list):
                continue
            for index, url in enumerate(arr, 1):
                if isinstance(url, str) and url.startswith("http"):
                    mapping.setdefault(url, (native_id, index))
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return mapping, covers


def main() -> int:
    if not EXPORT.exists():
        print("没有 ima-export 目录，先跑 build_kb")
        return 1
    mapping, covers = local_map()
    now = datetime.now()
    per_volume: Counter[str] = Counter()
    day_buckets: Counter[str] = Counter()
    state: Counter[str] = Counter()
    missing_local: list[tuple[str, str, int]] = []
    stale: list[tuple[str, str, str]] = []
    n_cover = 0

    for md in sorted(EXPORT.glob("*.md")):
        text = md.read_text(encoding="utf-8")
        urls = _IMG_RE.findall(text)
        if not urls:
            continue
        per_volume[md.name] = len(urls)
        for url in urls:
            deadline = image_link.expires_at(url)
            native_id, index = mapping.get(url, ("", 0))
            is_cover = url in covers
            has_local = bool(native_id) and image_link.local_copy(native_id, index) is not None
            if deadline is None:
                state["长期链接（无 x-expires）"] += 1
                day_buckets["长期"] += 1
            else:
                days = (deadline - now).total_seconds() / 86400
                if days < 0:
                    state["已过期"] += 1
                    stale.append((md.name, url, f"{deadline:%Y-%m-%d}"))
                    day_buckets["已过期"] += 1
                elif days < 7:
                    state["7 天内过期"] += 1
                    day_buckets[f"{deadline:%Y-%m-%d}"] += 1
                elif days < 30:
                    state["8-30 天过期"] += 1
                    day_buckets[f"{deadline:%Y-%m-%d}"] += 1
                else:
                    state["30 天以上"] += 1
                    day_buckets[f"{deadline:%Y-%m-%d}"] += 1
            if is_cover:
                n_cover += 1
            elif not has_local:
                missing_local.append((md.name, url, index))

    total = sum(per_volume.values())
    lines = [
        "# 图片链接体检报告",
        "",
        f"- 生成时间：{now:%Y-%m-%d %H:%M}",
        f"- 卷内图片：**{total}** 张（原图 {total - n_cover} + 封面 {n_cover}），"
        f"分布在 **{len(per_volume)}** 卷",
        "- 封面指 `tplv-dy-cropcenter` 这类裁切规格，_本来就不落本地_；"
        "原图才会按 `media/douyin/<native_id>/NN.jpg` 存副本。",
        "",
        "## 有效期分布",
        "",
        "| 状态 | 张数 |",
        "|---|---:|",
    ]
    for key in ("已过期", "7 天内过期", "8-30 天过期", "30 天以上", "长期链接（无 x-expires）"):
        lines.append(f"| {key} | {state[key]} |")

    lines += ["", "## 集中过期日", "", "| 日期 | 张数 |", "|---|---:|"]
    for day, n in sorted(day_buckets.items()):
        if day == "长期":
            continue
        lines.append(f"| {day} | {n} |")

    lines += [
        "",
        f"## 原图本地副本",
        "",
        f"- 找不到本地副本的原图：**{len(missing_local)}** 张"
        f"（这些图一旦 URL 过期，内容就彻底丢失）",
    ]
    for name, url, index in missing_local[:10]:
        lines.append(f"  - {name} · 第 {index or '?'} 张 · {url[:90]}")
    if len(missing_local) > 10:
        lines.append(f"  - …… 其余 {len(missing_local) - 10} 张见明细")

    lines += [
        "",
        "## 卷分布（前 15）",
        "",
        "| 卷 | 图片数 |",
        "|---|---:|",
    ]
    for name, n in per_volume.most_common(15):
        lines.append(f"| {name} | {n} |")

    lines += [
        "",
        "## 处置建议",
        "",
        f"- 已过期 {state['已过期']} 张：`build_kb` 重建时会自动降级为文字说明，"
        "不会再把破图抄进新卷。",
        "- 集中过期日临近时（距今天 < 30 天），要么重新抓取收藏详情刷新签名 URL，",
        "  要么在重建前把本地副本上传成图片条目，否则 ima 里就是一片破图。",
        "- 本地预览页（docs/kb-preview）优先使用本地副本，**不受 CDN 过期影响**，",
        "  检查排版时可以放心看图。",
        "- 本报告只读，未修改任何卷文件或图片。",
    ]

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"image-link-audit-{now:%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 侧车 JSON：进度接口（/api/progress）和控制台 pill 直接读这个缓存，
    # 不在页面刷新时重扫 51 卷。
    future = sorted(d for d in day_buckets
                    if d != "长期" and d > f"{now:%Y-%m-%d}")
    summary = {
        "generated_at": now.isoformat(timespec="seconds"),
        "total": total,
        "volumes": len(per_volume),
        "covers": n_cover,
        "stale": state["已过期"],
        "within_7d": state["7 天内过期"],
        "within_30d": state["8-30 天过期"],
        "long_lived": state["30 天以上"],
        "missing_local": len(missing_local),
        "next_expiry": future[0] if future else "",
    }
    (ROOT / "config" / "state" / "image-audit-latest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"图片 {total} 张 / {len(per_volume)} 卷；"
          f"已过期 {state['已过期']}、7天内 {state['7 天内过期']}、"
          f"缺本地副本 {len(missing_local)}")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
