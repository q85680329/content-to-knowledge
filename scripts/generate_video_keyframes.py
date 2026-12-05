#!/usr/bin/env python
"""视频关键帧 OCR：whisper 只拿到口播，PPT/教程类视频的画面信息（参数、
代码、步骤列表）全丢了。用 ffmpeg 场景检测抽关键帧，交给 qwen3.5:9b vision
读画面内容，写回 items.ocr_text（前缀 [关键帧]），让"43 种画风参数"这类
视频可检索。

抽帧策略：
1. ffmpeg 场景检测（阈值 0.25），最多取 4 帧——捕捉换页/切屏
2. 一帧都检不出来（纯口播坐播）→ 退化为均匀采 3 帧（10%/50%/90%）

优先级：转录字数少的先处理（empty/极短 ≈ 信息在画面上）。
幂等：items.keyframe_status，'' 待处理 / done 完成 / missing 视频文件不在了
/ failed 处理失败（留痕后可重试，见下）。
媒体文件在 _trash 归档不删除，所以历史视频也能补。

失败留痕（2026-12-04 修复）：
此前处理失败只 print 不落库，keyframe_status 保持空 → 条目永远留在待办
队列 → 守护每轮都判定「关键帧无进展」→ 整条流水线空转到天荒地老。
现在失败落 'failed' 并记录原因，守护口径把 failed 视为「已尝试」，
不再阻塞整体进度；failed 条目仍可被 --retry-failed 重新拾起。

用法：python scripts/generate_video_keyframes.py [--limit 20] [--all]
  默认只处理转录 <150 字的视频；--all 处理全部未做过的视频。
  --retry-failed  重新处理之前失败的条目
"""
from __future__ import annotations

import argparse
import base64
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
TRASH = MEDIA / "_trash"
HOST = "http://127.0.0.1:11434"

SHORT_CHARS = 150     # 转录少于这个字数的视频优先（信息疑似在画面上）
SCENE_THRESHOLD = 0.25
MAX_FRAMES = 4
FALLBACK_FRAMES = 3
JPEG_QUALITY = 80

PROMPT = """这些是同一个抖音视频不同时间点的关键帧。请输出两部分：
1)「画面」：一两句话说明这是什么内容（教程界面/参数表/代码/PPT/实物演示…）；
2)「文字」：如果画面上出现文字（标题、参数、步骤、代码、菜单项、字幕要点），逐条原样读出，最多 8 条；没有文字则写"无"。
直接输出，不要解释。"""


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "keyframe_status" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN keyframe_status TEXT DEFAULT ''")
        conn.commit()


def find_video(native_id: str) -> Path | None:
    """视频可能在 media/ 根、_trash/、_trash/expired-* 归档夹。"""
    candidates = [
        MEDIA / f"{native_id}.mp4",
        TRASH / f"{native_id}.mp4",
    ]
    candidates.extend(sorted(TRASH.glob(f"expired-*/{native_id}.mp4")))
    for path in candidates:
        if path.exists():
            return path
    return None


def probe_duration(video: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
         "-of", "json", str(video)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        return float(json.loads(result.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        return 0.0


def extract_frames(video: Path, out_dir: Path) -> list[Path]:
    """场景检测优先，检不出帧则均匀采样兜底。返回 JPEG 路径列表。"""
    # 1. 场景检测抽帧
    result = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(video),
         "-vf", f"select='gt(scene,{SCENE_THRESHOLD})',scale=720:-2",
         "-frames:v", str(MAX_FRAMES), "-vsync", "vfr",
         str(out_dir / "scene-%02d.jpg")],
        capture_output=True, text=True, timeout=180,
    )
    frames = sorted(out_dir.glob("scene-*.jpg"))
    if len(frames) >= 2:
        return frames[:MAX_FRAMES]

    # 2. 兜底：均匀采样（躲开片头 5% 和片尾 2%）
    duration = probe_duration(video)
    if duration <= 0:
        return frames
    positions = [0.10, 0.50, 0.90][:FALLBACK_FRAMES]
    extracted: list[Path] = []
    for i, pos in enumerate(positions, 1):
        ts = max(0.5, duration * pos)
        out = out_dir / f"uniform-{i:02d}.jpg"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.1f}", "-i", str(video),
             "-frames:v", "1", "-vf", "scale=720:-2", "-q:v", "5", str(out)],
            capture_output=True, text=True, timeout=60,
        )
        if out.exists():
            extracted.append(out)
    return frames[:MAX_FRAMES] + extracted[:FALLBACK_FRAMES - len(frames)]


def load_image(path: Path) -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.open(path).convert("RGB")
    if max(image.size) > 1024:
        ratio = 1024 / max(image.size)
        image = image.resize((int(image.width * ratio), int(image.height * ratio)))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return buffer.getvalue()


