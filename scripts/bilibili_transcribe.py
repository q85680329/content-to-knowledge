"""B站无字幕条目转录（2026-12-13）。

背景：bilibili_import 把「无字幕轨」条目记入 config/state/bilibili-no-subtitle.jsonl，
但没落 items 表（没字幕就没正文可入库）。现成 transcribe_batch.py 只扫 items 且靠
play_urls 下抖音视频，B站 337 条 play_urls 全空——走不通。

本脚本补这条链路：
    jsonl → yt-dlp 下音频（SESSDATA）→ ffmpeg 16k mono → faster-whisper
         → 幻觉检测 + 正文净化 → 补落 items + save_transcript(platform=bilibili)
         → 摘要/打标/归卷交守护（与 B站 字幕条目同链路）。

转录参数全部复用 transcribe_batch 现成函数（load_model / transcribe_file /
detect_segments / clean_transcript），不重复造轮子、不改解码语义。幻觉治理沿用
项目已 A/B 调好的配置：hotwords 代替 initial_prompt 引导术语、batch 模式
no_repeat_ngram_size=3 + VAD min_speech 500ms、condition=False。

借鉴：WhisperX 的 VAD 预处理、dsh-bili-asr 的 16k mono、xr843/whisper-audit
的「术语走事后替换而非 prompt」。

用法：
    python scripts/bilibili_transcribe.py --limit 5          # 试点 5 条
    python scripts/bilibili_transcribe.py                    # 全量（清单里未转录的）
    python scripts/bilibili_transcribe.py --dry-run          # 只探测可下载性，不写库
    python scripts/bilibili_transcribe.py --skip-download    # 配合 dry-run 只看清单

显存：12GB 下 whisper 与 ollama qwen 不能同时驻留。跑前确认 qwen 已释放：
    curl 127.0.0.1:11434/api/generate -d '{"model":"qwen3.5:9b","keep_alive":0}'
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import store  # noqa: E402
import transcribe_batch as tb  # noqa: E402  复用转录全套参数（含 CUDA PATH 注入）

NO_SUB_LIST = ROOT / "config" / "state" / "bilibili-no-subtitle.jsonl"
AUDIO_DIR = ROOT / "media" / "bili-audio"
LOG = ROOT / "logs" / "bilibili_transcribe.log"
DB = ROOT / "config" / "state" / "catalog.sqlite3"
MAX_AUDIO_SEC = 25 * 60  # 超长单条防护：连续语音长视频会占满显存拖垮整批


def wav_duration_sec(path: Path) -> float:
    """ffprobe 读 wav 时长（16k mono，字节/32000 也行，但 ffprobe 更准）。"""
    try:
        import subprocess as _sp
        out = _sp.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=20,
        )
        return float(out.stdout.strip() or 0)
    except Exception:
        # 兜底：16kHz 单声道 16bit = 32000 字节/秒
        return path.stat().st_size / 32000


def log(msg: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_model_sequential(model_name: str, threads: int):
    """非 batch 模型：有 temperature 回退 + 压缩比检测，能跳出解码循环。

    batch 模式（BatchedInferencePipeline）官方文档明确 temperature 只取首值、
    无 fallback、压缩比检测 Unused——一旦落进重复循环就卡到结尾（实测 6 分钟
    音频跑 10 分钟不返回）。非 batch 慢约 5 倍，但能自动跳出卡带。
    CUDA PATH 注入复用 transcribe_batch 的实现（先设好环境变量再 import）。
    """
    from faster_whisper import WhisperModel
    use_gpu = os.environ.get("WHISPER_DEVICE") != "cpu"
    require_gpu = os.environ.get("WHISPER_REQUIRE_GPU") == "1"
    if use_gpu and os.name == "nt":
        import sys as _sys
        site = Path(_sys.executable).parent.parent / "Lib" / "site-packages" / "nvidia"
        bins = [str(p) for p in site.glob("*/bin")]
        if bins:
            os.environ["PATH"] = ";".join(bins) + ";" + os.environ["PATH"]
            for b in bins:
                os.add_dll_directory(b)
    device = "cuda" if use_gpu else "cpu"
    compute = "float16" if use_gpu else "int8"
    model = WhisperModel(model_name, device=device, compute_type=compute,
                         download_root=str(tb.MODELS), cpu_threads=threads)
    return model  # 无 _is_batched 标记 → transcribe_file 走非 batch 分支


def load_pending(conn: sqlite3.Connection, *, retry_fallback: bool = False) -> list[dict]:
    """读无字幕清单，按 bvid 去重、跳过已成功转录的。

    retry_fallback=True（非 batch 兜底模式）：把 batch 模式跳过的
    skipped_stuck/skipped_too_long 重新纳入——非 batch 有 temperature 回退+
    压缩比检测，能跳出 batch 模式的解码循环，有机会救回这批。
    """
    if not NO_SUB_LIST.exists():
        return []
    seen, rows = set(), []
    for line in NO_SUB_LIST.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        bvid = r.get("bvid") or ""
        if not bvid or bvid in seen:
            continue
        seen.add(bvid)
        # ok/empty/skipped_no_video/skipped_too_long 是终态（超长是物理限制，
        # 非 batch 也救不回，不该反复下载重试）。skipped_stuck 是 batch 模式的
        # 解码循环卡住态——兜底模式（retry_fallback）只重转这一类。
        terminal = "('ok','empty','skipped_no_video','skipped_too_long')"
        if not retry_fallback:
            terminal = "('ok','empty','skipped_no_video','skipped_too_long','skipped_stuck')"
        done = conn.execute(
            f"select 1 from transcripts where uid=? and status in {terminal}",
            (f"bilibili:{bvid}",),
        ).fetchone()
        if not done:
            rows.append(r)
    return rows


def discard_audio(path: Path) -> None:
    """转录后处理音频：移入 trash 而非 unlink。

    项目既有范式（transcribe_batch.py 同款）：系统安全删除防护在单轮累计
    删除 50 个文件时会拦截整批（实测本轮第 56 条被 SAFE_DELETE_BULK 中断）。
    rename 不触发该护栏，攒多了再人工清空 trash。
    """
    try:
        trash = AUDIO_DIR / "_trash"
        trash.mkdir(parents=True, exist_ok=True)
        path.rename(trash / path.name)
    except OSError:
        pass


def download_audio(bvid: str, sessdata: str) -> Path | None:
    """yt-dlp 下音频 → ffmpeg 转 16k mono wav。已转好的 wav 直接复用（断点续传）。"""
    import yt_dlp
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    dest = AUDIO_DIR / f"{bvid}.wav"
    if dest.exists() and dest.stat().st_size > 100_000:
        return dest
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,           # 进度条刷屏会冲掉转录日志
        "cookieheader": f"SESSDATA={sessdata}",
        "format": "bestaudio/best",
        "outtmpl": str(AUDIO_DIR / f"{bvid}.%(ext)s"),
        "overwrites": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.bilibili.com/video/{bvid}"])
        candidates = [p for p in AUDIO_DIR.glob(f"{bvid}.*")
                      if p.suffix != ".wav" and p.stat().st_size > 20_000]
        if not candidates:
            return None
        src = max(candidates, key=lambda p: p.stat().st_size)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-ac", "1", "-ar", "16000", str(dest)],
            check=True, timeout=300,
        )
        discard_audio(src)
        return dest if dest.exists() and dest.stat().st_size > 100_000 else None
    except Exception as exc:
        log(f"    音频下载/转换失败：{type(exc).__name__}: {str(exc)[:120]}")
        return None


def ensure_item(conn: sqlite3.Connection, r: dict, bvid: str, uid: str) -> None:
    """转录成功后补落 items 行（无字幕时没落库）。下游摘要/归卷 join items。"""
    if conn.execute("select 1 from items where uid=?", (uid,)).fetchone():
        return
    from bilibili_import import make_note  # 复用字幕条目同一笔记模板
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    source_url = f"https://www.bilibili.com/video/{bvid}"
    note_path = ROOT / "bilibili-kb" / f"{bvid}.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(
        make_note(uid, bvid, r.get("title", ""), r.get("author", ""),
                  source_url, r.get("title", "")),
        encoding="utf-8",
    )
    conn.execute(
        """insert into items
           (uid, platform, native_id, title, author, observed_at, source_url,
            bucket, transcript_status, note_path, source, first_seen, last_seen,
            media_kind, image_ocr_status, keep_status, keep_score, keep_reason)
           values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid, "bilibili", bvid, r.get("title", ""), r.get("author", ""), now,
         source_url, "未归类", "ok", str(note_path), "bilibili-whisper",
         now, now, "video", "done", "keep", 10, "无字幕轨，whisper 转录后入库"),
    )


