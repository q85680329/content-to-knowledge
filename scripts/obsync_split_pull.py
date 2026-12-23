#!/usr/bin/env python3
"""WeChat Obsync 分轨拉取：公众号文章 / 随笔速记 / 图片资产各走各的路。

为什么需要分流
--------------
Obsync 小程序把「随笔速记」和「公众号文章」都塞进同一个 /v2/sync/articles
云端队列；且随笔附带的图片会被当成 base64 文本塞进 markdown，直接落进
00-收件箱会产生 10 万+字符的垃圾 md，污染正文/摘要/分类。

落点（2026-12-23 用户拍板）
--------------------------
- 公众号文章  → 00-收件箱/（沿用插件原格式，由守护入库 + 图片归位 + 清收件箱）
- 随笔速记    → 01-随笔/YYYY-MM-DD - 标题.md（手写区，不进生产库、不投 ima）
- 图片资产    → 本体统一落 99-附件/图片存档/，资产卡落 99-附件/手机壁纸/ 或 头像/
                （按宽高比分流；与抖音通道落点一致；不进生产库、不 OCR、不投 ima）

安全：先全部落盘校验，再逐篇 ack；--dry-run 全程只读不写不 ack。
"""
from __future__ import annotations

import argparse
import base64
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")

import obsync_manual_pull as omp  # noqa: E402

VAULT = Path(r"F:\Obsidian仓库")
INBOX = VAULT / "00-收件箱"
JOURNAL = VAULT / "01-随笔"
ATTACH = VAULT / "99-附件"

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _decode_image(md: str) -> tuple[bytes, str] | None:
    """把 base64 文本还原成图片字节；不是纯图片则返回 None。"""
    s = md.strip()
    if not s or len(s) > 20_000_000:
        return None
    s = re.sub(r"^data:image/[^;]+;base64,", "", s)
    if not re.fullmatch(r"[A-Za-z0-9+/=\s]+", s):
        return None
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", s), validate=True)
    except (ValueError, base64.binascii.Error):
        return None
    if raw.startswith(_JPEG_MAGIC):
        return raw, "jpg"
    if raw.startswith(_PNG_MAGIC):
        return raw, "png"
    return None


def classify_article(art: dict) -> str:
    """返回 'asset' / 'fleeting' / 'article'。"""
    md = str(art.get("markdown") or "")
    if _decode_image(md):
        return "asset"
    url = str(art.get("sourceUrl") or "")
    if "/s/memo-" in url or art.get("type") == "note":
        return "fleeting"
    return "article"


def _date_of(art: dict) -> str:
    return (art.get("savedAt") or art.get("publishedAt") or "")[:10] or "2026-12-23"


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    idx = 2
    while True:
        cand = path.with_name(f"{stem} {idx}{suffix}")
        if not cand.exists():
            return cand
        idx += 1


def build_asset(art: dict) -> list[tuple[Path, str]]:
    """解码图片 + 生成资产卡（返回 [(路径, 内容)]）。"""
    from PIL import Image
    from io import BytesIO

    decoded = _decode_image(str(art.get("markdown") or ""))
    assert decoded is not None
    raw, ext = decoded
    im = Image.open(BytesIO(raw))
    w, h = im.size
    # 1:1 且中等尺寸判头像，其余竖版/横版判壁纸
    kind = "avatar" if (0.85 <= w / h <= 1.18 and max(w, h) <= 1200) else "wallpaper"
    sub = "头像" if kind == "avatar" else "手机壁纸"
    folder = ATTACH / sub
    folder.mkdir(parents=True, exist_ok=True)
    img_dir = ATTACH / "图片存档"
    img_dir.mkdir(parents=True, exist_ok=True)
    date = _date_of(art)
    label = re.sub(r"\.(jpg|jpeg|png|webp)$", "", omp.sanitize(art.get("title") or "image"), flags=re.I)
    stem = f"{'av' if kind == 'avatar' else 'wp'}-{date}-{label[:40]}"
    img_path = _unique(img_dir / f"{stem}.{ext}")
    card_path = _unique(folder / f"{stem}.md")
    title = (art.get("title") or img_path.stem).replace(".jpg", "").replace(".png", "")
    cn_type = "头像" if kind == "avatar" else "手机壁纸"
    card = (
        "---\n"
        f"type: asset\n"
        f"asset_type: {kind}\n"
        f"cover: \"[[99-附件/图片存档/{img_path.name}]]\"\n"
        "source: Obsync 随笔速记\n"
        f"created: {date}\n"
        f"tags: [asset/{kind}, {cn_type}]\n"
        "---\n\n"
        f"# {cn_type} · {title}\n\n"
        f"![[99-附件/图片存档/{img_path.name}]]\n\n"
        f"尺寸：{w}×{h}　来源：Obsync 小程序（随笔速记附带图片）\n"
    )
    return [(img_path, raw), (card_path, card)]


def build_fleeting(art: dict) -> tuple[Path, str]:
    """随笔速记 → 01-随笔/ 手写区 md 模板。"""
    JOURNAL.mkdir(parents=True, exist_ok=True)
    date = _date_of(art)
    title = omp.sanitize(art.get("title") or "无标题随笔")
    body = str(art.get("markdown") or "").strip()
    content = (
        "---\n"
        "type: fleeting\n"
        "status: inbox\n"
        f"created: {date}\n"
        "source: obsync\n"
        "tags:\n"
        "  - 随笔\n"
        "---\n\n"
        f"# {title}\n\n"
        "## 原文\n\n"
        f"{body}\n\n"
        "## 我的补充\n\n"
        "## 关联\n"
    )
    return _unique(JOURNAL / f"{date} - {title}.md"), content


def main() -> int:
    ap = argparse.ArgumentParser(description="Obsync 分轨拉取（文章/随笔/图片资产）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = omp.json.loads(omp.DATA_FILE.read_text(encoding="utf-8"))
    token = cfg["token"]
    resp = omp.api("/v2/sync/articles", token)
    arts = resp.get("articles", [])
    print(f"云端待同步：{len(arts)} 篇")
    if not arts:
        return 0

    plan: list[tuple[dict, list[tuple[Path, str | bytes]]]] = []
    for art in arts:
        kind = classify_article(art)
        if kind == "asset":
            items = build_asset(art)
        elif kind == "fleeting":
            p, c = build_fleeting(art)
            items = [(p, c)]
        else:
            c, base = omp.build_content(art)
            items = [(_unique(INBOX / f"{base}.md"), c)]
        plan.append((art, items))
        for p, _ in items:
            print(f"  [{kind:8}] {p.relative_to(VAULT)}")
        if kind == "article":
            aid = art.get("id", "")
            print(f"             (sync_id={aid})")

    if args.dry_run:
        print("（dry-run：未写入任何文件，未 ack 云端）")
        return 0

    # 先全部落盘校验，再逐篇 ack
    written: list[Path] = []
    for _, items in plan:
        for p, data in items:
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, bytes):
                p.write_bytes(data)
            else:
                p.write_text(data, encoding="utf-8")
            written.append(p)
    for p in written:
        assert p.exists() and p.stat().st_size > 0, f"落盘校验失败：{p}"
    print(f"落盘校验通过：{len(written)} 个文件")

    for art, _ in plan:
        aid = art.get("id", "")
        if aid:
            omp.api(f"/v2/sync/articles/{aid}/ack", token, method="POST",
                    body={"writtenPath": str(VAULT)})
            print(f"  ack: {art.get('title', aid)}")
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
