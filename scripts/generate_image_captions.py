#!/usr/bin/env python
"""无字图视觉描述：OCR 提不出字的图集用 qwen3.5:9b vision 生成画面描述。

写入 items.ocr_text（前缀 [画面描述]），让壁纸/穿搭/设计类图文可检索。
幂等：只处理 image_ocr_status='done' 且 ocr_text 为空的条目。

用法：python scripts/generate_image_captions.py [--limit 10]
"""

from __future__ import annotations

import argparse
import base64
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
HOST = "http://127.0.0.1:11434"

PROMPT = """这是同一个抖音图文帖子的图片。请用一两句话（不超过80字）描述这套图的整体画面内容：它是什么类型的东西、主要画面/主体是什么、有什么值得记住的视觉信息。直接输出描述正文，不要任何前缀和解释。"""


def load_image(path: Path) -> bytes:
    """统一转成真 JPEG（库里不少 WebP 伪装成 .jpg）并限制边长，控制 token 数。"""
    from io import BytesIO

    from PIL import Image

    image = Image.open(path).convert("RGB")
    if max(image.size) > 1024:
        ratio = 1024 / max(image.size)
        image = image.resize((int(image.width * ratio), int(image.height * ratio)))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def call_vision(native_id: str, images: list[bytes]) -> str:
    payload = {
        "model": "qwen3.5:9b",
        "messages": [
            {
                "role": "user",
                "content": PROMPT,
                "images": [base64.b64encode(b).decode() for b in images],
            }
        ],
        "stream": False,
        "think": False,
        # 图片每张最多 1040 token（实测：resize 到长边 1024 的正方形最贵，
        # 宽幅反而便宜）。3 张 ≈ 3120 token，加 prompt 与输出余量取 4096。
        # 原 16384 属于纯浪费——qwen3.5 混合架构 KV 32KB/token，
        # 16384 要 512MB，4096 只要 128MB。
        "options": {"temperature": 0.3, "num_predict": 150, "num_ctx": 4096},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        data = json.loads(response.read().decode("utf-8"))
    return ((data.get("message") or {}).get("content", "") or "").strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT uid, native_id, title FROM items "
        "WHERE image_ocr_status='done' AND (ocr_text='' OR ocr_text IS NULL) "
        "ORDER BY observed_at DESC"
    ).fetchall()
    if args.limit:
        rows = rows[: args.limit]
    print(f"待生成画面描述：{len(rows)} 条")

    ok = fail = 0
    for index, row in enumerate(rows, 1):
        folder = MEDIA / "douyin" / row["native_id"]
        files = sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.jpeg")) \
            + sorted(folder.glob("*.png"))
        if not files:
            print(f"  [{index}/{len(rows)}] {row['native_id']} 无本地图片，跳过")
            fail += 1
            continue
        try:
            # 最多给 3 张，避免上下文过长；PIL 统一转真 JPEG
            images = [load_image(f) for f in files[:3]]
            caption = call_vision(row["native_id"], images)
            if not caption:
                raise ValueError("空回复")
            conn.execute(
                "update items set ocr_text=? where uid=?",
                ("[画面描述] " + caption, row["uid"]),
            )
            conn.commit()
            ok += 1
            print(f"  ✓ [{index}/{len(rows)}] {row['title'][:26]} → {caption[:40]}…")
        except Exception as exc:
            fail += 1
            print(f"  ✗ [{index}/{len(rows)}] {row['title'][:26]} → {type(exc).__name__}: {str(exc)[:60]}")

    print(f"\n完成：成功 {ok}，失败 {fail}")
    conn.close()
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main())
