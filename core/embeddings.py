"""向量 embedding 共享层：bge-m3 via ollama。

设计决定
--------
- 模型 bge-m3：1024 维、8192 token 上下文、中文效果最好，ollama 官方托管。
- 只提供 embed_texts 一个入口，build/dup/search 三个脚本共用——三处各写一份
  调用代码必然漂移出 bug。
- 长文本自行分块（CHUNK_CHARS=900）后逐块 embed、平均池化、归一化——
  不依赖 ollama 的 truncate（实测对导入的 GGUF 不生效，4784 字直接
  413 "the input length exceeds the context length"，2026-12-04 踩坑）。
- 调用走已运行的用户会话 ollama serve（铁律：本模块绝不启动 serve）。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

OLLAMA = "http://127.0.0.1:11434"
MODEL = "bge-m3"
DIM = 1024
# 900 字 ≈ 1100-1350 token（中英混排 1.2-1.5 token/字），稳在 ollama 运行时
# 默认 2048 token 窗口内，不赌它的 truncate。
CHUNK_CHARS = 900


def _embed_one(text: str, timeout: int) -> list[float]:
    """单条请求，带 3 次退避重试（413/5xx/网络瞬态，守护抢 GPU 窗口期常见）。"""
    payload = json.dumps({"model": MODEL, "input": [text]},
                         ensure_ascii=False).encode("utf-8")
    last_exc: Exception | None = None
    for attempt in (1, 2, 3, 4):
        try:
            request = urllib.request.Request(
                f"{OLLAMA}/api/embed",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            embs = data.get("embeddings")
            if not embs or len(embs) != 1:
                raise ValueError(f"embed 返回 {len(embs or [])} 条，请求 1 条")
            vec = embs[0]
            if len(vec) != DIM:
                raise ValueError(f"维度 {len(vec)} != 预期 {DIM}")
            return vec
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == 4:
                raise
            time.sleep((5, 15, 30)[attempt - 1])
    raise RuntimeError(f"embed 重试耗尽: {last_exc}")  # pragma: no cover


def embed_batch(texts: list[str], *, timeout: int = 180) -> list[list[float]]:
    """一次请求把多条**短文本**向量化（判定的证据检索用）。

    与 embed_texts 的分工：embed_texts 负责长文分块 + 池化（建索引）；
    本函数负责一组短句的批量向量化——逐条发 HTTP 时 100 句就是 100 次
    往返，批量一次只要几百毫秒。

    返回顺序与输入严格一致；空串给零向量（调用方据此跳过）。
    """
    if not texts:
        return []
    slots = [(i, t.strip()) for i, t in enumerate(texts)]
    payload = json.dumps(
        {"model": MODEL, "input": [t for _, t in slots if t]},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{OLLAMA}/api/embed",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    embs = data.get("embeddings") or []
    if len(embs) != sum(1 for _, t in slots if t):
        raise ValueError(f"embed 返回 {len(embs)} 条，请求 {len(slots)} 条")
    out: list[list[float]] = []
    cursor = 0
    for _, text in slots:
        if not text:
            out.append([0.0] * DIM)
            continue
        vec = embs[cursor]
        cursor += 1
        norm = sum(x * x for x in vec) ** 0.5
        out.append([x / norm for x in vec] if norm else [0.0] * DIM)
    return out


def embed_texts(texts: list[str], *, timeout: int = 180) -> list[list[float]]:
    """向量化一组文本，返回与输入等长的向量列表（顺序一致）。

    - 长文本按 900 字分块、逐块 embed、平均池化后归一化；
    - 空串返回零向量（调用方据此跳过），顺序永不错位
      （错位是索引类脚本最典型的静默 bug）；
    - 任一文本的块全部失败时抛异常（不静默给零向量污染索引）。
    """
    out: list[list[float]] = []
    chunks: list[tuple[int, str]] = []          # (文本序号, 块文本)
    empty_slots: set[int] = set()
    for i, t in enumerate(texts):
        t = t.strip()
        if not t:
            empty_slots.add(i)
            continue
        for c in range(0, len(t), CHUNK_CHARS):
            chunks.append((i, t[c:c + CHUNK_CHARS]))

    per_text: dict[int, list[list[float]]] = {}
    for text_idx, chunk_text in chunks:
        vec = _embed_one(chunk_text, timeout)
        per_text.setdefault(text_idx, []).append(vec)

    for i, t in enumerate(texts):
        if i in empty_slots:
            out.append([0.0] * DIM)
            continue
        vecs = per_text[i]  # 上面循环保证非空文本必有块
        if len(vecs) == 1:
            mean = vecs[0]
        else:
            mean = [sum(col) / len(vecs) for col in zip(*vecs)]
        norm = sum(x * x for x in mean) ** 0.5
        if norm == 0:
            out.append([0.0] * DIM)
        else:
            out.append([x / norm for x in mean])
    return out


def check_model() -> None:
    """确认 bge-m3 已 pull。缺模型时给出行动指引而不是奇怪的超时报错。"""
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=10) as response:
            names = {m["name"] for m in json.loads(response.read().decode())["models"]}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"ollama 不可达（{exc}）——serve 需跑在用户会话") from exc
    if not any(n.split(":")[0] == MODEL for n in names):
        raise RuntimeError(f"模型 {MODEL} 未安装：先执行 ollama pull {MODEL}")
