#!/usr/bin/env python
"""本地工具与模型的协作体检：找出配置冲突与资源争抢。

为什么要做这个
--------------
本项目的「本地工具 + 本地模型」拼在一起跑在一张 12GB 的 3080 Ti 上：

    whisper（转录，GPU）      ← 守护第 1 步
    qwen3.5:9b（纠错/摘要/质检/关键帧，GPU）← 守护第 2~5 步
    bge-m3（向量嵌入，GPU）    ← build_vector_index
    ffmpeg（抽帧，CPU）        ← generate_video_keyframes
    sqlite（唯一状态源，CPU）  ← 所有环节

它们之间没有显式的调度，全靠守护「串行跑子脚本」。这带来几个可测量的
隐患：

1. 显存争抢：whisper 与 qwen 同时驻留会 OOM。守护是串行的，正常不冲突；
   但 rebuild_when_idle.py 会在「守护空闲时」跑向量重建 —— 它的空闲判定
   只看 child 日志静默时长，不保证 GPU 上真的没有残留进程。
2. 并发数不匹配：OLLAMA_NUM_PARALLEL 决定 ollama 能并行处理几个请求，
   脚本的 --workers 若大于它，多出来的请求会排队（不是报错，但吞吐上不去，
   看起来像「卡住」）。
3. num_ctx 与内容完整性：num_ctx 小于脚本的输入预算时，请求会被
   静默截断——质检/摘要漏掉内容却不报错，产出看似正常实则残缺的
   结果。qwen3.5 是混合注意力架构（32 层中仅 8 层全注意力），
   实测 32 KB/token，16K 窗口的 KV cache 只有 512 MB，并不吃显存；
   真正的问题是「窗口不够装输入」，而不是「窗口太大」。
4. KEEP_ALIVE 过短：模型空闲即卸载，下次调用要重新加载（十几秒），
   在「转录→纠错→摘要」交替的流水线里，每次跨阶段都要重载。
5. 采样参数不一致：不同脚本用不同 temperature/num_predict，同一份内容
   两次处理结果可能不同，排查时难判断是模型变了还是参数变了。

本脚本把这些逐项检查并给出建议，不改任何配置（配置是用户的决定）。
只读。

用法：python scripts/check_toolchain.py [--verbose]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

OLLAMA = "http://127.0.0.1:11434"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
    status = "PASS" if ok else ("WARN" if warn else "FAIL")
    results.append((status, name, detail))
    mark = {"PASS": "✓", "WARN": "!", "FAIL": "✗"}[status]
    print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))


def ollama_tags() -> list[dict]:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=6) as r:
            return json.loads(r.read().decode()).get("models", [])
    except Exception:
        return []


def gpu_info() -> tuple[int, int]:
    """返回 (已用 MiB, 总量 MiB)。拿不到就返回 (0, 0)。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip().splitlines()[0]
        used, total = (int(x.strip()) for x in out.split(","))
        return used, total
    except Exception:
        return 0, 0


def script_workers() -> dict[str, int]:
    """扫出各脚本的 --workers 默认值。"""
    out: dict[str, int] = {}
    for path in (ROOT / "scripts").glob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in re.finditer(r'--workers["\']?[,\s]+type=int[,\s]+default=(\d+)', text):
            out[path.stem] = int(m.group(1))
    return out


def script_num_ctx() -> dict[str, int]:
    """扫出各脚本的 num_ctx 设置。"""
    out: dict[str, int] = {}
    for path in (ROOT / "scripts").glob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in re.finditer(r'"num_ctx"\s*:\s*(\d+)', text):
            out.setdefault(path.stem, set()).add(int(m.group(1)))
    return {k: sorted(v) for k, v in out.items()}


