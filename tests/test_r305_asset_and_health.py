"""R305：抖音图片资产化方案① + M5 vault 定时体检（2026-12-23）"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def test_scan_no_regex_accepts_unquoted_and_quoted():
    import ast
    src = (ROOT / "scripts" / "scan_vault_issues.py").read_text(encoding="utf-8")
    m = re.search(r"^NO_RE = re\.compile\((r'[^']*'),\s*re\.M\)", src, re.MULTILINE)
    assert m, "NO_RE 定义丢失"
    pat = re.compile(ast.literal_eval(m.group(1)))
    assert pat.search('no: 11-1895\n').group(1) == "11-1895"
    assert pat.search('no: "24-3048"\n').group(1) == "24-3048"


def test_nightly_has_vault_health_step():
    import nightly_maintenance as nm
    steps = nm.build_steps(backup_keep=10, rotate_apply=False,
                           enrich_limit=30, skip=set())
    assert any(s["name"] == "vault_health" for s in steps)
    skipped = nm.build_steps(backup_keep=10, rotate_apply=False,
                             enrich_limit=30, skip={"vault_health"})
    assert all(s["name"] != "vault_health" for s in skipped)


def test_vault_health_render_and_summary():
    import vault_health_report as vhr
    scan = {"isolated": 30, "dangling": 0, "cdn_images": 12, "raw": ""}
    concepts = {"total": 78, "dup_count": 0, "dup": {},
                "missing_def_count": 0, "missing_def": []}
    sources = {"total": 4001, "bad_source": ["a.md"] * 38}
    md = vhr.render("2026-12-23 20:47", scan, concepts, sources)
    assert "| 孤立页 | 30 |" in md
    assert "| 重复概念 | 0 |" in md
    assert "| 定义缺失 | 0 |" in md
    assert "| 来源问题 | 50 |" in md
    assert "source 缺失或非链接：38 条" in md


def test_assetize_card_frontmatter_and_cover():
    import assetize_display_images as adi
    row = {
        "uid": "douyin:7310795423893949732",
        "title": "古诗词的魅力",
        "observed_at": "2026-12-03 10:00:00",
        "first_seen": "2026-12-03",
    }
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("create table t (uid text, title text, observed_at text, first_seen text)")
    conn.execute("insert into t values (?,?,?,?)",
                 (row["uid"], row["title"], row["observed_at"], row["first_seen"]))
    r = conn.execute("select * from t").fetchone()
    md = adi.card_content(r, {"asset_type": "wallpaper", "subject": "古风山水壁纸"},
                          adi.IMAGES / "img_300aa0458da5.webp")
    assert "type: asset" in md and "asset_type: wallpaper" in md
    assert 'cover: "[[99-附件/图片存档/img_300aa0458da5.webp]]"' in md
    assert "![[99-附件/图片存档/img_300aa0458da5.webp]]" in md
    assert "# 手机壁纸 · 古风山水壁纸" in md
    # 回退到 media 目录时不写死 vault 链接
    md2 = adi.card_content(r, {"asset_type": "display", "subject": "展示"},
                           Path("D:/douyin-knowledge/media/douyin/x/01.jpg"))
    assert "cover:" not in md2 and "![[" not in md2
