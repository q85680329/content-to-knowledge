#!/usr/bin/env python
"""批量转录：刷新播放地址 → 下载 → faster-whisper → 落 transcripts 表。

设计要点
--------
1. 转录文本只进 sqlite 的 transcripts 表，**不回写 douyin-kb/*.md**。
   笔记文件参与 content_sha256，一旦写入转录文本，下次同步会把它误判成
   上游内容变更，整批触发漂移。这是本脚本最重要的一条纪律。
2. 状态记在 items.transcript_status，已 success 的条目不会被重新选中，
   所以随时中断、随时续跑。
3. 播放地址在登录页面内 fetch 详情接口获得，不重新导航，批量取很快；
   但地址有时效，因此「取地址 → 下载」两阶段紧邻，不留长空档。

用法
----
  python scripts/transcribe_batch.py --limit 50 --dry-run
  python scripts/transcribe_batch.py --limit 50
  python scripts/transcribe_batch.py --limit 200 --max-minutes 90
  python scripts/transcribe_batch.py --stats
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone  # Q146 退避到期计算
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "douyin-favorites-to-knowledge" / "src"))

from core import store  # noqa: E402
from core.hallucination import SegmentSignal, detect_segments  # noqa: E402
from core.transcript_clean import clean_transcript  # noqa: E402
from config.settings import load_settings  # noqa: E402  (Q83 配置单入口)

DOWNLOAD_WORKERS = 6  # 并发下载数。抖音 CDN 无明显限流，6 并发实测稳定；调高可能触发风控
# 单个地址的下载兜底（见 download_one）：抖音视频实测 5–40MB，正常 2–10s 下完。
MAX_VIDEO_BYTES = 300 * 1024 * 1024
DOWNLOAD_DEADLINE = 120  # 秒；超时换下一个地址，避免慢速吐数据把整批挂死

# 卡带刹车：禁止同一个 3-gram 连续重复。见 transcribe_file 里的依据说明。
NO_REPEAT_NGRAM = 3

DB = ROOT / "config" / "state" / "catalog.sqlite3"
MEDIA = ROOT / "media"
MODELS = ROOT / "models"

# 信息密度高的分类先转。未归类和购物类靠后。
BUCKET_RANK = {
    "AI与编程": 0,
    "设计与演示": 1,
    "剪辑与拍摄": 2,
    "数码硬件": 3,
    "音乐乐器": 4,
}
GOLD = ("教程", "教学", "方法", "步骤", "手把手", "保姆级", "拆解", "实测",
        "原理", "讲清", "零基础", "指南", "攻略", "技巧", "入门", "必学")

BASE_PROMPT = "以下是普通话口播视频的转写，内容可能涉及人工智能、编程、音乐演奏、数码、穿搭、游戏。"


def _read_hotword_file() -> list[str]:
    path = ROOT / "config" / "hotwords.txt"
    if not path.exists():
        return []
    return [
        w
        for w in (line.strip() for line in
                  path.read_text(encoding="utf-8").splitlines())
        if w and not w.startswith("#")
    ]


def _build_prompt() -> str:
    """全局 initial_prompt：中文引导 + 库内高频专名。

    G8（2026-12-07 三轮 A/B 实测）：
      现状（base+40 词 = 348 字符 ≈242 token）命中 68；
      全量热词改走 hotwords（base 42 字符）命中 65 —— **变差 3**，
        说明热词留在 initial_prompt 里建立的领域语境是有价值的；
      压到库内高频 28 词（236 字符，不超 224 token）命中 67 —— 与现状持平。
    结论：保留 initial_prompt 路线，但词表必须压进 token 预算——
    超限时 initial_prompt 走 previous_tokens，**保留尾部**，
    截掉的正是开头的中文引导；词表越长截得越多，最终会把引导整段丢掉。

    词表顺序即优先级：hotwords.txt 已按库内标题命中频次降序重排。
    """
    words = _read_hotword_file()
    if not words:
        return BASE_PROMPT
    return BASE_PROMPT + "其中英文产品名请保留原名，例如：" + "、".join(words[:PROMPT_WORDS]) + "。"


# 进 initial_prompt 的词数上限：28 词 ≈ 236 字符 ≈ 165 token，留足余量给
# whisper 的 224 token 上限（超限会被截断且截掉的是引导句）。
PROMPT_WORDS = 28

PROMPT = _build_prompt()


def build_prompt_for(title: str, *, use_item_prompt: bool = True) -> str:
    """逐条 per-item 解码偏置（2026-12-07 算法优化）。

    此前 PROMPT 是模块级全局常量：所有视频共用同一份 40 个 AI 产品名热词，
    该条标题里的曲名/型号/工具名根本不在里面。开源 contextual biasing 的
    定义是「每条音频给自己的关键词列表」，faster-whisper 原生支持
    initial_prompt，不需要换模型（这一点此前被误写成「需换模型」）。

    实践约束（联网核实，见 output/self-audit-20261207.md §5）：
      - 只注入用户自己写的标题词，绝不回灌 STT 结果（错误会被固化）；
      - 总长控制在 ~180 字符，长 prompt 会让 whisper 把提示幻听成音频；
      - 无锚点时退回原全局 PROMPT，保证既有行为不变。
    """
    if not use_item_prompt or not title:
        return PROMPT
    from core.semantic_anchor import build_item_prompt
    item = build_item_prompt(title, base=BASE_PROMPT, max_chars=180)
    # 无高置信锚点时 build_item_prompt 原样返回 base → 退回全局热词版
    return item if item != BASE_PROMPT else PROMPT


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- 选条目

def pick_items(conn: sqlite3.Connection, limit: int, bucket: str, native_id: str) -> list[dict]:
    sql = ("select uid, native_id, title, author, bucket, play_urls, play_urls_at from items "
           "where transcript_status = 'not_requested' "
           "and (keep_status is null or keep_status != 'drop') "
           "and not exists (select 1 from transcripts t where t.uid = items.uid "
           "and t.status in ('ok', 'empty', 'skipped_no_video'))")
    params: list[object] = []
    if bucket:
        sql += " and bucket = ?"
        params.append(bucket)
    if native_id:
        sql += " and native_id = ?"
        params.append(native_id)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    def rank(item: dict) -> tuple:
        return (
            BUCKET_RANK.get(item["bucket"], 5),
            0 if any(k in (item["title"] or "") for k in GOLD) else 1,
            -(len(item["title"] or "")),
        )

    rows.sort(key=rank)
    return rows[:limit]


# Q146（2026-12-11）：失败转录的自动重试出口。
# 病根：pick_items 只选 not_requested，failed 是终态——实测 35 条 failed
# 里 32 条 attempts=0、34 条错误文案写明「可重试」，却没有任何自动路径
# 重新捡起它们。项目早有 core.failure_class（三类失败 + 退避 + 上限），
# 但转录链路从未调用——机制缺口不是「没有工具」，是「工具没接线」。
#
# 借鉴：Celery/DLQ 的三态模式（transient 重试、terminal 停车、超限进死信）
# 与 Tenacity 的指数退避。这里不引入队列系统——SQLite 行本身就是队列，
# attempts 列是现成的重试计数（core.store.save_transcript 内递增）。
# 不改 pick_items 的 not_requested 语义（已 grep 全部调用点，避免默认值
# 变更引发别的脚本静默换语义）。
RETRY_MAX_ATTEMPTS = 3   # 与 failure_class.should_retry 默认上限一致


def pick_failed_retries(conn: sqlite3.Connection, limit: int,
                        now: datetime | None = None) -> list[dict]:
    """选出「该重试」的失败转录行，按退避到期时间排序。

    只选 non-terminal（failure_class.should_retry 判定）；终态失败永不重捡，
    否则「视频已删」条目每轮都跑，队列永远排不空（Q50 实测会卡死流水线）。
    退避时长由 core.failure_class.backoff_seconds 给出，基于 transcripts.created_at
    计算「该条目何时到期」——不需要新列，不动 schema。
    """
    from core.failure_class import backoff_seconds, classify_failure, should_retry

    now = now or datetime.now(timezone.utc)
    rows = conn.execute(
        "select t.uid, t.native_id, t.error, t.created_at, t.attempts, i.title, "
        "i.bucket, i.play_urls, i.play_urls_at, i.keep_status "
        "from transcripts t join items i on i.uid=t.uid "
        "where t.status='failed' and coalesce(i.decision_layer,'') != 'excluded' "
        "order by t.created_at"
    ).fetchall()
    out: list[tuple[datetime, dict]] = []
    for r in rows:
        row = dict(r)
        error = row.get("error") or ""
        attempts = int(row.get("attempts") or 0)
        if not should_retry(error, attempts, RETRY_MAX_ATTEMPTS):
            continue
        category = classify_failure(error)
        wait = backoff_seconds(category, attempts + 1)
        created = _parse_utc(row.get("created_at"))
        due = created + timedelta(seconds=wait)
        if due > now:
            continue                      # 退避未到期，下一轮再算
        out.append((due, row))
    out.sort(key=lambda pair: (pair[0], pair[1]["uid"]))
    return [row for _due, row in out[:limit]]


def _parse_utc(value: str | None) -> datetime:
    """兼容 SQLite 存的各种时间串；解析不出来按「早就到期」处理。"""
    if not value:
        return datetime.now(timezone.utc) - timedelta(days=1)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc) - timedelta(days=1)


# ---------------------------------------------------------------- 取地址

async def fetch_urls(items: list[dict], delay: float) -> None:
    """为整批条目取回播放地址，写回 item['play_urls']。

    库内已有地址（sweep_play_urls.py 从收藏列表接口扫回来的）一律直接
    使用，不按时间戳判"过期"——地址是否有效由下载结果裁决（2026-12-04
    修复：详情接口被账号级风控封锁，2 小时窗口曾导致采集超时后每波必败）。
    只有库里没有地址的条目才走浏览器详情接口兜底。
    """
    remaining: list[dict] = []
    used = 0
    for item in items:
        urls: list[str] = []
        if item.get("play_urls"):
            try:
                urls = json.loads(item["play_urls"])
            except Exception:
                urls = []
        if urls:
            # 库内地址一律直接使用（2026-12-04 修复逻辑缺陷）：原先按
            # 2 小时新鲜窗口把"过期"地址全部丢弃、强制走已被账号级风控
            # 封锁的详情接口兜底——地址采集 2 小时后的每一波必然大面积
            # 失败。地址是否有效由下载结果裁决（下载失败 → 阶段二末尾
            # 浏览器二次补取），不靠时间戳猜测。
            item["play_urls"] = urls
            used += 1
        else:
            item["play_urls"] = []
            remaining.append(item)
    log(f"  库内地址直接使用 {used} 条，缺地址 {len(remaining)} 条走详情接口兜底")
    if not remaining:
        return

    from douyin_favorites_knowledge.browser_collector import BrowserCollector

    collector = BrowserCollector()
    await collector.open(headless=True)
    try:
        await collector.navigate()
        if not await collector.authenticated():
            log("!! 登录态失效，无法取播放地址。请先运行 douyin.cmd login")
            return
        for index, item in enumerate(remaining, 1):
            try:
                urls = await collector.refresh_play_urls(item["native_id"])
            except Exception as exc:  # 单条失败不该影响整批
                urls = []
                log(f"  取地址异常 {item['native_id']}: {type(exc).__name__}")
            item["play_urls"] = urls[:2]
            if index % 10 == 0 or index == len(remaining):
                log(f"  取地址 {index}/{len(remaining)}")
            # 每 40 条刷新一次页面：保持 msToken/会话上下文新鲜，
            # 降低被 Argus 风控盯上的概率（2026-12-04）
            if index % 40 == 0 and index < len(items):
                try:
                    await collector.navigate()
                    await asyncio.sleep(4)
                except Exception:
                    pass
            await asyncio.sleep(delay)
    finally:
        await collector.close()


# ---------------------------------------------------------------- 下载

def download_one(urls: list[str], dest: Path) -> int:
    """按顺序试每个地址，成功即返回字节数。

    【2026-12-07】`urlopen(timeout=60)` 只是**单次阻塞读**的超时：服务端
    慢速吐数据时 `response.read()` 会一直挂着（每次 recv 都在 60s 内返回
    一点点，总时长无上限），实测整批 19 分钟只推进 4 条、没有任何报错。
    改成「分块读 + 总时长/总量兜底」，并给每个地址单独计时。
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
                        log(f"      ⚠ 超过 {MAX_VIDEO_BYTES >> 20}MB 上限，放弃该地址")
                        buf.clear()
                        break
                    if time.time() - started > DOWNLOAD_DEADLINE:
                        log(f"      ⚠ 下载超过 {DOWNLOAD_DEADLINE}s 未完成，换下一个地址")
                        buf.clear()
                        break
            if len(buf) > 20000:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(bytes(buf))
                return len(buf)
        except Exception:
            continue
    return 0


