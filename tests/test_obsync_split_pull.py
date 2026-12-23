#!/usr/bin/env python3
"""C7 Obsync 分轨：随笔/壁纸/文章分类与模板单测（只读，不联网不写库）。"""
from __future__ import annotations

import base64
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import obsync_split_pull as osp  # noqa: E402


def _jpeg_b64() -> str:
    # 最小合法 JPEG 头即可触发资产分流（解码魔数判定）
    return base64.b64encode(b"\xff\xd8\xff\xe0test").decode("ascii")


def test_classify_base64_image_as_asset():
    art = {"title": "9_1756719305.jpg", "markdown": _jpeg_b64(),
           "sourceUrl": "https://mp.weixin.qq.com/s/file-1798024955809-9_1756719305.jpg"}
    assert osp.classify_article(art) == "asset"
    assert osp._decode_image(art["markdown"]) == (b"\xff\xd8\xff\xe0test", "jpg")


def test_classify_memo_as_fleeting():
    art = {"title": "在失败中找出问题", "markdown": "大连市场怎么了……",
           "sourceUrl": "https://mp.weixin.qq.com/s/memo-1798024921970"}
    assert osp.classify_article(art) == "fleeting"


def test_classify_wechat_article_as_article():
    art = {"title": "把Obsidian改成个人工作台", "markdown": "# 正文",
           "sourceUrl": "https://mp.weixin.qq.com/s/-kjAOHWBXNj_AhuaDLYO8w"}
    assert osp.classify_article(art) == "article"


def test_fleeting_template_fields(tmp_path):
    art = {"title": "在失败中找出问题", "markdown": "原文内容",
           "savedAt": "2026-12-23 19:22:02"}
    orig = osp.JOURNAL
    osp.JOURNAL = tmp_path
    try:
        path, content = osp.build_fleeting(art)
    finally:
        osp.JOURNAL = orig
    assert path.name == "2026-12-23 - 在失败中找出问题.md"
    assert "type: fleeting" in content and "tags:\n  - 随笔" in content
    assert "## 原文\n\n原文内容" in content and "## 我的补充" in content


def test_build_asset_body_in_archive_card_in_category(tmp_path):
    """Obsync 壁纸本体统一落 99-附件/图片存档，资产卡落分类目录并指向本体。"""
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (100, 200), color=(30, 60, 120)).save(buf, format="JPEG")
    raw = buf.getvalue()
    art = {"title": "测试壁纸", "markdown": base64.b64encode(raw).decode("ascii"),
           "savedAt": "2026-12-23 19:22:02"}
    orig = osp.ATTACH
    osp.ATTACH = tmp_path
    try:
        items = osp.build_asset(art)
    finally:
        osp.ATTACH = orig
    (img_path, img_data), (card_path, card) = items
    assert img_path.parent == tmp_path / "图片存档"
    assert card_path.parent == tmp_path / "手机壁纸"
    assert img_data == raw
    assert f'cover: "[[99-附件/图片存档/{img_path.name}]]"' in card
    assert f"![[99-附件/图片存档/{img_path.name}]]" in card
