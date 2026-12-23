"""R305 修订：99-附件 子目录中文化 + 资产分类纠偏（2026-12-23）"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def test_attach_dirs_are_chinese():
    import rename_attach_dirs_zh as rz
    attach = Path(r"F:/Obsidian仓库/99-附件")
    assert all((attach / zh).is_dir() for zh in rz.DIR_MAP.values())
    assert not any((attach / en).is_dir() for en in rz.DIR_MAP)
    assert rz.scan()["renames"] == []


def test_replace_text_is_idempotent():
    import rename_attach_dirs_zh as rz
    src = "![[images/img_a.webp]] cover: [[99-附件/wallpapers/x.jpg]] file.inFolder(\"99-附件/display\")"
    once = rz.replace_text(src)
    assert "![[图片存档/img_a.webp]]" in once
    assert "[[99-附件/手机壁纸/x.jpg]]" in once
    assert 'file.inFolder("99-附件/展示图集")' in once
    assert rz.replace_text(once) == once


def test_rule_override_demotes_tutorial_poster():
    import assetize_display_images as adi
    res = {"asset_type": "wallpaper", "subject": "写实风格男性侧脸肖像艺术画"}
    out = adi.apply_rule_override(res, "AI做PPT大结局了，蒸馏设计大师的审美铁律")
    assert out["asset_type"] == "display"
    assert out["visual_asset_type"] == "wallpaper"
    assert out["reclassified_by"].startswith("规则纠偏:")
    # 纯壁纸标题不被误伤
    keep = adi.apply_rule_override(res, "今日wallpaper壁纸推荐")
    assert keep["asset_type"] == "wallpaper"


def test_card_title_uses_subject_not_raw_title():
    import sqlite3
    import assetize_display_images as adi
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("create table t (uid text, title text, observed_at text, first_seen text)")
    conn.execute("insert into t values (?,?,?,?)",
                 ("douyin:7712015082130391272", "AI做PPT大结局了", "2026-12-03", "2026-12-03"))
    r = conn.execute("select * from t").fetchone()
    md = adi.card_content(r, {"asset_type": "display", "subject": "写实风格男性侧脸肖像艺术画"},
                          adi.IMAGES / "img_492b03f926b7.webp")
    assert "# 展示图集 · 写实风格男性侧脸肖像艺术画" in md
    assert "来源标题：AI做PPT大结局了" in md
    assert "# 展示图集 · AI做PPT" not in md
