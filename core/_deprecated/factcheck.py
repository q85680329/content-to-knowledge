"""逐条断言核验（R26-P1）：FActScore / RAGAS 的正确形状。

⚠ DEPRECATED / 未接入（2026-12-08 全项目审查）
------------------------------------------------
本模块写完后从未被任何脚本 import，也没有接入流水线（全项目检索只有
它自己出现 "factcheck"）。忠实度判定实际走的是
`core/evidence.py` + `scripts/faithfulness_check.py` 的 p4/p5 口径
（规则先回溯、模型只报结构化违规、证据包指纹可复现）。
**不要在别处 import 本模块**：它依赖 bge-m3 检索与另一套 LLM 输出格式，
直接启用会与现行判定口径分叉。要恢复请先与现行 evidence 链路对齐并
补自检护栏。保留文件只为留存设计思路，不参与构建。


为什么要另起一层
----------------
现有 `faithfulness_check` 是「整篇摘要 + 全文 → 一次判定」。它有三个结构性弱点：

1. **粒度粗**：模型要在一次调用里同时完成拆断言、找证据、下结论，
   长摘要必然漏检（claims 被压缩成 3~8 条，而实际信息点更多）；
2. **证据不可验证**：模型自己写 `evidence` 字段，代码从不核对这段
   是否真在原文里——模型可以编一段"证据"来自证；
3. **上下文过长**：8000 字原文一次喂进去，注意力被稀释，
   「与断言无关的长段落」会互相干扰。

本模块按学术界已验证的口径重做：

- **FActScore**（Min et al., 2023）：先把文本拆成 atomic facts，再逐条核验。
- **RAGAS faithfulness**（Es et al., 2023）：分数 = 被支撑的断言数 / 断言总数。
- **SummaC**（Laban et al., 2022）：不整篇判，而是切成短片段逐段比对再聚合
  —— 上下文短了，判定才稳。
- **ALCE / Attributed QA**（Gao et al., 2023）：每条断言必须给出可核对的
  citation；citation 指不到原文就视为「无依据」。

具体做法：摘要按「句 → 逗号子句」拆成断言；原文按固定窗口切片后
用 bge-m3 检索每条断言最相关的 3 段（复用 core.embeddings，本地 1024 维，
不引入新模型）；只把这 3 段喂给模型判 supported / contradicted /
unsupported；**证据用片段编号回指**，代码负责映射回原文——
模型没有机会编造证据。

已知边界
--------
- 检索召回失败时（真正的支撑句没进 top3）会误判 unsupported。
  所以阈值不设 1.0，且 contradicted 单独高优先级：矛盾比缺失可信。
- 中文断言拆分是启发式（逗号 + 长度阈值），不做句法分析。
- 只读不写库：判定结果由调用方决定怎么落库。
"""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field

HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"

CLAIM_MIN_CHARS = 8       # 短于此的子句并入相邻断言（避免「以及」这种碎片）
MAX_CLAIMS = 10           # 断言上限，超出则合并最短的相邻对
CHUNK_CHARS = 80          # 原文切片大小：约一个信息点
CHUNK_OVERLAP = 20        # 重叠，避免刚好把一句话切成两半
TOP_K = 3                 # 每条断言检索几段候选证据
SUPPORT_THRESHOLD = 0.8   # 支撑率低于此判 suspect（RAGAS 实践阈值）
SOURCE_LIMIT = 12000      # 与 faithfulness_check.SOURCE_LIMIT 一致

