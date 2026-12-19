#!/usr/bin/env python
"""视频关键帧 OCR：whisper 只拿到口播，PPT/教程类视频的画面信息（参数、
代码、步骤列表）全丢了。用 ffmpeg 场景检测抽关键帧，交给 qwen3.5:9b vision
读画面内容，写回 items.ocr_text（前缀 [关键帧]），让"43 种画风参数"这类
视频可检索。

抽帧策略：
1. ffmpeg 场景检测（阈值 0.25），最多取 4 帧——捕捉换页/切屏
2. 一帧都检不出来（纯口播坐播）→ 退化为均匀采 3 帧（10%/50%/90%）

优先级：转录字数少的先处理（empty/极短 ≈ 信息在画面上）。
幂等：items.keyframe_status，五种值——'' 待处理 / done 完成 /
missing 视频文件不在了 / no_media 有地址但下载失败 / failed 处理失败。
另有 no_visual：**视频本身没有画面**（纯音频，抖音音乐与图文类常见），
终态不可重试；与 failed（技术故障，可重试）必须分开，否则纯音频条目
会永远挂在「失败」里，每次重试都白跑（实测 4 条）。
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
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from core import keyframe_pick as _kp  # noqa: E402  R267 要点锚定选帧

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
# 同一条最多重试几次。用「已有失败留痕行数」计数，不必为它加 schema 列
# （加列要升 SCHEMA_VERSION，而守护进程还持有旧版本号，会把 user_version
# 写回去——改 schema 必须同时重启守护，不能在这里顺手做）。
MAX_ATTEMPTS = 3
_FAIL_MARK = "[关键帧失败]"


def strip_failure_notes(text: str) -> str:
    """去掉失败留痕行，只留真实内容。

    失败原因原本直接拼在 ``ocr_text`` 尾部，重试再失败就再拼一条——实测
    出现过同一条 ``[关键帧失败] ValueError: 抽帧为空`` 重复两次。更糟的是
    这行会被当成画面文字计入证据（``core.evidence.ocr_evidence_chars``
    已改为剔除，但这里也要保证不累积）。
    """
    kept = [ln for ln in (text or "").splitlines()
            if not ln.strip().startswith(_FAIL_MARK)]
    return "\n".join(kept).strip()


def strip_keyframe_block(text: str) -> str:
    """去掉**旧的 [关键帧] 段**，保留段外的其它内容。

    【为什么必须有】R267 实测复现：原实现把新 caption 直接追加到旧
    ``ocr_text`` 后面（``existing + "\\n" + merged``），而 ``existing``
    里已经含有上一轮的 ``[关键帧]`` 段 → **每重跑一次就多累积一段**：

        第 1 次重跑后段数: 2
        第 2 次重跑后段数: 3

    生产库当前 3122 条全是「首次处理」，所以零条有多段（实测段数分布
    ``{1: 3122}``）——但这是**运气不是设计**：任何重跑（``--retry-failed``、
    将来重跑已 done 的条目）都会立刻污染。

    污染的后果不只是难看：
      · ``items.ocr_text`` 变长 → ``evidence_fp`` 指纹变 → 触发全库重判；
      · 重复的「画面」叙述会被重复计入证据字数，**虚增证据量**；
      · 卷面出现同一段文字重复 N 次，读者无法判断哪句是真的。

    边界安全性：实测 3122 条含 ``[关键帧]`` 的条目**全部**是「纯关键帧」
    （``ocr_text.strip().startswith('[关键帧]')``，前面无其它内容），
    所以按块删除不会误伤图文条目的真 OCR 文本。段外内容仍原样保留。
    """
    if not text or "[关键帧]" not in text:
        return (text or "").strip()
    head, _, _tail = text.partition("[关键帧]")
    # head 是第一段 [关键帧] 之前的内容（实测恒为空，保留是为了防御）
    return head.strip()


def failure_count(text: str) -> int:
    """这条已经失败过几次（失败留痕行数）。"""
    return sum(1 for ln in (text or "").splitlines()
               if ln.strip().startswith(_FAIL_MARK))

PROMPT = """这些是同一个抖音视频不同时间点的关键帧。请输出两部分：
1)「画面」：一两句话说明这是什么内容（教程界面/参数表/代码/PPT/实物演示…）；
2)「文字」：如果画面上出现文字（标题、参数、步骤、代码、菜单项、字幕要点），逐条原样读出，最多 8 条；没有文字则写"无"。
直接输出，不要解释。"""

# 生产链路（守护 subprocess 每轮调用）只产出自由文本 caption 写进 items.ocr_text，
# 形状一改就会直接改卷内容，所以这里**不套 JSON Schema、不提候选帧数、不提预算**。
# A+B 结构化试点走 scripts/pilot_structured_ocr.py（core.schema_llm.chat_json 的
# images 分支），两者并存、互不覆盖，见 docs/structured-ocr-design.md §2/§4/§7。
# 300 / 6144 是按 MAX_FRAMES=4 静态标定的；候选帧提到 8~12 属 A1#9 待拍板，
# 届时连同 check_toolchain.py 的 INPUT_BUDGET_TOKENS 一起改，避免 C1 误报。
VLM_OPTIONS = {"temperature": 0.3, "num_predict": 300, "num_ctx": 6144}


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


# 下载兜底参数与 scripts/transcribe_batch.download_one 保持一致
# （两处必须同步改：单次 urlopen timeout 只管单次读，慢速吐数据会无限挂）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
MAX_VIDEO_BYTES = 300 * 1024 * 1024
DOWNLOAD_DEADLINE = 120


def download_video(urls: list[str], dest: Path) -> int:
    """按 play_urls 顺序试下载，成功返回字节数。

    2026-12-08 新增：本地媒体已随 _trash 归档清理（待处理 1092 条里只剩 14 条
    有文件），没有这一步就只剩「标 missing 放弃」一条路。地址会过期（12-04
    签发的实测 403），所以下载失败**不能**标 missing 终态，由调用方区分。

    实现与 transcribe_batch.download_one 同源（分块读 + 总量/总时长兜底），
    不直接 import 是为了避免把 whisper 那一串重依赖拖进守护子进程。
    """
    for url in urls:
        try:
            request = urllib.request.Request(
                url, headers={"Referer": "https://www.douyin.com/", "User-Agent": UA})
            buf = bytearray()
            started = time.time()
            with urllib.request.urlopen(request, timeout=30) as response:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > MAX_VIDEO_BYTES:
                        buf.clear()
                        break
                    if time.time() - started > DOWNLOAD_DEADLINE:
                        buf.clear()
                        break
            if len(buf) > 20000:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(bytes(buf))
                return len(buf)
        except Exception:  # noqa: BLE001  单个地址失败换下一个
            continue
    return 0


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


def has_video_stream(video: Path) -> bool:
    """ffprobe 查有没有视频流。

    抖音的「音乐 / 图文」类下载下来常常**只有音频流**（装在 .mp4 容器里），
    ffmpeg 抽帧会报 ``Output file does not contain any stream``。这类条目
    永远抽不出帧，必须和「有画面但抽帧失败」分开：

      no_visual  内容本身没有画面 → 终态，不该重试
      failed     有画面但抽帧/识别失败 → 技术故障，可重试

    实测 9 条 failed 里 4 条是纯音频：它们被标成 failed 后既不会被重试
    （默认不捡 failed），又永远「没做完」，是纯噪音。
    探测本身失败时返回 True，让抽帧自己报错——不能因为探测失误就判死。
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "json", str(video)],
            capture_output=True, text=True, timeout=30)
        streams = json.loads(out.stdout or "{}").get("streams", [])
        return any(s.get("codec_type") == "video" for s in streams)
    except Exception:  # noqa: BLE001
        return True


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
        "options": VLM_OPTIONS,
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
    - 'missing'：视频文件不在且**没有可用地址**，终态（留痕以便不再重复找）
    - 'no_media'：有地址但下载失败（403/超时/超限），**可重试终态**
      （2026-12-08 新增：原实现一律标 missing 终态，而 CDN 地址会过期，
       把「地址过期」和「视频真没了」混为一个不可逆结论，等于永久放弃）
    - 'failed'：处理失败，留痕终态（不阻塞整体进度，可 --retry-failed 重拾）

    【2026-12-08 修两个闸门】
    ① 去掉「keep_status 不等于 drop」的闸门：A17 切换后全库 keep_status 变 drop，
       该闸门让本函数从 396 条候选变成 **0 条**——视频帧 OCR 自 A17 起
       静默停摆（守护每轮判「无进展」但不报错）。历史生产字段不作闸门
       （全库 426 条 core/keep + keep_status=drop 合法先例）。
       改为 `decision_layer != 'excluded'`：排除的（游戏/硬推销）不浪费 GPU。
    ② 去掉 `transcript_status = 'ok'`：无口播/转录失败的视频**恰恰是**画面
       信息最需要补的（用户点名的吉他教学多在此列）。原来只做转录成功的，
       等于把最该做的挡在门外。
    """
    sql = """
        select i.uid, i.native_id, i.title, i.ocr_text, i.play_urls,
               i.keyframe_status, t.chars, i.decision_layer
        from items i left join transcripts t on t.uid = i.uid
        where i.media_kind = 'video'
          and i.decision_layer != 'excluded'
    """
    if retry_failed:
        # 重试模式：捡失败的，以及地址过期/下载失败的（no_media）
        sql += " and i.keyframe_status in ('failed', 'no_media')"
    else:
        # 默认：只捡还没做过的。failed 不再自动重拾——否则一条坏数据
        # 会让守护每轮都重跑它，永远「无进展」。
        sql += " and (i.keyframe_status = '' or i.keyframe_status is null)"
    if not process_all:
        sql += " and coalesce(t.chars, 0) < 150"
    # review/hold 优先：未定夺的条目最需要补证据才能判
    sql += " order by (i.decision_layer = 'review') desc," \
           " coalesce(t.chars, 0) asc, i.uid"
    if limit:
        sql += f" limit {int(limit)}"
    rows = conn.execute(sql).fetchall()
    if retry_failed:
        # 失败过 MAX_ATTEMPTS 次的就不再捡：一条永远失败的数据（视频真损坏）
        # 会被每轮重试一遍，白占 GPU 还让守护「无进展」空转。
        # no_media 不设限——它是「地址过期」，重新扫码拿新地址后多半能成。
        rows = [r for r in rows
                if r["keyframe_status"] != "failed"
                or failure_count(r["ocr_text"]) < MAX_ATTEMPTS]
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="视频关键帧 OCR")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--all", action="store_true", help="处理全部视频，不限转录字数")
    parser.add_argument("--retry-failed", action="store_true",
                        help="重新处理之前失败的条目（默认不重拾 failed）")
    parser.add_argument("--no-probe", action="store_true",
                        help="关闭要点锚定探测（回滚开关：行为回到改造前）")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)
    rows = pick_items(conn, args.limit, args.all, args.retry_failed)
    scope = "（全部）" if args.all else f"（转录<{SHORT_CHARS}字优先）"
    if args.retry_failed:
        scope = "（重试失败条目）"
    print(f"待处理关键帧：{len(rows)} 条{scope}", flush=True)

    ok = fail = missing = no_visual = 0
    downloaded = 0
    for index, row in enumerate(rows, 1):
        video = find_video(row["native_id"])
        if video is None:
            # 本地没有 → 用 play_urls 现下（地址可能过期，过期就是下不到）
            try:
                urls = json.loads(row["play_urls"] or "[]")
            except (ValueError, TypeError):
                urls = []
            if urls:
                dest = MEDIA / f"{row['native_id']}.mp4"
                size = download_video(urls, dest)
                if size:
                    video = dest
                    downloaded += 1
                    print(f"  ↓ [{index}/{len(rows)}] {row['title'][:26]} "
                          f"已下载 {size >> 20}MB", flush=True)
        if video is None:
            # 有地址但下不下来 → no_media（可重试，地址可能只是过期了）
            # 连地址都没有 → missing（真没了）
            status = "no_media" if (row["play_urls"] or "").strip() not in ("", "[]") else "missing"
            conn.execute(
                "update items set keyframe_status=? where uid=?", (status, row["uid"])
            )
            conn.commit()
            missing += 1
            print(f"  - [{index}/{len(rows)}] {row['title'][:26]} 无可用视频，标记 {status}",
                  flush=True)
            continue
        # 没画面就别抽了：纯音频条目抽帧必定失败，标 failed 会变成
        # 一条永远重试、永远失败的噪音（实测 4 条）。
        if not has_video_stream(video):
            conn.execute(
                "update items set keyframe_status='no_visual' where uid=?",
                (row["uid"],),
            )
            conn.commit()
            no_visual += 1
            print(f"  ~ [{index}/{len(rows)}] {row['title'][:26]} 纯音频无画面，标记 no_visual",
                  flush=True)
            continue
        work = Path(tempfile.mkdtemp(prefix="kf-"))
        try:
            frames = extract_frames(video, work)
            if not frames:
                raise ValueError("抽帧为空")
            # R267 要点锚定：先用本地 OCR 探测帧上有没有字，全无则补抽。
            # **只补不删**——实测「有内容但字数少」的 436 条不能删，
            # 删帧会误伤 191 条 core/keep 的判定。
            frames, pick_info = _kp.select_frames(
                video, work, frames, enable_probe=not args.no_probe)
            images = [load_image(f) for f in frames]
            caption = call_vision(images)
            if not caption:
                raise ValueError("空回复")
            # 重试成功时要把上一次的失败留痕清掉，否则卷面会同时出现
            # 「处理失败」与「关键帧内容」，读者无法判断哪句是真的。
            # R267：还要把**旧的 [关键帧] 段**清掉——否则重跑会累积段数
            # （实测每跑一次 +1 段 → 证据虚增 + 指纹变化触发重判）。
            existing = strip_failure_notes(strip_keyframe_block(row["ocr_text"]))
            merged = ("[关键帧] " + caption)
            new_text = (existing + "\n" + merged) if existing else merged
            conn.execute(
                "update items set ocr_text=?, keyframe_status='done' where uid=?",
                (new_text, row["uid"]),
            )
            conn.commit()
            ok += 1
            preview = caption.replace("\n", " ")[:50]
            extra = ""
            if pick_info.get("supplemented"):
                extra = (f"（补抽 {pick_info['supplemented']} 帧，"
                         f"探到文字 {pick_info['supp_with_text']} 帧）")
            print(f"  ✓ [{index}/{len(rows)}] {row['title'][:26]} → {preview}…{extra}",
                  flush=True)
        except Exception as exc:  # noqa: BLE001
            fail += 1
            # 失败必须留痕：否则 keyframe_status 保持空 → 条目永远留在待办
            # 队列 → 守护每轮都判「关键帧无进展」→ 流水线无限空转。
            # 落 'failed' 终态后守护口径把它算作「已尝试」，不阻塞整体进度；
            # 需要重来时用 --retry-failed 显式重拾。
            reason = f"{type(exc).__name__}: {str(exc)[:180]}"
            try:
                # 先清旧留痕再写新的：否则重试几次就堆几行，
                # 既污染卷面又让 failure_count 失去意义。
                conn.execute(
                    "update items set keyframe_status='failed', ocr_text=?"
                    " where uid=?",
                    (f"{strip_failure_notes(strip_keyframe_block(row['ocr_text']))}\n"
                     f"{_FAIL_MARK} {reason}".strip(), row["uid"]),
                )
                conn.commit()
            except sqlite3.Error:
                pass
            print(f"  ✗ [{index}/{len(rows)}] {row['title'][:26]} → {reason}", flush=True)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    print(f"\n完成：成功 {ok}，失败 {fail}，无可用视频 {missing}，"
          f"纯音频无画面 {no_visual}（其中现下 {downloaded}）", flush=True)
    conn.close()
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main())
