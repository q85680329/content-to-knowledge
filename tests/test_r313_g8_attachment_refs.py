# -*- coding: utf-8 -*-
"""R313：G8 附件引用检查的图片附件口径与负向能力。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import audit_guardrails as ag  # noqa: E402


def _setup(tmp_path: Path) -> tuple[list[Path], Path]:
    att = tmp_path / "99-附件"
    img_dir = att / "图片存档"
    img_dir.mkdir(parents=True)
    (img_dir / "img_001.jpg").write_bytes(b"x")
    return [tmp_path / "n1.md"], att


def test_example_embeds_excluded_from_denominator(tmp_path):
    notes, att = _setup(tmp_path)
    notes[0].write_text(
        "![[图片存档/img_001.jpg]]\n"
        "![[预算.xlsx]] ![[文档.docx]] ![[Claude Code]]\n"
        "![[待复核.base]] ![[图片存档/…]]\n",
        encoding="utf-8",
    )
    hit, miss, targets = ag.g8_attachment_refs(notes, att)
    assert targets == {"图片存档/img_001.jpg"}
    assert hit == ["图片存档/img_001.jpg"] and miss == []


def test_missing_real_image_still_fails(tmp_path):
    """负向测试：真实图片路径写错/删图必须报红，守卫不是装饰。"""
    notes, att = _setup(tmp_path)
    notes[0].write_text(
        "![[图片存档/img_001.jpg]]\n![[图片存档/no_such.jpg]]\n",
        encoding="utf-8",
    )
    hit, miss, _ = ag.g8_attachment_refs(notes, att)
    assert hit == ["图片存档/img_001.jpg"]
    assert miss == ["图片存档/no_such.jpg"]
