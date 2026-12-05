#!/usr/bin/env python
"""large-v3 vs small A/B 对比：同一条音频分别转录，比耗时与文本差异。

用法：python scripts/ab_test_models.py <media1.mp4> [media2.mp4 ...]
输出：output/ab-test-<时间>.md（含耗时、字数、文本 diff 比例）
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("HF_HUB_CACHE", str(ROOT / "models"))
# Q64：离线开关统一到 core.offline（此前 3 处各写各的，漏一处就可能挂网）
sys.path.insert(0, str(ROOT))
from core.offline import apply_offline  # noqa: E402

apply_offline()

OUT_DIR = ROOT / "output"


def transcribe(model_name: str, path: Path) -> tuple[str, float]:
    from faster_whisper import WhisperModel

    # Windows 下 pip 装的 CUDA 库不在系统 PATH，须注册（同 transcribe_batch.load_model）
    if os.name == "nt":
        site = Path(sys.executable).parent.parent / "Lib" / "site-packages" / "nvidia"
        bins = [str(p) for p in site.glob("*/bin")]
        if bins:
            os.environ["PATH"] = ";".join(bins) + ";" + os.environ["PATH"]
            for b in bins:
                os.add_dll_directory(b)

    model = WhisperModel(model_name, device="cuda", compute_type="float16")
    tick = time.time()
    segments, info = model.transcribe(
        str(path), language="zh", vad_filter=True, beam_size=1,
    )
    parts = [seg.text.strip() for seg in segments]
    elapsed = time.time() - tick
    return "".join(parts), elapsed


def main() -> int:
    media = [Path(p) for p in sys.argv[1:]]
    if not media:
        print("用法: ab_test_models.py <media.mp4> [...]")
        return 1
    OUT_DIR.mkdir(exist_ok=True)
    lines = [f"# large-v3 A/B 对比（{datetime.now():%m-%d %H:%M}）\n"]
    for path in media:
        lines.append(f"## 样本：{path.name}（{path.stat().st_size/1e6:.1f} MB）\n")
        texts: dict[str, str] = {}
        for model_name in ("small", "large-v3"):
            text, elapsed = transcribe(model_name, path)
            texts[model_name] = text
            # 实时倍率粗算：音频时长未知，用文件大小粗估不可靠，直接报秒
            lines.append(f"- **{model_name}**：{len(text)} 字，耗时 {elapsed:.0f}s")
        ratio = SequenceMatcher(None, texts["small"], texts["large-v3"]).ratio()
        lines.append(f"- 文本相似度（SequenceMatcher）：**{ratio:.1%}**")
        lines.append("")
        lines.append(f"<details><summary>large-v3 文本前 400 字</summary>\n")
        lines.append(f"```\n{texts['large-v3'][:400]}\n```\n</details>\n")
        lines.append(f"<details><summary>small 文本前 400 字</summary>\n")
        lines.append(f"```\n{texts['small'][:400]}\n```\n</details>\n")

    out = OUT_DIR / f"ab-test-{datetime.now():%Y%m%d-%H%M}.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写入 {out}")
    print("\n".join(lines[:14]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