PROMPT = """下面是摘要拆出的若干条断言，以及从视频转录里检索到的、与每条断言最相关的片段。

{blocks}

逐条判断每条断言属于哪一类：
- supported：候选片段里明确说了这件事（同义改写、ASR 同音纠错都算）
- contradicted：候选片段明确说的相反
- unsupported：候选片段里没有这件事（不代表原文别处没有，只是这几段没有）

判断要点：
- 片段来自语音识别，有同音错字。「非法 23」当 FIFA23、「尺门奈」当 Gemini
  是**应有的纠错**，算 supported。
- 断言只要核心事实被片段支持就算 supported，不要求逐字相同。
- 数字必须对得上：片段说「184 万行代码」，断言写「184 万 Token」→
  unsupported（数字张冠李戴）。
- 「本视频讲了 X」这类元陈述：片段确实涉及 X 才算 supported。

输出 JSON（不要围栏不要解释）：
{{"verdicts":[{{"claim":"断言原文","label":"supported|contradicted|unsupported","evidence":"支持它的片段编号（如 2），没有就写空串"}}]}}"""


@dataclass
class ClaimVerdict:
    claim: str
    label: str = "unsupported"      # supported / contradicted / unsupported
    evidence_index: int = 0         # 模型回指的片段编号（1 基），0 = 无
    evidence_text: str = ""         # 由代码按编号从原文取出，模型无法伪造
    evidence_ok: bool = False       # 编号是否有效


@dataclass
class FactReport:
    verdicts: list[ClaimVerdict] = field(default_factory=list)
    supported: int = 0
    contradicted: int = 0
    unsupported: int = 0
    score: float = 0.0
    retrieval_failed: bool = False

    @property
    def ok(self) -> bool:
        return self.contradicted == 0 and self.score >= SUPPORT_THRESHOLD

    @property
    def note(self) -> str:
        parts = [f"facts={self.score:.2f}({self.supported}/{len(self.verdicts)})"]
        if self.contradicted:
            bad = [v for v in self.verdicts if v.label == "contradicted"]
            parts.append("矛盾：" + "；".join(v.claim[:40] for v in bad[:3]))
        missing = [v for v in self.verdicts if v.label == "unsupported"]
        if missing:
            parts.append("无依据：" + "；".join(v.claim[:40] for v in missing[:3]))
        if self.retrieval_failed:
            parts.append("检索失败，判据不足")
        return "｜".join(parts)


# ---------------------------------------------------------------- 断言拆分


def split_claims(summary: str, max_claims: int = MAX_CLAIMS) -> list[str]:
    """把摘要拆成原子断言（启发式：句 → 逗号子句，短碎片并入前一条）。

    刻意**不**用 LLM 拆：拆解本身多一次调用，且小模型的拆解质量不稳定
    （实测会把「作者整理了 8 个 Skill」拆出「8 个」这种无主语碎片）。
    规则拆虽然粗，但确定、可复现、零成本。
    """
    text = (summary or "").strip()
    if not text:
        return []
    claims: list[str] = []
    for sentence in re.split(r"[。！？；\n]+", text):
        sentence = sentence.strip(" ，,、")
        if not sentence:
            continue
        for piece in re.split(r"[，,]", sentence):
            piece = piece.strip(" 。；、")
            if not piece:
                continue
            if claims and len(piece) < CLAIM_MIN_CHARS:
                claims[-1] = f"{claims[-1]}，{piece}"
            else:
                claims.append(piece)
    # 超上限时合并最短的相邻对（保信息，不丢尾部）
    while len(claims) > max_claims:
        i = min(range(len(claims) - 1), key=lambda k: len(claims[k]) + len(claims[k + 1]))
        claims[i:i + 2] = [f"{claims[i]}，{claims[i + 1]}"]
    return [c for c in claims if len(c) >= 4]


# ---------------------------------------------------------------- 证据检索


