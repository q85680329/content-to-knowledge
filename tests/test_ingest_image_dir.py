# -*- coding: utf-8 -*-
"""C7：手机百度网盘同步空间的「图片」目录必须逐张展开，不能把目录当单图传给 OCR。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ingest_sources as ins


def test_image_dir_expands_files_and_skips_placeholders(tmp_path, monkeypatch):
    img_dir = tmp_path / "图片"
    img_dir.mkdir()
    (img_dir / "PLACEHOLDER.keep").write_text("keep", encoding="utf-8")
    (img_dir / "a.png").write_bytes(b"fake")
    (img_dir / "b.jpg").write_bytes(b"fake")
    (img_dir / ".hidden.png").write_bytes(b"fake")

    seen = []
    monkeypatch.setattr(ins.sa, "doc_from_image", lambda p: seen.append(p.name) or p.name)
    docs = ins._docs_for_row({"kind": "image", "target": str(img_dir)}, None)
    assert seen == ["a.png", "b.jpg"]
    assert docs == ["a.png", "b.jpg"]


def test_image_single_file_still_supported(tmp_path, monkeypatch):
    p = tmp_path / "one.png"
    p.write_bytes(b"fake")
    monkeypatch.setattr(ins.sa, "doc_from_image", lambda x: x.name)
    assert ins._docs_for_row({"kind": "image", "target": str(p)}, None) == ["one.png"]