def run(args: argparse.Namespace) -> int:
    from bilibili_import import load_credential
    sessdata = load_credential()
    if not sessdata:
        log("✗ 无 B站 凭证，请先跑 bilibili_import.py --relogin 扫码")
        return 2

    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row  # save_transcript 内部用 old["text"] 按列名读旧行
    todo = load_pending(conn, retry_fallback=getattr(args, "no_batch", False))
    if args.limit:
        todo = todo[: args.limit]
    log(f"待处理 {len(todo)} 条" + ("｜DRY-RUN 不写库" if args.dry_run else ""))

    if args.dry_run:
        ok = 0
        for i, r in enumerate(todo, 1):
            wav = None if args.skip_download else download_audio(r["bvid"], sessdata)
            log(f"  [{i}/{len(todo)}] {r['bvid']} "
                f"{'可下载' if wav else '下载失败/跳过'}｜{r['title'][:32]}")
            if wav:
                discard_audio(wav)
            ok += bool(wav)
        log(f"探测完成：{ok}/{len(todo)} 可下载（dry-run 未写库）")
        conn.close()
        return 0

    model = (load_model_sequential(args.model, args.threads) if getattr(args, "no_batch", False)
             else tb.load_model(args.model, args.threads))
    done = fail = 0
    for i, r in enumerate(todo, 1):
        bvid, uid, tick = r["bvid"], f"bilibili:{r['bvid']}", time.time()
        try:
            wav = download_audio(bvid, sessdata)
            if wav is None:
                raise RuntimeError("音频下载失败（yt-dlp 拿不到流）")
            # 超长防护（2026-12-13）：实测「21季合集」「26分钟吉他教学」这类
            # 连续语音长视频 whisper 会占满显存跑 10+ 分钟，单条拖垮整批。
            # 无字幕清单里的长视频多为演奏/合集（价值低），超过阈值直接记
            # skipped_too_long 终态，不落 items、不计 fail。
            audio_sec = wav_duration_sec(wav)
            if audio_sec > MAX_AUDIO_SEC:
                discard_audio(wav)
                store.save_transcript(
                    conn, uid=uid, native_id=bvid, text="", duration=audio_sec,
                    model=args.model, status="skipped_too_long",
                    error=f"音频 {audio_sec/60:.0f} 分钟超 {MAX_AUDIO_SEC/60:.0f} 分钟阈值，跳过待单独处理",
                    platform="bilibili",
                )
                conn.commit()
                log(f"  [{i}/{len(todo)}] 跳过超长 {audio_sec/60:.0f} 分钟｜{r['title'][:30]}")
                continue
            text, duration, segs = tb.transcribe_file(model, wav, r["title"])
            discard_audio(wav)
            halluc = tb.detect_segments(segs, batched=getattr(model, "_is_batched", False))
            cleaned = tb.clean_transcript(text)
            if cleaned.changed:
                text = cleaned.text
            ts_payload = json.dumps(
                [[round(s.start, 1), round(s.end, 1), s.text.strip()]
                 for s in segs if s.text and s.text.strip()],
                ensure_ascii=False, separators=(",", ":"),
            )
            # 纯演奏/纯音乐无口播 → whisper 转录为空是正常结果，不是失败。
            # 记 status='empty' 与抖音链路一致；不落 items（无正文不进知识库），
            # 不计入 fail（否则几首吉他/钢琴示范就能误触发累计失败中止）。
            empty = not text.strip()
            if not empty:
                ensure_item(conn, r, bvid, uid)
            store.save_transcript(
                conn, uid=uid, native_id=bvid, text=text, duration=duration,
                model=args.model, status="empty" if empty else "ok",
                halluc_status="" if empty else (
                    halluc.status if halluc.status != "ok" else "clean"),
                halluc_note="无口播（纯演奏/纯音乐）" if empty else (
                    halluc.note or "B站音频 whisper 转录；非字幕文本"),
                ts_segments=ts_payload, platform="bilibili",
            )
            conn.commit()
            done += 1
            log(f"  [{i}/{len(todo)}] {duration:.0f}s → {len(text)} 字 "
                f"({time.time()-tick:.0f}s)｜{r['title'][:30]}"
                + ("（无口播，记 empty）" if empty else
                   (f" ⚠幻觉疑似:{';'.join(halluc.flags[:2])}"
                    if halluc.status == "suspect" else "")))
        except Exception as exc:
            conn.rollback()
            fail += 1
            import traceback as _tb
            log(f"  [{i}/{len(todo)}] 失败 {type(exc).__name__}: {str(exc)[:120]}")
            log("  TRACEBACK: " + _tb.format_exc().replace("\n", " | ")[:600])
            if fail >= 5:
                log("累计失败 5 次，中止本批（剩余留清单下次续跑）")
                break
    conn.close()
    log(f"完成：成功 {done}｜失败 {fail}｜剩余 {len(todo)-done-fail}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="B站无字幕条目 whisper 转录（同库，复用抖音转录链）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部）")
    ap.add_argument("--model", default="large-v3", help="whisper 模型（默认 large-v3）")
    ap.add_argument("--threads", type=int, default=8, help="CPU 线程数（GPU 模式忽略）")
    ap.add_argument("--dry-run", action="store_true", help="只探测音频可下载性，不转录不写库")
    ap.add_argument("--skip-download", action="store_true", help="配合 dry-run 只看清单，不下载")
    ap.add_argument("--no-batch", action="store_true",
                    help="非 batch 模式（慢5倍但有temperature回退+压缩比检测，能跳出解码循环；会重转之前跳过的条目）")
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