# ---------------------------------------------------------------- 转录

def load_model(model_name: str, threads: int):
    from faster_whisper import WhisperModel

    # Windows 下 pip 装的 CUDA 库（nvidia-cublas/cudnn-cu12）不在系统 PATH，
    # 不注册 CTranslate2 就报 cublas64_12.dll 缺失。PATH 注入实测有效。
    use_gpu = os.environ.get("WHISPER_DEVICE") != "cpu"
    # 显式要求 GPU（批处理/守护用）：显存被占时不静默降级到 CPU。
    # 设 WHISPER_REQUIRE_GPU=1 即开启；不设则保留原来的回退行为（兼容）。
    require_gpu = os.environ.get("WHISPER_REQUIRE_GPU") == "1"
    if use_gpu and os.name == "nt":
        site = Path(sys.executable).parent.parent / "Lib" / "site-packages" / "nvidia"
        bins = [str(p) for p in site.glob("*/bin")]
        if bins:
            os.environ["PATH"] = ";".join(bins) + ";" + os.environ["PATH"]
            for b in bins:
                os.add_dll_directory(b)

    device = "cuda" if use_gpu else "cpu"
    compute = "float16" if use_gpu else "int8"
    started = time.time()
    try:
        model = WhisperModel(
            model_name, device=device, compute_type=compute,
            download_root=str(MODELS), cpu_threads=threads,
        )
        log(f"模型 {model_name} 就绪（{device}，{time.time() - started:.1f}s）")
    except Exception as exc:
        if not use_gpu:
            raise
        # 【2026-12-07】这里原来只打一行「回退 CPU」就继续，但 CPU int8 单条
        # 模式实测约 **1 条/9 分钟**（GPU 批量是 8 分钟 19 条，差两个数量级）。
        # 实测事故：ollama 的 qwen3.5:9b 常驻占 5.6GB 显存，whisper 申请
        # CUDA 失败 → 静默降级 → 批次看起来在跑，实际爬了一整夜。
        # 现在把代价写明，并支持 --require-gpu 直接失败退出，避免无声雪崩。
        log(f"⚠ GPU 初始化失败（{type(exc).__name__}: {exc}）")
        log("⚠ 回退 CPU：速度约为 GPU 的 1/50（实测 1 条/9 分钟）")
        log("⚠ 常见原因：显存被别的模型占满（如 ollama 常驻 qwen）。"
            "可执行 curl 127.0.0.1:11434/api/generate -d "
            "'{\"model\":\"qwen3.5:9b\",\"keep_alive\":0}' 释放后再跑")
        if require_gpu:
            raise RuntimeError(
                "GPU 不可用且设了 WHISPER_REQUIRE_GPU=1，已中止（不静默降级 CPU）"
            ) from exc
        model = WhisperModel(
            model_name, device="cpu", compute_type="int8",
            download_root=str(MODELS), cpu_threads=threads,
        )
        log(f"模型 {model_name} 就绪（cpu 回退，{time.time() - started:.1f}s）")
        return model
    # GPU 成功 → 包一层批量推理。段级信号（start/end/avg_logprob）保留，
    # 但段长变成固定切块，幻觉检测的时长规则要跳过（见 detect_segments）。
    from faster_whisper import BatchedInferencePipeline

    batched = BatchedInferencePipeline(model=model)
    batched._is_batched = True  # type: ignore[attr-defined]
    return batched


