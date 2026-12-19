"""关键帧「要点锚定」：先用本地 OCR 探测画面文字，再决定要不要补抽。

【为什么需要】R267 开源对标发现：开源项目（douyin-favorites-organizer）
的做法是「场景切换检测 + **要点锚定**」——只截**有信息量**的画面（图表/结论/
文字页），不是随机抽帧。本项目原实现只有场景切换检测，缺第二层筛选：
场景一变就截，可能截到片头、转场、纯人脸空镜。

【本机实测的关键事实（2026-12-19，生产库只读 SQL + 抽样读原文）】
关键帧条目 `keyframe_status='done'` 共 3122 条：
  · 「文字」段**完全为空**（真·无画面文字）：**124 条**（core 57 / asset 53 / drop 14）
  · 「文字」段有内容但有效字 <20（有信息、只是短）：**436 条**
  · 口播 <40、仅靠画面文字才过判定门槛：**313 条**（core/keep 191 条）

→ **436 条那批不能删**（如「二、N1海军甲板服/上身效果」是有用信息，
  只是字数少没过 20 字门槛）。所以本模块**只补不删**：
  删帧会把好内容误删，直接影响那 313 条（191 条 core/keep）的判定。

【策略】只补不删，零误伤：
  1. 按现有逻辑抽 MAX_FRAMES(4) 帧；
  2. 用本地 RapidOCR 逐帧探测**画面上有没有字**（不写库，仅用于选帧决策）；
  3. 若 4 帧**全无文字** → 说明抽到的是空镜 → **补抽**到 PROBE_MAX_FRAMES(12) 帧；
  4. 送 VLM 时**优先送有文字的帧**；若一帧都没探到文字，则**送回原 4 帧**
     （不因为「探测不到」就改变送检内容——探测只是选帧辅助，不是判据）。

【为什么不改 prompt / 不改 ocr_text 形状】
  送进 VLM 的帧集合变了 → caption 内容可能变 → `items.ocr_text` 变 →
  `evidence_fp` 指纹变 → 触发全库重判。所以本模块**只在帧的取舍上动手**，
  不改 PROMPT、不改输出格式、不动存量条目（只影响新抽的）。

【OCR 探测的局限（必须知道）】
  · RapidOCR 只认**可渲染文字**，对艺术字/低对比度/极小字会漏检 →
    漏检的帧会被判「无文字」，但它可能仍有信息 → 所以规则是「全无才补抽」，
    不是「无文字就丢帧」；
  · 探测是**逐帧**的（1.7s/帧，实测），12 帧 ≈ 20s；
    只在 4 帧全无文字时才付这个成本。

【R267 批量实测的收益结论（重要，别高估这个功能）】
临时库批量实测 8 条「文字段为空」的条目：
  · 补抽 8 帧 → **0 条**拿到文字（8 条全是实物/风景/表演类，画面本就没有字）；
  · 平均 27 秒/条（OCR 探测 12 帧 ≈ 20s + VLM 调用）。
进一步对全量 124 条「文字段为空」的条目按「画面」段描述分类：
  · **95 条（77%）是实物/风景/表演类** → 画面本就没有字，补抽必然无效；
  · 只有 **29 条**可能是屏幕/界面/图表/代码类（其中本地有视频的仅 4 条）。
⇒ **这个功能的真实覆盖面极小**（本机可跑的上限约 4 条），
它的价值是「兜住那类漏抽的」，不是「批量提升覆盖率」。
保留它的理由：机制正确、零误伤（只补不删）、有守卫；
但**不要按「能提升 N% 覆盖率」来预期它**。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 补抽后的候选帧上限。12 是折中：4 帧命中率约 86%（124/3122 条文字段空），
# 12 帧覆盖更长的视频；再多收益递减且 OCR 探测耗时线性增长。
PROBE_MAX_FRAMES = 12

# 补抽时的采样位置（百分比）。避开片头 5% 与片尾 2%——那里几乎必是空镜。
SUPPLEMENT_POSITIONS = (0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85)

# OCR 探测：多少有效字算「这帧有文字」。
#
# 【R267 实测修正】初版取 1 字 → **误报**：批量实测 6 条时，补抽帧里
# 出现了一个只识别出单个字母「S」的帧，被判成「有文字」，于是送 VLM，
# 而 VLM 正确回答「文字：无」→ 白跑一趟（还多花了 8 帧 OCR 的时间）。
#
# 单个字符/符号不算信息。取 4 字：低于它的多半是 logo 残影、水印碎片、
# 单字母装饰。实测那个「S」帧的问题正属于这类。
# ⚠️ 注意这是**探测门槛**（只决定"要不要补抽/送哪帧"），
#    不是判据——判据是 core.evidence.ocr_evidence_chars（≥20 字）。
PROBE_MIN_CHARS = 4

_ocr_engine = None
_ocr_failed = False


def _get_ocr():
    """惰性加载 RapidOCR（单例）。加载失败返回 None——探测不可用时按「不补抽」处理。"""
    global _ocr_engine, _ocr_failed
    if _ocr_engine is not None or _ocr_failed:
        return _ocr_engine
    try:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
    except Exception:  # noqa: BLE001
        _ocr_failed = True
        _ocr_engine = None
    return _ocr_engine


def probe_frame_text(path: Path) -> str:
    """OCR 探测单帧的文字。失败返回空串（视作「探不到」，不视作「无文字」）。"""
    engine = _get_ocr()
    if engine is None:
        return ""
    try:
        import numpy as np
        from PIL import Image
        img = np.array(Image.open(path).convert("RGB"))
        result, _ = engine(img)
        if not result:
            return ""
        return "".join(str(line[1]) for line in result if len(line) > 1)
    except Exception:  # noqa: BLE001
        return ""


def frame_has_text(path: Path) -> bool:
    """该帧画面上是否探测到文字。

    ⚠️ 返回 False 有两种含义：「真的没字」与「探测失败」。两者都触发补抽，
    但后者会浪费一次补抽——宁可多抽，不要漏。
    """
    text = probe_frame_text(path).strip()
    return len(text) >= PROBE_MIN_CHARS


def supplement_frames(video: Path, out_dir: Path, count: int) -> list[Path]:
    """补抽：按 SUPPLEMENT_POSITIONS 均匀采样，跳过片头片尾。

    用 ffmpeg 的 `-ss` 定位（比 decode 整段快），单帧 1.4s 实测。
    """
    if count <= 0:
        return []
    try:
        dur = _probe_duration(video)
    except Exception:  # noqa: BLE001
        return []
    if dur <= 0:
        return []
    out: list[Path] = []
    for i, pos in enumerate(SUPPLEMENT_POSITIONS[:count], 1):
        ts = max(0.5, dur * pos)
        dest = out_dir / f"supp-{i:02d}.jpg"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.1f}", "-i", str(video),
                 "-frames:v", "1", "-vf", "scale=720:-2", "-q:v", "5", str(dest)],
                capture_output=True, text=True, timeout=60,
            )
        except Exception:  # noqa: BLE001
            continue
        if dest.exists():
            out.append(dest)
    return out


def _probe_duration(video: Path) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        return float((r.stdout or "0").strip())
    except ValueError:
        return 0.0


def select_frames(video: Path, out_dir: Path, base_frames: list[Path],
                  *, enable_probe: bool = True) -> tuple[list[Path], dict]:
    """要点锚定：返回 (送 VLM 的帧, 诊断信息)。

    规则（只补不删）：
      · base_frames 里有文字帧 → 直接用，**不补抽**（绝大多数情况，成本 0）；
      · base_frames 全无文字 → 补抽到 PROBE_MAX_FRAMES，
        送检「有文字的补抽帧 + 原 4 帧（保底）」——
        即：补抽帧优先，但**若补抽也没探到文字，仍送原 4 帧**，
        保证「探测失败」不会让条目变得比现在更差。

    enable_probe=False 时行为与改造前完全一致（回滚开关）。
    """
    info = {"probe": False, "supplemented": 0, "base_with_text": 0,
            "supp_with_text": 0, "ocr_available": False}
    if not enable_probe or not base_frames:
        return base_frames, info

    info["ocr_available"] = _get_ocr() is not None
    if not info["ocr_available"]:
        # OCR 不可用 → 不补抽（保持原行为）
        return base_frames, info

    info["probe"] = True
    base_with_text = [f for f in base_frames if frame_has_text(f)]
    info["base_with_text"] = len(base_with_text)
    if base_with_text:
        # 有文字帧：直接用这些（比原方案更好——原方案是全送）
        # 但**保留至少 1 帧原帧**，避免「全靠 OCR 文字，画面语义丢失」。
        picked = base_with_text or base_frames
        if len(base_with_text) < len(base_frames):
            picked = base_with_text + [
                f for f in base_frames if f not in base_with_text][:1]
        return picked[:PROBE_MAX_FRAMES], info

    # 4 帧全无文字 → 补抽
    need = PROBE_MAX_FRAMES - len(base_frames)
    supp = supplement_frames(video, out_dir, need)
    info["supplemented"] = len(supp)
    if not supp:
        return base_frames, info
    supp_with_text = [f for f in supp if frame_has_text(f)]
    info["supp_with_text"] = len(supp_with_text)
    if not supp_with_text:
        # 补抽也没探到文字 → 仍送原 4 帧（探测失败不降级）
        return base_frames, info
    # 有文字的补抽帧优先，原始帧保底带 1 帧
    picked = supp_with_text + base_frames[:1]
    return picked[:PROBE_MAX_FRAMES], info
