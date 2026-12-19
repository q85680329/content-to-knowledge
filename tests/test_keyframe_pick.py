"""R267：要点锚定选帧（core/keyframe_pick.py）的行为测试。

【为什么要有这组测试】选帧逻辑直接决定送进 VLM 的图片 →
`items.ocr_text` → `evidence_fp` 指纹 → 全库判定。改错了会误伤
191 条 core/keep（仅靠画面文字过判定门槛那批）。

**核心不变量：只补不删，零误伤。**
具体是三条：
  ① 原帧里有文字 → 不补抽（成本 0），且送检帧里**至少含 1 帧原帧**
     （不能因为 OCR 探到字就把「画面语义」全丢了）；
  ② 原帧全无文字 → 补抽；补抽探到文字 → 用补抽帧；
  ③ 补抽也探不到文字 → **仍送原 4 帧**（探测失败不得让结果比原来更差）。
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import keyframe_pick as kp


class _FakeVideo:
    """假视频：只用于让 supplement_frames 的 ffprobe 有个可返回的对象。"""


def _frames(tmp_path, n, prefix="f"):
    out = []
    for i in range(n):
        p = tmp_path / f"{prefix}-{i:02d}.jpg"
        p.write_bytes(b"fake")
        out.append(p)
    return out


# ---------- ① OCR 不可用时必须完全退化为原行为 ----------

def test_probe_disabled_returns_base_unchanged(tmp_path, monkeypatch):
    """enable_probe=False → 原帧原样返回，一个不多一个不少。"""
    base = _frames(tmp_path, 4)
    picked, info = kp.select_frames(
        _FakeVideo(), tmp_path, base, enable_probe=False)
    assert picked == base
    assert info["probe"] is False
    assert info["supplemented"] == 0


def test_ocr_unavailable_falls_back_to_base(tmp_path, monkeypatch):
    """RapidOCR 加载失败 → 不补抽、不改帧（保持原行为）。"""
    monkeypatch.setattr(kp, "_get_ocr", lambda: None)
    base = _frames(tmp_path, 4)
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert picked == base
    assert info["ocr_available"] is False
    assert info["supplemented"] == 0


# ---------- ② 原帧有文字 → 不补抽 ----------

def test_base_with_text_no_supplement(tmp_path, monkeypatch):
    """原帧里探到文字 → 不补抽（成本 0）。"""
    base = _frames(tmp_path, 4)
    monkeypatch.setattr(kp, "frame_has_text", lambda p: True)
    monkeypatch.setattr(
        kp, "supplement_frames",
        lambda *a, **k: pytest.fail("有文字时不该补抽"))
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert info["supplemented"] == 0
    assert info["base_with_text"] == 4
    assert len(picked) >= 1
    # 至少含 1 帧原帧（画面语义不能丢）
    assert any(f in base for f in picked)


def test_base_partially_with_text_keeps_one_original(tmp_path, monkeypatch):
    """部分原帧有字 → 送有字的帧，但**必须保留至少 1 帧原帧**。"""
    base = _frames(tmp_path, 4)
    # 只有第 0 帧有文字
    monkeypatch.setattr(
        kp, "frame_has_text", lambda p: p.name == base[0].name)
    monkeypatch.setattr(
        kp, "supplement_frames",
        lambda *a, **k: pytest.fail("有文字时不该补抽"))
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert info["base_with_text"] == 1
    assert base[0] in picked
    assert len(picked) >= 2, "必须额外带一帧原帧，不能只送文字帧"


# ---------- ③ 原帧全无文字 → 补抽 ----------

def test_supplement_when_base_has_no_text(tmp_path, monkeypatch):
    """原帧全无文字 → 补抽，且用上探到文字的补抽帧。"""
    base = _frames(tmp_path, 4)
    supp = _frames(tmp_path, 3, prefix="s")
    monkeypatch.setattr(kp, "frame_has_text", lambda p: p.name.startswith("s-"))
    monkeypatch.setattr(kp, "supplement_frames", lambda *a, **k: supp)
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert info["supplemented"] == 3
    assert info["supp_with_text"] == 3
    # 送检帧 = 探到文字的补抽帧（3）+ 1 帧原帧保底 = 4
    assert len(picked) == 4
    assert all(f in supp for f in picked[:3])
    assert picked[-1] in base, "必须带 1 帧原帧保底"


def test_supplement_more_text_frames_than_base(tmp_path, monkeypatch):
    """补抽帧多于原帧时，全部探到文字的补抽帧都该用上（不浪费探测结果）。"""
    base = _frames(tmp_path, 4)
    supp = _frames(tmp_path, 8, prefix="s")
    monkeypatch.setattr(kp, "frame_has_text", lambda p: p.name.startswith("s-"))
    monkeypatch.setattr(kp, "supplement_frames", lambda *a, **k: supp)
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert info["supp_with_text"] == 8
    assert len(picked) == 9, "8 个有文字的补抽帧 + 1 帧原帧"
    assert len(picked) <= kp.PROBE_MAX_FRAMES


def test_supplement_but_no_text_found_keeps_base(tmp_path, monkeypatch):
    """补抽也探不到文字 → **仍送原帧**（探测失败不得让结果更差）。"""
    base = _frames(tmp_path, 4)
    supp = _frames(tmp_path, 3, prefix="s")
    monkeypatch.setattr(kp, "frame_has_text", lambda p: False)
    monkeypatch.setattr(kp, "supplement_frames", lambda *a, **k: supp)
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert info["supplemented"] == 3
    assert info["supp_with_text"] == 0
    assert picked == base, "探测失败时必须回退到原帧"


def test_supplement_returns_empty_keeps_base(tmp_path, monkeypatch):
    """补抽失败（无输出）→ 原帧原样返回。"""
    base = _frames(tmp_path, 4)
    monkeypatch.setattr(kp, "frame_has_text", lambda p: False)
    monkeypatch.setattr(kp, "supplement_frames", lambda *a, **k: [])
    picked, info = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert picked == base
    assert info["supplemented"] == 0


# ---------- ④ 帧数上限 ----------

def test_picked_never_exceeds_max(tmp_path, monkeypatch):
    """送检帧数不得超过 PROBE_MAX_FRAMES（token 预算约束）。"""
    base = _frames(tmp_path, 4)
    supp = _frames(tmp_path, 12, prefix="s")
    monkeypatch.setattr(kp, "frame_has_text", lambda p: p.name.startswith("s-"))
    monkeypatch.setattr(kp, "supplement_frames", lambda *a, **k: supp)
    picked, _ = kp.select_frames(_FakeVideo(), tmp_path, base)
    assert len(picked) <= kp.PROBE_MAX_FRAMES


# ---------- ⑤ 常量自洽 ----------

def test_probe_min_chars_is_low():
    """探测门槛只判「有无」，不能拿它当质量判据（判据是 ocr_evidence_chars）。

    ⚠️ R267 实测修正：初版取 1 字会**误报**——批量实测时有个只识别出
    单个字母「S」的帧被判成「有文字」，白送 VLM 一趟（VLM 正确回答「无」）。
    单字符/符号是 logo 残影、水印碎片，不是信息 → 门槛提到 4 字。
    """
    assert kp.PROBE_MIN_CHARS >= 4, (
        "单字符会被当成'有文字'（实测误报：只认出字母 S 的帧）")
    assert kp.PROBE_MIN_CHARS < 20, (
        "探测门槛不该跟判据（20 字）一样严——那会让探测失去筛选意义")


def test_supplement_positions_avoid_head_and_tail():
    """补抽位置必须避开片头片尾（那里几乎必是空镜）。"""
    assert min(kp.SUPPLEMENT_POSITIONS) >= 0.10
    assert max(kp.SUPPLEMENT_POSITIONS) <= 0.95


def test_supplement_positions_cover_middle():
    """补抽位置要覆盖中段（教程类信息通常在中段）。"""
    assert any(0.4 <= p <= 0.6 for p in kp.SUPPLEMENT_POSITIONS)
