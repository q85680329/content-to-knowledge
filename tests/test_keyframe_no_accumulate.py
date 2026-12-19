"""R267：关键帧段不累积（scripts/generate_video_keyframes.py 的文本合并逻辑）。

【为什么必须有这组测试】
R267 实测复现的真隐患：原实现把新 caption **追加**到旧 ``ocr_text`` 后面
（``existing + "\\n" + merged``），而 ``existing`` 已含上一轮的 ``[关键帧]`` 段
→ **每重跑一次就多累积一段**：

    第 1 次重跑后段数: 2
    第 2 次重跑后段数: 3

生产库当时 3122 条全是「首次处理」，所以零条有多段（实测段数分布 ``{1: 3122}``）
—— 但那是**运气不是设计**：任何重跑（``--retry-failed``、将来重跑已 done 的条目）
都会立刻污染。

污染后果不只是难看：
  · ``items.ocr_text`` 变长 → ``evidence_fp`` 指纹变 → 触发全库重判；
  · 重复的「画面」叙述被**重复计入证据字数**，虚增证据量；
  · 卷面同一段文字重复 N 次，读者无法判断哪句是真的。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture(scope="module")
def gk():
    """导入 generate_video_keyframes（它是顶层执行型，靠 importlib 取纯函数）。"""
    path = ROOT / "scripts" / "generate_video_keyframes.py"
    spec = importlib.util.spec_from_file_location("_gk_r267", path)
    mod = importlib.util.module_from_spec(spec)
    # 顶层会 import core.*（需要 ROOT 在 sys.path，已加）
    spec.loader.exec_module(mod)
    return mod


# ---------- ① strip_keyframe_block：清掉旧关键帧段 ----------

def test_strip_removes_keyframe_block(gk):
    old = ("[关键帧] 1) 「画面」：旧画面\n"
           "2) 「文字」：旧文字")
    assert gk.strip_keyframe_block(old).strip() == ""


def test_strip_keeps_content_before_block(gk):
    """段外内容必须保留（图文条目的真 OCR 文本不能被误删）。"""
    old = ("真正的 OCR 文字\n"
           "[关键帧] 1) 「画面」：旧画面")
    out = gk.strip_keyframe_block(old)
    assert "真正的 OCR 文字" in out
    assert "[关键帧]" not in out


def test_strip_no_block_returns_as_is(gk):
    """没有关键帧段 → 原样返回（去首尾空白）。"""
    assert gk.strip_keyframe_block("普通内容") == "普通内容"
    assert gk.strip_keyframe_block("") == ""


def test_strip_only_keeps_first_segment_head(gk):
    """多段时只保留第一段之前的头（实测生产库无此形态，但要防御）。"""
    old = "头部\n[关键帧] A\n[关键帧] B"
    out = gk.strip_keyframe_block(old)
    assert out.strip() == "头部"


# ---------- ② 合并后不累积（核心不变量） ----------

def _merge(gk, existing_ocr, caption):
    """复现脚本的合并逻辑（第 405-407 行的修复后版本）。"""
    existing = gk.strip_failure_notes(gk.strip_keyframe_block(existing_ocr))
    merged = "[关键帧] " + caption
    return (existing + "\n" + merged) if existing else merged


def test_merge_does_not_accumulate(gk):
    """连续重跑 3 次，段数必须恒为 1。"""
    caption = "1) 「画面」：测试\n2) 「文字」：无"
    text = ""
    for i in range(3):
        text = _merge(gk, text, caption)
        assert text.count("[关键帧]") == 1, f"第 {i + 1} 次重跑后段数={text.count('[关键帧]')}"


# ---------- ★ 关键：守卫必须测「脚本真实调用点」，不能只测辅助函数 ----------

def test_script_success_branch_calls_strip_keyframe_block(gk):
    """脚本的成功分支（写 ocr_text 那行）必须真的调用 strip_keyframe_block。

    ⚠️ 这一条是**防自证循环**的关键：
    上一版测试只测了自己的 `_merge()` 辅助函数（它当然用新逻辑），
    于是「把脚本改回旧的追加逻辑」时测试**仍然全绿**——
    测的是一个没人调用的副本。负向验证时才发现。

    正解：直接读脚本源码，断言**真实调用点**（成功分支 + 失败分支两处）
    都经过了 strip_keyframe_block。
    """
    src = (ROOT / "scripts" / "generate_video_keyframes.py").read_text(
        encoding="utf-8")
    # 真实调用点：成功分支与失败分支
    call_sites = [
        ln.strip() for ln in src.splitlines()
        if "strip_failure_notes(" in ln and "def strip_failure_notes" not in ln
    ]
    assert len(call_sites) == 2, (
        f"期望 2 处调用点（成功分支 + 失败分支），实际 {len(call_sites)}：{call_sites}")
    for site in call_sites:
        assert "strip_keyframe_block(" in site, (
            f"调用点没有经过 strip_keyframe_block → 重跑会累积 [关键帧] 段：{site}")


def test_script_never_appends_to_existing_keyframe_block(gk):
    """脚本里不得出现「把新段直接追加到可能已含 [关键帧] 的旧文本上」的写法。

    判据：成功分支里 `existing` 的来源必须先过 strip_keyframe_block。
    """
    src = (ROOT / "scripts" / "generate_video_keyframes.py").read_text(
        encoding="utf-8")
    # 找 `existing = ...` 赋值
    existing_lines = [ln.strip() for ln in src.splitlines()
                      if ln.strip().startswith("existing =")]
    assert existing_lines, "找不到 existing 赋值"
    for ln in existing_lines:
        assert "strip_keyframe_block(" in ln, (
            f"existing 未经 strip_keyframe_block → 累积风险：{ln}")


def test_script_failure_branch_calls_strip_keyframe_block(gk):
    """失败分支同样要清旧段（失败重试也走这条路）。"""
    src = (ROOT / "scripts" / "generate_video_keyframes.py").read_text(
        encoding="utf-8")
    fail_branch = src.split("except Exception as exc:", 1)
    assert len(fail_branch) == 2, "找不到失败分支"
    seg = fail_branch[1]
    assert "strip_keyframe_block(" in seg, (
        "失败分支未清旧 [关键帧] 段 → 重试会累积")


def test_merge_keeps_latest_caption(gk):
    """重跑后应是**最新**的 caption，不是旧的。"""
    text = _merge(gk, "[关键帧] 旧画面", "新画面")
    assert "新画面" in text
    assert "旧画面" not in text


def test_merge_preserves_non_keyframe_content(gk):
    """重跑不能吞掉段外的真 OCR 文本。"""
    text = _merge(gk, "真OCR文字\n[关键帧] 旧画面", "新画面")
    assert "真OCR文字" in text
    assert "新画面" in text
    assert text.count("[关键帧]") == 1


def test_merge_also_clears_failure_note(gk):
    """失败留痕也要清（原有行为不回归）。"""
    text = _merge(gk, "[关键帧失败] ValueError: 抽帧为空", "新画面")
    assert "[关键帧失败]" not in text
    assert "新画面" in text


def test_failure_branch_also_strips_keyframe_block(gk):
    """失败分支同样要清旧段（否则失败重试也累积）。"""
    old = "[关键帧] 旧画面\n[关键帧失败] 上次失败原因"
    out = gk.strip_failure_notes(gk.strip_keyframe_block(old))
    assert "[关键帧]" not in out
    assert "[关键帧失败]" not in out


# ---------- ③ 与生产库形态自洽（防止守卫与现实脱节） ----------

def test_production_shape_is_pure_keyframe():
    """生产库实测：含 [关键帧] 的条目全部是「纯关键帧」（段前无内容）。

    这是 strip_keyframe_block 能安全删块的前提。若哪天形态变了，
    这个测试会提醒重新评估边界策略。
    """
    import sqlite3
    db = ROOT / "config" / "state" / "catalog.sqlite3"
    if not db.is_file():
        pytest.skip("生产库不存在")
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        n_head = conn.execute(
            "select count(*) from items where ocr_text like '%[关键帧]%' "
            "and trim(ocr_text) not like '[关键帧]%'").fetchone()[0]
        n_multi = conn.execute(
            "select count(*) from items where ocr_text like '%[关键帧]%' "
            "and (length(ocr_text)-length(replace(ocr_text,'[关键帧]','')))/4 > 1"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n_head == 0, (
        f"有 {n_head} 条含 [关键帧] 但段前还有内容 —— "
        f"strip_keyframe_block 的删块边界需要重新评估")
    assert n_multi == 0, f"有 {n_multi} 条含多个 [关键帧] 段（历史污染？）"