def call_vision(images: list[bytes]) -> str:
    payload = {
        "model": "qwen3.5:9b",
        "messages": [{
            "role": "user",
            "content": PROMPT,
            "images": [base64.b64encode(b).decode() for b in images],
        }],
        "stream": False,
        "think": False,
            # 每帧最多 1040 token（实测：resize 到长边 1024 的正方形最贵）。
            # 4 帧 ≈ 4160 token，加 prompt 与 300 输出余量取 6144。
            # 原 16384 纯浪费（KV 512MB → 192MB）。
            "options": {"temperature": 0.3, "num_predict": 300, "num_ctx": 6144},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        data = json.loads(response.read().decode("utf-8"))
    return ((data.get("message") or {}).get("content", "") or "").strip()


def pick_items(conn: sqlite3.Connection, limit: int, process_all: bool,
               retry_failed: bool = False) -> list[sqlite3.Row]:
    """只处理有正文的已转录视频；drop 排除；keep 优先（用户明确想留的先补画面信息）。

    keyframe_status 口径（与 scripts/pipeline_daemon.py 的 count_pending_keyframes
    保持一致）：
    - '' / NULL：待处理
    - 'done'：已完成，终态
    - 'missing'：视频文件不在，终态（留痕以便不再重复找）
    - 'failed'：处理失败，留痕终态（不阻塞整体进度，可 --retry-failed 重拾）
    """
    sql = """
        select i.uid, i.native_id, i.title, i.ocr_text, t.chars
        from items i left join transcripts t on t.uid = i.uid
        where i.media_kind = 'video'
          and i.transcript_status = 'ok'
          and coalesce(i.keep_status, '') != 'drop'
    """
    if retry_failed:
        # 重试模式：只捡之前失败的
        sql += " and i.keyframe_status = 'failed'"
    else:
        # 默认：只捡还没做过的。failed 不再自动重拾——否则一条坏数据
        # 会让守护每轮都重跑它，永远「无进展」。
        sql += " and (i.keyframe_status = '' or i.keyframe_status is null)"
    if not process_all:
        sql += " and coalesce(t.chars, 0) < 150"
    sql += " order by (coalesce(i.keep_status, '') = 'keep') desc," \
           " coalesce(t.chars, 0) asc, i.uid"
    if limit:
        sql += f" limit {int(limit)}"
    return conn.execute(sql).fetchall()


def main() -> int:
    parser = argparse.ArgumentParser(description="视频关键帧 OCR")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--all", action="store_true", help="处理全部视频，不限转录字数")
    parser.add_argument("--retry-failed", action="store_true",
                        help="重新处理之前失败的条目（默认不重拾 failed）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)
    rows = pick_items(conn, args.limit, args.all, args.retry_failed)
    scope = "（全部）" if args.all else f"（转录<{SHORT_CHARS}字优先）"
    if args.retry_failed:
        scope = "（重试失败条目）"
    print(f"待处理关键帧：{len(rows)} 条{scope}", flush=True)

    ok = fail = missing = 0
    for index, row in enumerate(rows, 1):
        video = find_video(row["native_id"])
        if video is None:
            conn.execute(
                "update items set keyframe_status='missing' where uid=?", (row["uid"],)
            )
            conn.commit()
            missing += 1
            print(f"  - [{index}/{len(rows)}] {row['title'][:26]} 视频文件不在，标记 missing", flush=True)
            continue
        work = Path(tempfile.mkdtemp(prefix="kf-"))
        try:
            frames = extract_frames(video, work)
            if not frames:
                raise ValueError("抽帧为空")
            images = [load_image(f) for f in frames]
            caption = call_vision(images)
            if not caption:
                raise ValueError("空回复")
            existing = (row["ocr_text"] or "").strip()
            merged = ("[关键帧] " + caption)
            new_text = (existing + "\n" + merged) if existing else merged
            conn.execute(
                "update items set ocr_text=?, keyframe_status='done' where uid=?",
                (new_text, row["uid"]),
            )
            conn.commit()
            ok += 1
            preview = caption.replace("\n", " ")[:50]
            print(f"  ✓ [{index}/{len(rows)}] {row['title'][:26]} → {preview}…", flush=True)
        except Exception as exc:  # noqa: BLE001
            fail += 1
            # 失败必须留痕：否则 keyframe_status 保持空 → 条目永远留在待办
            # 队列 → 守护每轮都判「关键帧无进展」→ 流水线无限空转。
            # 落 'failed' 终态后守护口径把它算作「已尝试」，不阻塞整体进度；
            # 需要重来时用 --retry-failed 显式重拾。
            reason = f"{type(exc).__name__}: {str(exc)[:180]}"
            try:
                conn.execute(
                    "update items set keyframe_status='failed', ocr_text="
                    "coalesce(ocr_text,'')||? where uid=?",
                    (f"\n[关键帧失败] {reason}", row["uid"]),
                )
                conn.commit()
            except sqlite3.Error:
                pass
            print(f"  ✗ [{index}/{len(rows)}] {row['title'][:26]} → {reason}", flush=True)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    print(f"\n完成：成功 {ok}，失败 {fail}，缺文件 {missing}", flush=True)
    conn.close()
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main())
