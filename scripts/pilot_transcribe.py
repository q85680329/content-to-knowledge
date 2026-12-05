import json, sys, time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(r"D:/douyin-knowledge")
WORK = ROOT / "pilot30"
items = json.load(open(WORK / "picked.json", encoding="utf-8"))

from faster_whisper import WhisperModel

print("加载模型（首次会下载约 500MB）...", flush=True)
t0 = time.time()
model = WhisperModel("small", device="cpu", compute_type="int8",
                     download_root=str(ROOT / "models"), cpu_threads=8)
print(f"模型就绪 {time.time()-t0:.1f}s", flush=True)

PROMPT = "以下是普通话口播，内容涉及人工智能、编程、提示词、知识库、视频剪辑。"
results = []
for i, it in enumerate(items, 1):
    path = it.get("local")
    if not path or not Path(path).exists():
        it["transcript"] = ""
        it["note"] = "无本地文件"
        results.append(it)
        print(f"[{i}/{len(items)}] 跳过（无文件）", flush=True)
        continue
    t = time.time()
    try:
        segments, info = model.transcribe(path, language="zh", vad_filter=True,
                                          beam_size=1, initial_prompt=PROMPT,
                                          condition_on_previous_text=False)
        text = "".join(s.text for s in segments).strip()
        it["duration"] = round(info.duration, 1)
        it["transcript"] = text
        it["chars_per_sec"] = round(len(text) / max(info.duration, 1), 2)
        print(f"[{i}/{len(items)}] {info.duration:.0f}s 音频 → {len(text)} 字 "
              f"({time.time()-t:.0f}s) {it['title'][:26]}", flush=True)
    except Exception as exc:
        it["transcript"] = ""
        it["note"] = f"{type(exc).__name__}: {exc}"
        print(f"[{i}/{len(items)}] 失败 {type(exc).__name__}", flush=True)
    results.append(it)
    json.dump(results, open(WORK / "transcripts.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

voice = [r for r in results if len(r.get("transcript", "")) > 30]
print(f"\n完成：{len(voice)}/{len(results)} 条有有效口播")
print(f"总音频 {sum(r.get('duration', 0) for r in results)/60:.1f} 分钟")