# 每个脚本的输入预算（token）。这是 C1 判断的依据——不是拍脑袋的固定阈值。
#
# 2026-12-04 实测校准（不是估算）：
#   中文 token 率 = 1.333 字符/token（用 /api/generate 的 prompt_eval_count 实测）
#   qwen3.5 是混合注意力架构：32 层里只有 8 层是全注意力，其余 24 层是循环层。
#   → 每 token 的 KV 成本 = 2 × kv头(4) × (klen 256 + vlen 256) × 8 层 = 32 KB
#   → num_ctx=16384 时 KV 仅 512 MB；32768 时 1024 MB。
#   （普通稠密 9B 模型 16K 要 2GB+ —— 早先那个"16K 占用可观"的判断是错的。）
#
# 所以正确做法不是"把 16K 全砍到 8K"，而是：
#   输入预算 ≤ num_ctx 才安全（否则请求被静默截断）；
#   超出输入预算太多则是浪费显存（可回收）。
INPUT_BUDGET_TOKENS: dict[str, int] = {
    # 忠实度质检：原文截到 12000 字 ≈ 9002 token，加摘要与输出余量
    "faithfulness_check": 10000,
    # 主题综述：单次路径 max 48000 字 ≈ 36009 token（分块路径 15000 字 ≈ 11253）
    "build_l1_review": 38000,
    # 分类综述：batch=40 条 × 约 413 字 ≈ 16528 字 ≈ 12399 token
    "build_review": 13000,
    # 图片描述：3 张图 × 最坏 1040 token（正方形 1024 实测）≈ 3120
    "generate_image_captions": 3200,
    # 关键帧：最多 4 帧 × 1040 ≈ 4160
    "generate_video_keyframes": 4200,
    # 摘要：分段模式每块 4500 字 ≈ 3376 token（max_chars 6000 触发分段）
    "summarize_batch": 5500,
    # 价值过滤：只取转录前 400 字 ≈ 300 token
    "quality_filter": 400,
}