def _chunks(source: str, size: int = CHUNK_CHARS,
            overlap: int = CHUNK_OVERLAP) -> list[str]:
    """固定窗口切片（不依赖标点——ASR 文本标点稀少且不可靠）。"""
    text = (source or "").strip()
    if not text:
        return []
    step = max(1, size - overlap)
    out = [text[i:i + size] for i in range(0, len(text), step)]
    # 末尾窗口太短就并进前一片
    if len(out) > 1 and len(out[-1]) < size // 2:
        out[-2] += out[-1]
        out.pop()
    return out


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def retrieve(claims: list[str], source: str,
             top_k: int = TOP_K) -> list[list[tuple[int, str]]]:
    """为每条断言检索最相关的原文片段。返回 [[(片段全局序号, 文本), ...], ...]。"""
    from core.embeddings import embed_batch

    chunks = _chunks((source or "")[:SOURCE_LIMIT])
    if not chunks or not claims:
        return [[] for _ in claims]
    vecs = embed_batch(chunks)
    claim_vecs = embed_batch(claims)
    out: list[list[tuple[int, str]]] = []
    for cv in claim_vecs:
        scored = sorted(
            ((_cos(cv, v), i) for i, v in enumerate(vecs)),
            reverse=True,
        )[:top_k]
        out.append([(i + 1, chunks[i]) for score, i in scored if score > 0])
    return out


# ---------------------------------------------------------------- 判定


def _call(prompt: str, timeout: int = 120) -> dict | None:
    from core.schema_llm import _log_call

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,        # thinking 模型必须关，否则 content 为空
        "format": "json",
        "options": {"temperature": 0.1, "num_predict": 1200, "num_ctx": 8192},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — 模型异常按「无输出」返回，调用方不落库
        _log_call(MODEL, "factcheck", 0, 0, 0, ok=False)
        return None
    _log_call(MODEL, "factcheck",
              int(data.get("prompt_eval_count") or 0),
              int(data.get("eval_count") or 0),
              int(data.get("total_duration") or 0) // 1_000_000)
    content = (data.get("message") or {}).get("content", "") or ""
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _render(claims: list[str], evid: list[list[tuple[int, str]]]) -> str:
    blocks = []
    for n, (claim, hits) in enumerate(zip(claims, evid), 1):
        lines = [f"【断言 {n}】{claim}", "候选片段："]
        for idx, text in hits:
            lines.append(f"{idx}) {text}")
        if not hits:
            lines.append("（未检索到候选片段）")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def check_summary(summary: str, source: str, *,
                  top_k: int = TOP_K, timeout: int = 120) -> FactReport:
    """逐条断言核验，返回聚合报告。模型失败时 verdicts 为空、score=0。

    调用方**不要**把「score=0 且 verdicts 为空」当成 suspect：
    那是「没判」，不是「判成错」——模型故障和摘要编造是两回事。
    """
    report = FactReport()
    claims = split_claims(summary)
    if not claims:
        return report
    evid = retrieve(claims, source, top_k=top_k)
    report.retrieval_failed = all(not h for h in evid)
    prompt = PROMPT.format(blocks=_render(claims, evid))
    result = _call(prompt, timeout=timeout)
    if not result or not isinstance(result.get("verdicts"), list):
        return report

    by_claim = {}
    for item in result["verdicts"]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("claim") or "").strip()
        if key:
            by_claim[key] = item

    # 按原断言顺序对齐（模型可能漏项或改字，用前缀匹配兜底）
    for n, claim in enumerate(claims):
        item = by_claim.get(claim)
        if item is None:
            item = next((v for k, v in by_claim.items()
                         if k.startswith(claim[:12]) or claim.startswith(k[:12])), {})
        label = str(item.get("label") or "").strip().lower()
        if label not in ("supported", "contradicted", "unsupported"):
            label = "unsupported"
        verdict = ClaimVerdict(claim=claim, label=label)
        raw_ev = str(item.get("evidence") or "").strip()
        num = re.search(r"\d+", raw_ev)
        if num:
            idx = int(num.group(0))
            valid = {i for i, _ in evid[n]}
            if idx in valid:
                verdict.evidence_index = idx
                verdict.evidence_text = next(t for i, t in evid[n] if i == idx)
                verdict.evidence_ok = True
        report.verdicts.append(verdict)
        if label == "supported":
            report.supported += 1
        elif label == "contradicted":
            report.contradicted += 1
        else:
            report.unsupported += 1

    total = len(report.verdicts)
    report.score = report.supported / total if total else 0.0
    return report