def build_hotwords_for(title: str) -> str:
    """逐条专名 → faster-whisper 原生 hotwords（2026-12-07 三轮 A/B 后的默认）。

    A/B 实测（67 个锚点）：全局 PROMPT 52 次命中 → 逐条 initial_prompt 64 →
    hotwords 68，且没有锚点变差。hotwords 走 sot_prev 独立通道，不进入上文，
    不会被模型续写；无锚点返回空串，行为与旧版完全一致。

    G8 曾把全局热词也并进来（想省掉 initial_prompt 超限问题），实测
    68→65 **变差 3**：热词在 initial_prompt 里是「上文」，能建立领域语境；
    挪到 hotwords 后只是弱提示。所以这里只放本条专名，全局词仍走 PROMPT。
    """
    if not title:
        return ""
    from core.semantic_anchor import extract_hotwords
    return extract_hotwords(title)


def transcribe_file(model, path: Path, title: str = "",
                    *, prompt_mode: str = "hotwords",
                    use_item_prompt: bool | None = None) -> tuple[str, float, list]:
    """转录并返回 (文本, 时长, 段级信号)。段信号交给幻觉检测。

    prompt_mode：
      hotwords（默认）—— 全局 PROMPT 作 initial_prompt + 逐条专名走 hotwords
      item            —— 逐条专名拼进 initial_prompt（旧方案，A/B 次于 hotwords）
      off             —— 只用全局 PROMPT、不带逐条偏置（回归对比用）
    use_item_prompt=False 是旧开关，等价 prompt_mode="off"。

    GPU 上用批量推理（实测 82x 实时，CPU 顺序只有 10x）。
    批量模式内部自带 VAD 切块，段是固定 ~30s 窗口——这个事实通过
    model._is_batched 传给调用方，「单段占满 ≥20s」的规则在批量模式下
    必须跳过，否则全误报。
    """
    if use_item_prompt is False:
        prompt_mode = "off"
    if prompt_mode == "item":
        prompt, hotwords = build_prompt_for(title), ""
    elif prompt_mode == "off":
        prompt, hotwords = PROMPT, ""
    else:
        prompt, hotwords = PROMPT, build_hotwords_for(title)

    # R32（2026-12-07）：批量推理**没有温度回退**（faster-whisper 官方文档：
    # BatchedInferencePipeline 的 temperature 只取第一个值、No fallback
    # mechanism），也没有压缩比检测（docstring 标 Unused Arguments），
    # condition_on_previous_text 更是硬编码 False。三重保险全失效，所以
    # 一旦解码落进循环，就会一路循环到结尾——这就是「每天每夜×几百次」
    # 「我记得。我记得。×几十遍」的来源。
    #
    # 【2026-12-11 源码复核（1.2.1）】R32 结论对现装版本仍然成立，且更严重：
    # 批量模式 docstring 明确 log_prob_threshold / no_speech_threshold /
    # compression_ratio_threshold / condition_on_previous_text 全部 Unused——
    # whisper 原生的「静音段过滤」在批量路径**完全失效**，BGM/噪声段幻觉
    # 直通正文（「口水就变干净」类问题的机制根源）。防线在 hallucination
    # 层（detect_segments）+ 本文件的 VAD 收紧，段级后过滤实测无效已否决
    # （见 output/asr-ab-20261211.json）。
    #
    # 唯一还在批量路径里生效的刹车是 no_repeat_ngram_size：禁止连续重复
    # 同一个 3-gram。社区实测（faster-whisper issue：16.5 分钟录音被卡带
    # 吃掉 7 分钟）condition_on_previous_text=False + no_repeat_ngram_size=3
    # 可彻底解决且正常语音无回退。
    #
    # 本地 A/B（2026-12-07，1014s 视频，四配置同文件对比）：
    #   现状批量 5132 字 / no_repeat3 4942 字（-3.7%）/ +rep1.1 4714 字
    # 长度差属解码差异，开头内容一致，未发现丢信息。
    kwargs: dict = dict(language="zh", beam_size=1, initial_prompt=prompt,
                        no_repeat_ngram_size=NO_REPEAT_NGRAM,
                        # 显式钉住解码语义（2026-12-11）：temperature 批量只取
                        # 首值且无回退，钉 0.0；condition 批量下 unused，但显式
                        # 传 False 防未来版本生效后行为静默漂移（默认是 True）。
                        temperature=0.0,
                        condition_on_previous_text=False)
    if hotwords:
        kwargs["hotwords"] = hotwords
    if getattr(model, "_is_batched", False):
        # VAD 收紧（2026-12-11 A/B 胜出配置，37 条样本，明细
        # output/asr-ab-20261211.json）：min_speech_duration_ms 250→500 只滤
        # 零碎假语音段。实测：明镜/MING PAO/感谢观看类幻觉句在源头消失，
        # 1 条 empty 样本救回 163 字真口播；15 条正常口播对照零回归。
        # threshold=0.6 方案被否决（两条长口播误杀开头轻声，-9%）；
        # 段级静音门（no_speech_prob+logprob）被否决（基本不触发且误杀真口播）。
        kwargs["batch_size"] = 16
        kwargs["vad_parameters"] = {"min_speech_duration_ms": 500}
        seg_iter, info = model.transcribe(str(path), **kwargs)
    else:
        kwargs.update(vad_filter=True,
                      vad_parameters={"min_speech_duration_ms": 500})
        seg_iter, info = model.transcribe(str(path), **kwargs)
    collected = []
    for segment in seg_iter:
        collected.append(SegmentSignal(
            start=float(segment.start or 0.0),
            end=float(segment.end or 0.0),
            text=segment.text or "",
            avg_logprob=float(getattr(segment, "avg_logprob", 0.0) or 0.0),
            no_speech_prob=float(getattr(segment, "no_speech_prob", 0.0) or 0.0),
        ))
    text = "".join(s.text for s in collected).strip()
    return text, float(getattr(info, "duration", 0.0) or 0.0), collected


