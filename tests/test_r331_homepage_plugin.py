"""R331（V2）：Homepage 插件开机打开现有首页，不迁移首页路径。"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _vault() -> Path:
    cfg = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    return Path(cfg["inputs"]["vault"])


def test_homepage_plugin_points_to_existing_home():
    vault = _vault()
    plugs = json.loads((vault / ".obsidian" / "community-plugins.json").read_text(encoding="utf-8"))
    assert "homepage" in plugs
    pdir = vault / ".obsidian" / "plugins" / "obsidian-homepage"
    assert (pdir / "main.js").is_file() and (pdir / "manifest.json").is_file()
    manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "homepage" and manifest["version"] == "4.6.1"
    data = json.loads((pdir / "data.json").read_text(encoding="utf-8"))
    hp = data["homepages"]["Main Homepage"]
    assert hp["openOnStartup"] is True and hp["kind"] == "File"
    assert hp["value"] == "10-知识库/00-导航/首页.md"
    assert (vault / hp["value"]).is_file()
