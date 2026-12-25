#!/usr/bin/env python3
"""R328：Bases 顶层钉死 file.ext == "md"，防止非 md 附件触发「无法解析数据文件」。"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402

MD_ONLY = 'file.ext == "md"'


def _md_only_in_base(text: str) -> bool:
    """只读判定：base 的顶层 filters 是否钉死仅 md。"""
    doc = yaml.safe_load(text)
    filters = doc.get("filters") if isinstance(doc, dict) else None
    return MD_ONLY in str(filters)


def test_all_vault_bases_pin_md_only():
    bases = sorted(bo.NAV.glob("*.base"))
    assert len(bases) == 12, f"预期 12 个 base，实得 {len(bases)}"
    for p in bases:
        assert _md_only_in_base(p.read_text(encoding="utf-8")), p.name


def test_generator_pins_md_only():
    """生成器是单一来源，避免下次 --incremental 把顶层过滤冲掉。"""
    src = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    assert 'md_only = \'  and:\\n    - \\\'file.ext == "md"\\\'\\n\'' in src
    assert src.count(MD_ONLY) >= 4
    assert src.count("md_only") >= 5


def test_detector_catches_missing_md_only():
    """负向测试：删掉顶层 md 过滤后必须判红，防止装饰性校验。"""
    good = (bo.NAV / "全部收藏.base").read_text(encoding="utf-8")
    assert _md_only_in_base(good)
    bad = good.replace(f"    - '{MD_ONLY}'\n", "")
    assert not _md_only_in_base(bad)