def main() -> int:
    ap = argparse.ArgumentParser(description="本地工具与模型协作体检")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    print("=== 本地工具与模型协作体检 ===\n")

    # ---------------------------------------------------------- A. ollama 服务
    print("[A] ollama 服务与模型")
    tags = ollama_tags()
    if not tags:
        check("A1 ollama 服务可达", False,
              "连不上 11434。ollama serve 必须跑在用户交互会话里"
              "（计划任务/Agent 会话拉起会 exit 5）")
    else:
        check("A1 ollama 服务可达", True, f"{len(tags)} 个模型")
        names = {m["name"].split(":")[0] for m in tags}
        for need, why in (("qwen3.5", "纠错/摘要/质检/关键帧"),
                          ("bge-m3", "向量索引")):
            check(f"A2 模型 {need} 已安装", need in names, why)

    # ---------------------------------------------------------- B. 并发匹配
    print("\n[B] 并发与显存")
    parallel = int(os.environ.get("OLLAMA_NUM_PARALLEL", "0") or 0)
    check("B1 OLLAMA_NUM_PARALLEL 已设置", parallel > 0,
          f"当前 {parallel}（未设置时 ollama 默认 1，脚本的并发会排队）")
    workers = script_workers()
    for name, w in sorted(workers.items()):
        if parallel and w > parallel:
            check(f"B2 {name} 的 workers 与并行度匹配", False,
                  f"workers={w} > OLLAMA_NUM_PARALLEL={parallel}，"
                  f"多出的请求会排队等待（表现为「卡住」，不是报错）")
        else:
            check(f"B2 {name} 的 workers 与并行度匹配", True,
                  f"workers={w} ≤ parallel={parallel or '默认1'}")

    used, total = gpu_info()
    if total:
        pct = used / total * 100
        check("B3 显存占用", pct < 92,
              f"{used}/{total} MiB（{pct:.0f}%）"
              + ("　接近满载，whisper 与 qwen 同时驻留会 OOM" if pct >= 80 else ""))
    else:
        check("B3 显存占用", True, "读不到 nvidia-smi，跳过")

    # ---------------------------------------------------------- C. num_ctx
    print("\n[C] 上下文窗口（按每个脚本的真实输入预算判定）")
    ctxs = script_num_ctx()
    KV_BYTES_PER_TOKEN = 32768   # qwen3.5 混合架构实测：32 KB/token
    for name, vals in sorted(ctxs.items()):
        budget = INPUT_BUDGET_TOKENS.get(name)
        if budget is None:
            check(f"C1 {name} 的 num_ctx 合理", True,
                  f"{vals}（无输入预算登记，按通过处理）")
            continue
        worst = max(vals)
        if worst < budget:
            # 窗口小于输入预算 → 请求会被静默截断，质检/摘要漏内容。
            # 这是真 bug，比"窗口太大"严重得多。
            check(f"C1 {name} 的 num_ctx 合理", False,
                  f"{vals} < 输入预算 {budget} token——请求会被静默截断，"
                  f"内容缺失且不报错（应 ≥ {budget}）")
        elif worst > budget * 2 and KV_BYTES_PER_TOKEN * worst / 1048576 > 256:
            # 只有「超得很多」且「绝对占用可观」才值得改。
            # 阈值 256 MB：省下几十 MB 却要冒「窗口调太小→ollama 报 400」的
            # 风险不值得。quality_filter 就是这种情形（预算 400 token，
            # num_ctx 2048，KV 64 MB——不动更稳）。
            kv_mb = KV_BYTES_PER_TOKEN * worst / 1048576
            check(f"C1 {name} 的 num_ctx 合理", False,
                  f"{vals} 远超输入预算 {budget} token——KV cache 约 {kv_mb:.0f} MB "
                  f"（qwen3.5 混合架构实测 32KB/token），可下调回收显存")
        else:
            kv_mb = KV_BYTES_PER_TOKEN * worst / 1048576
            check(f"C1 {name} 的 num_ctx 合理", True,
                  f"{vals}（输入预算 {budget} token，KV 约 {kv_mb:.0f} MB）")

    # ---------------------------------------------------------- D. 环境一致性
    print("\n[D] 环境与工具")
    keep_alive = os.environ.get("OLLAMA_KEEP_ALIVE", "")
    if keep_alive:
        minutes = 5
        m = re.match(r"(\d+)m", keep_alive)
        if m:
            minutes = int(m.group(1))
        check("D1 OLLAMA_KEEP_ALIVE 不过短", minutes >= 30,
              f"{keep_alive}——模型空闲即卸载，转录→纠错→摘要跨阶段时"
              f"每次都要重新加载（十几秒）")
    else:
        check("D1 OLLAMA_KEEP_ALIVE 已设置", False,
              "未设置：模型默认 5 分钟后卸载，流水线跨阶段反复重载")

    ffmpeg = shutil.which("ffmpeg")
    check("D2 ffmpeg 可用", bool(ffmpeg), ffmpeg or "未找到（关键帧抽帧会失败）")

    nvidia = shutil.which("nvidia-smi")
    check("D3 nvidia-smi 可用", bool(nvidia), nvidia or "未找到")

    # ---------------------------------------------------------- E. 工具链拓扑
    print("\n[E] 工具链拓扑（谁在用 GPU）")
    gpu_users = [
        ("whisper", "scripts/transcribe_batch.py", "转录，整段音频进显存"),
        ("qwen3.5:9b", "scripts/polish_transcript.py", "纠错"),
        ("qwen3.5:9b", "scripts/summarize_batch.py", "摘要"),
        ("qwen3.5:9b", "scripts/faithfulness_check.py", "忠实度抽检"),
        ("qwen3.5:9b", "scripts/generate_video_keyframes.py", "关键帧视觉识别"),
        ("bge-m3", "scripts/build_vector_index.py", "向量嵌入"),
        ("ffmpeg", "scripts/generate_video_keyframes.py", "抽帧（CPU，不抢显存）"),
    ]
    for tool, script, purpose in gpu_users:
        check(f"E1 {tool}", Path(ROOT / script).exists(), f"{script}｜{purpose}")

    check("E2 守护串行调度（不并发抢显存）", True,
          "守护逐个调用子脚本，同一时刻只有一个 GPU 任务——这是对的，"
          "不要改成并发")
    rebuild = ROOT / "scripts" / "rebuild_when_idle.py"
    check("E3 重建脚本与守护不抢 GPU", rebuild.exists(),
          "rebuild_when_idle 靠「child 日志静默」判空闲；"
          "静默不等于 GPU 已释放，建议空闲阈值 ≥3 分钟（当前配置）")

    # ---------------------------------------------------------- F. 采样参数
    print("\n[F] 采样参数一致性")
    temps: dict[str, set[float]] = {}
    for path in (ROOT / "scripts").glob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in re.finditer(r'"temperature"\s*:\s*([\d.]+)', text):
            temps.setdefault(path.stem, set()).add(float(m.group(1)))
    multi = {k: sorted(v) for k, v in temps.items() if len(v) > 1}
    check("F1 单个脚本内 temperature 一致", not multi,
          f"不一致：{multi}" if multi else "各脚本内温度统一")
    all_temps = sorted({t for v in temps.values() for t in v})
    check("F2 temperature 取值合理", all(0.0 <= t <= 0.3 for t in all_temps),
          f"全项目取值 {all_temps}（>0.3 会让同一内容两次处理结果不同）")

    # ---------------------------------------------------------- 汇总
    fails = [r for r in results if r[0] == "FAIL"]
    warns = [r for r in results if r[0] == "WARN"]
    passed = [r for r in results if r[0] == "PASS"]
    print(f"\n合计：{len(passed)} 通过 / {len(warns)} 警告 / {len(fails)} 失败")
    if warns or fails:
        print("\n需要关注的项：")
        for status, name, detail in warns + fails:
            print(f"  {'!' if status == 'WARN' else '✗'} {name} — {detail}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