# ---------------------------------------------------------------- 主流程

def run(args: argparse.Namespace) -> int:
    # Q83（2026-12-05）：模型名与引擎标识走 config/settings.py 单一入口。
    # provider 语义：none/faster_whisper 都走 faster-whisper 引擎（当前唯一
    # 后端），其他值在开工前 fail-fast，避免夜间批次静默跑错引擎。
    settings = load_settings()
    if args.model is None:
        args.model = settings.transcription_whisper_model
    if settings.transcription_provider not in ("none", "faster_whisper"):
        log(f"✗ transcription.provider={settings.transcription_provider!r} "
            "不支持（可用 none / faster_whisper），请改 config.json")
        return 2
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)

    if args.stats:
        payload = store.transcript_stats(conn)
        log(f"已转录 {payload['transcribed']} 条，有正文 {payload['with_text']} 条，"
            f"累计 {payload['total_chars']} 字，待处理 {payload['pending']} 条")
        for row in payload["by_status"]:
            log(f"  {row['status']}: {row['c']}")
        conn.close()
        return 0

    # --local-only 要先取全量再过滤，否则 LIMIT 会先把本地的条目截掉
    limit = 99999 if args.local_only else args.limit
    if getattr(args, "retry_failed", False):
        # Q146：重试选样与原 not_requested 选样互斥，避免同一条被两路捡起
        items = pick_failed_retries(conn, args.limit)
        log(f"失败重试队列：{len(items)} 条到期（上限 {RETRY_MAX_ATTEMPTS} 次，"
            "终态失败永不重捡）")
    else:
        items = pick_items(conn, limit, args.bucket, args.native_id)
    if args.local_only:
        items = [it for it in items if (MEDIA / f"{it['native_id']}.mp4").exists()]
        items = items[: args.limit]
    if not items:
        log("没有待转录的条目（可能都已完成，或用 --bucket 过滤后为空）")
        conn.close()
        return 0

    log(f"选中 {len(items)} 条，预计 {len(items) * 25 / 60:.0f} 分钟")
    for item in items[:10]:
        log(f"  [{item['bucket']}] {item['title'][:40]}")
    if len(items) > 10:
        log(f"  ... 其余 {len(items) - 10} 条")

    if args.dry_run:
        conn.close()
        return 0

    # 阶段一：取播放地址。本地已有视频的条目不需要开浏览器——
    # 顺带绕开 browser_collector 对 douyin-knowledge-core 的依赖。
    for item in items:
        item.setdefault("play_urls", [])
    missing = [it for it in items if not (MEDIA / f"{it['native_id']}.mp4").exists()]
    if missing:
        log("\n[1/3] 取播放地址")
        asyncio.run(fetch_urls(missing, args.url_delay))
    else:
        log("\n[1/3] 视频全部在本地，跳过取地址")

    no_url = [
        item for item in items
        if not item["play_urls"] and not (MEDIA / f"{item['native_id']}.mp4").exists()
    ]
    for item in no_url:
        # 图文条目没有播放地址是正常态；视频条目取不到地址大概率是风控限流
        # 或接口临时异常，必须记为可重试的 failed，绝不能当终态跳过——
        # 2026-12-03 曾因此一口气误标 551 条视频为 skipped（教训）。
        if item.get("media_kind") == "image":
            store.save_transcript(
                conn, uid=item["uid"], native_id=item["native_id"], text="", duration=0.0,
                model="", status="skipped_no_video", error="无播放地址（图文）",
            )
        else:
            store.save_transcript(
                conn, uid=item["uid"], native_id=item["native_id"], text="", duration=0.0,
                model="", status="failed", error="取地址失败（风控限流或接口异常，可重试）",
            )
    conn.commit()
    log(f"  可取 {len(items) - len(no_url)} 条，无地址 {len(no_url)} 条")

    # 阶段二：下载（并发——下载是纯网络 IO，串行是当前全链路最大瓶颈）
    log("\n[2/3] 下载")
    to_transcribe: list[tuple[dict, Path]] = []   # 本地已有 + 下载成功的条目
    download_jobs: list[tuple[dict, Path]] = []
    download_failed: list[tuple[dict, Path]] = []
    for item in items:
        dest = MEDIA / f"{item['native_id']}.mp4"
        # 本地已有文件是最高优先级：不管有没有播放地址，直接转
        if dest.exists() and dest.stat().st_size > 20000:
            to_transcribe.append((item, dest))
            continue
        if item["play_urls"]:
            download_jobs.append((item, dest))

    if download_jobs:
        total = len(download_jobs)
        log(f"  待下载 {total} 条（{DOWNLOAD_WORKERS} 并发）")
        completed = 0
        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
            futures = {pool.submit(download_one, item["play_urls"], dest): (item, dest)
                       for item, dest in download_jobs}
            for future in futures:  # 按 submit 顺序收，进度稳定递增
                item, dest = futures[future]
                completed += 1
                try:
                    size = future.result()
                except Exception:
                    size = 0
                if size:
                    to_transcribe.append((item, dest))
                    # 下载成功 = 载体是视频，media_kind 自维护（采集侧没记 aweme_type）
                    conn.execute(
                        "update items set media_kind = 'video' where uid = ? and media_kind = ''",
                        (item["uid"],),
                    )
                else:
                    # 先记录，不急着判死——阶段二末尾统一补取地址重试一次
                    download_failed.append((item, dest))
                if completed % 20 == 0:
                    conn.commit()
                    log(f"  下载 {completed}/{total}")
        conn.commit()

    # 二次补取：下载失败的条目可能是库内地址已失效（CDN 签名过期）。
    # 开浏览器走详情接口补取后重下一次，仍失败才记 failed——失败不该
    # 发生在"没试过第二次"（2026-12-04 修复）。
    if download_failed:
        retry_items = [item for item, _ in download_failed]
        for item in retry_items:
            item["play_urls"] = ""   # 强制走浏览器补取
        log(f"\n  {len(retry_items)} 条下载失败 → 浏览器补取地址后重试下载")
        asyncio.run(fetch_urls(retry_items, args.url_delay))
        for item, dest in download_failed:
            if item["play_urls"] and download_one(item["play_urls"], dest):
                to_transcribe.append((item, dest))
                conn.execute(
                    "update items set media_kind = 'video' where uid = ? and media_kind = ''",
                    (item["uid"],),
                )
            else:
                # 图文条目没有播放地址是正常态；视频条目取不到地址大概率是
                # 风控限流或接口临时异常，必须记为可重试的 failed，绝不能
                # 当终态跳过——2026-12-03 曾因此误标 551 条（教训）。
                if item.get("media_kind") == "image":
                    store.save_transcript(
                        conn, uid=item["uid"], native_id=item["native_id"], text="",
                        duration=0.0, model="", status="skipped_no_video",
                        error="无播放地址（图文）",
                    )
                else:
                    store.save_transcript(
                        conn, uid=item["uid"], native_id=item["native_id"], text="",
                        duration=0.0, model="", status="failed",
                        error="下载失败（含补取重试，可重试）",
                    )
        conn.commit()
    log(f"  待转录 {len(to_transcribe)} 条")

    if not to_transcribe:
        conn.close()
        return 1

    # 阶段三：转录
    log("\n[3/3] 转录")
    model = load_model(args.model, args.threads)
    started = time.time()
    done = 0
    failures = 0
    for index, (item, path) in enumerate(to_transcribe, 1):
        if args.max_minutes and (time.time() - started) / 60 > args.max_minutes:
            log(f"  达到时间上限 {args.max_minutes} 分钟，停止（剩余 {len(to_transcribe) - index + 1} 条下次继续）")
            break
        tick = time.time()
        succeeded = False
        try:
            text, duration, segs = transcribe_file(
                model, path, item.get("title") or "",
                prompt_mode="off" if args.no_item_prompt else args.prompt_mode)
            status = "ok" if len(text) > 20 else "empty"
            halluc = detect_segments(segs, batched=getattr(model, "_is_batched", False))
            if halluc.status == "suspect":
                log(f"      ⚠ 幻觉疑似：{'；'.join(halluc.flags[:3])}")
            # 正文净化：繁简统一 + 术语校准 + 重复词清理。
            #
            # 放在幻觉检测之后——幻觉检测靠原始 segs 找证据，
            # 先清理会把证据冲掉（数字漂移的证据在原文里）。
            #
            # 2026-12-05 用户反馈的三类问题都在这一步解决：
            #   1. 转录出现繁体字 → 统一成简体；
            #   2. 「MIDI、CPU、CPU、CPU…」重复词乱码 → 压成一次；
            #   3. 「Gremini/Teenage/汤爆」等术语错写 → 按术语表校准。
            clean_note = ""
            if status == "ok":
                cleaned = clean_transcript(text)
                if cleaned.changed:
                    text = cleaned.text
                    clean_note = cleaned.summary()
                    log(f"      ✎ 正文净化：{clean_note}")
            # 时间戳文稿：whisper 段级信号落库（只存 start/end/text，置信度
            # 等内部信号不留）。紧凑 JSON，长视频也不会撑爆一行。
            ts_payload = ""
            if status == "ok":
                ts_payload = json.dumps(
                    [[round(s.start, 1), round(s.end, 1), s.text.strip()]
                     for s in segs if s.text and s.text.strip()],
                    ensure_ascii=False, separators=(",", ":"),
                )
            store.save_transcript(
                conn, uid=item["uid"], native_id=item["native_id"], text=text,
                duration=duration, model=args.model, status=status,
                halluc_status=halluc.status if status == "ok" else "",
                halluc_note=halluc.note if status == "ok" else "",
                ts_segments=ts_payload,
            )
            # Q146：转录从 failed→ok 后，旧 no_body 摘要的前提（无证据）已失效。
            # 清掉空壳让守护重摘——否则重试成功的内容永远停在「无正文」降级渲染。
            # 只对 no_body 动手，ok/failed/gave_up 的人工或模型产物一律保留。
            if status == "ok" and store.invalidate_stale_no_body_summary(
                    conn, item["uid"]):
                log("      ↻ 已清旧 no_body 摘要，等待重摘")
            done += 1
            failures = 0
            succeeded = True
            log(f"  [{index}/{len(to_transcribe)}] {duration:.0f}s → {len(text)} 字 "
                f"({time.time() - tick:.0f}s) {item['title'][:30]}")
        except Exception as exc:
            failures += 1
            store.save_transcript(
                conn, uid=item["uid"], native_id=item["native_id"], text="", duration=0.0,
                model=args.model, status="failed", error=f"{type(exc).__name__}: {exc}",
            )
            log(f"  [{index}/{len(to_transcribe)}] 失败 {type(exc).__name__}: {exc}")
            if failures >= 5:
                log("  连续失败 5 次，中止本批")
                conn.commit()
                break
        conn.commit()
        # 只在转录成功后删文件。失败的保留，下次直接重试，不必重新下载。
        # 不用 unlink：系统安全删除防护会把整个进程带崩（SAFE_DELETE_BULK_CONFIRM_REQUIRED），
        # 改成移入 media/_trash/，攒多了再人工清空。
        if args.rm_media and succeeded:
            try:
                trash = path.parent / "_trash"
                trash.mkdir(exist_ok=True)
                path.rename(trash / path.name)
            except OSError:
                pass

    payload = store.transcript_stats(conn)
    conn.close()
    log(f"\n本批完成 {done} 条，用时 {(time.time() - started) / 60:.1f} 分钟")
    # Q72（2026-12-05）：批次事件，回答「过去 7 天转了多少条」。
    try:
        with store.connect(DB) as ec:
            store.log_event(
                ec, "transcribe_batch", "",
                f"done={done};failures={failures}", ok=failures == 0,
            )
    except Exception as exc:  # noqa: BLE001
        log(f"  ! 事件记录失败：{exc}")
    log(f"累计：{payload['transcribed']} 条已处理 / 有正文 {payload['with_text']} 条 / "
        f"{payload['total_chars']} 字 / 剩余 {payload['pending']} 条")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="抖音收藏批量转录")
    parser.add_argument("--limit", type=int, default=50, help="本批条数")
    parser.add_argument("--bucket", default="", help="只转某个分类")
    parser.add_argument("--native-id", default="", help="只转指定视频")
    # Q83（2026-12-05）：模型名默认走 config.json 的 transcription.whisper_model
    # （经 config/settings.py），缺省回退 large-v3（2026-12-04 A/B 实测：
    # 长视频专有名词正确率明显优于 small，速度约 2.5 倍实时，可接受）
    parser.add_argument("--model", default=None, help="faster-whisper 模型"
                        "（默认取 config: transcription.whisper_model，缺省 large-v3）")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--url-delay", type=float, default=8.0,
                        help="取地址间隔秒（默认 8s：账号级风控下温柔节奏约 7 次/分钟，"
                             "2026-12-04 实测 19 次/分钟跑 80 分钟即触发 Argus 封锁）")
    parser.add_argument("--max-minutes", type=float, default=0, help="本批时间上限，0 为不限")
    parser.add_argument("--rm-media", action="store_true", help="转录后删除视频文件")
    parser.add_argument("--local-only", action="store_true",
                        help="只处理本地已有视频的条目，不打开浏览器取地址")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Q146：重试到期失败项（退避+上限，终态不重试）；"
                             "与 not_requested 首轮选样互斥")
    parser.add_argument("--dry-run", action="store_true", help="只列清单不执行")
    parser.add_argument("--stats", action="store_true", help="只看进度")
    parser.add_argument("--prompt-mode", choices=("hotwords", "item", "off"),
                        default="hotwords",
                        help="逐条专名偏置方式：hotwords=原生 hotwords（默认，"
                             "A/B 最优）；item=拼进 initial_prompt；off=仅全局热词")
    parser.add_argument("--no-item-prompt", action="store_true",
                        help="等价 --prompt-mode off（旧开关，保留兼容）")
    return parser


if __name__ == "__main__":
    raise SystemExit(run(build_parser().parse_args()))
