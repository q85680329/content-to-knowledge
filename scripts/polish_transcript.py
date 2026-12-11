#!/usr/bin/env python
"""转录纠错层：把 ASR 输出修成可读的正文。

为什么需要这一层、Prompt 为什么用标签当锚点、三道护栏怎么定的，
见 docs/step3.5-transcript-polish.md。这里是实现。

三个约束写死在代码里，不要绕过：
1. 不覆盖 transcripts.text。原文是证据，纠错结果单独存 polished 列。
2. 质量闸门不通过就判 rejected 并用原文，宁可不动也不能让模型改写。
3. 这一步必须在第一次上传 ima 之前跑完——ima 没有「更新文件内容」的接口，
   同名文件传第二次会被 dedupe 直接跳过。

用法
----
  python scripts/polish_transcript.py --dry-run        # 只统计待处理条数
  python scripts/polish_transcript.py --limit 5        # 先抽 5 条看效果
  python scripts/polish_transcript.py                  # 全量（跳过已 ok 的）
  python scripts/polish_transcript.py --force          # 全部重跑
  python scripts/polish_transcript.py --show <native_id>  # 打印某条的原文与纠错对照
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from core.drift import audit  # noqa: E402
from core.hallucination import numeric_drift  # noqa: E402
from core.grounding import mask_sensitive, unmask  # noqa: E402
from core.store import connect  # noqa: E402
from core.transcript_clean import ALL_TERMS, TERM_WRONG  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
ROWS = ROOT / "scripts" / "rows.json"

OLLAMA = "http://127.0.0.1:11434/api/generate"
MODEL = "qwen3.5:9b"
# 占位符保真：默认关闭。
#
# 实测（2026-12-04）：qwen3.5:9b 会把占位符整段当噪音丢弃，
# 一段 970 字正文送入 14 个占位符，输出里一个都没保留（14/14 MISSING）。
# 模型在重写正文时不会照抄 ⟦E1⟧ 这种符号，于是掩码不但防不住数字漂移，
# 反而让「原文数字被模型改写」变成「原文数字被直接删掉」——更糟。
#
# 数字保真现在靠三件事：
#   1. prompt 硬性要求「原文每一个数字、版本号、型号必须原样保留」
#   2. prompt 里 anchor 明确标为【参考资料·不要输出】，避免标签被抄进正文
#   3. core.grounding 的 MISSING 检测（即使将来重新开启掩码，
#      占位符丢失也会被拦住重试，不再静默丢内容）
#
# --mask 保留为可选项，供将来换用更听话的模型时对比。
USE_MASK = False
TEMPERATURE = 0.2
NUM_CTX = 8192
MAX_CHUNK = 3000          # 单块字数，超了按句切开分别纠错
MIN_CHARS = 50            # 输出短于这个判失败
RATIO_LOW, RATIO_HIGH = 0.80, 1.30   # 长度比安全带
EN_TOKEN_KEEP = 0.5       # 英文词保全率下限，低于这个判 rejected

# polish_note 里以这些前缀开头的段属于「确定性正向修正」，不算数字漂移，
# 不能当 suspect 隔离（2026-12-07：数量词纠回与术语纠正同性质）。
_NOTE_NOT_DRIFT = ("术语纠正", "数量词纠回")

PROMPT = """下面是一段语音识别（ASR）的中文口播，错字很多：专有名词被听错、没有标点、混着繁体字。

{anchor}
{term_hint}
请做四件事，只输出修订后的正文，不要解释、不要加标题：
1. 把上面这些词在原文里被听错的形态改回来
2. 纠正其它明显的同音错字，包括视频/AI 领域的术语（首尾帧、图生视频、长宽比、运镜）
3. 补标点，按语义合理分段
4. 繁体字一律转成简体

硬性要求：
- 不能增加原文没有的信息，不能改写成书面语，保持口语原样；拿不准的地方保留原样。
- 原文里的每一个数字、版本号、型号必须原样保留，一个都不能改、不能省、不能换算。
- 只输出修订后的正文，不要输出任何参考资料、标签、标题、说明。
- 专有名词只改「错字」，不改「写法形态」。原文里已经是正确的专名
  （如 Antigravity、ChatGPT、DeepSeek、Claude），必须原样保留——
  不要擅自加连字符（Anti-Gravity）、加空格（Anti Gravity）或改大小写。
  判据：把这个词拿出来单看，它本身拼写没错，就不要动它。
  （2026-12-05 实测：原文「反重力Antigravity」被纠成「反重力 Anti-Gravity」，
   专名没错却多了连字符，属于过度纠错。）

原文：
{text}"""

PROMPT_NO_TAGS = """下面是一段语音识别（ASR）的中文口播，错字很多：专有名词被听错、没有标点、混着繁体字。

{term_hint}
请做三件事，只输出修订后的正文，不要解释、不要加标题：
1. 纠正明显的同音错字，包括视频/AI 领域的术语
2. 补标点，按语义合理分段
3. 繁体字一律转成简体

硬性要求：
- 不能增加原文没有的信息，不能改写成书面语，保持口语原样；拿不准的地方保留原样。
- 原文里的每一个数字、版本号、型号必须原样保留，一个都不能改、不能省、不能换算。
- 只输出修订后的正文，不要输出任何参考资料、标签、标题、说明。
- 专有名词只改「错字」，不改「写法形态」。原文里已经是正确的专名
  （如 Antigravity、ChatGPT、DeepSeek、Claude），必须原样保留——
  不要擅自加连字符（Anti-Gravity）、加空格或改大小写。

原文：
{text}"""


# ---------------------------------------------------------------- 取数


def load_tags() -> dict[str, list[str]]:
    """标签只在原始采集结果里，数据库没有这一列。按 native_id 建映射。"""
    if not ROWS.exists():
        return {}
    rows = json.loads(ROWS.read_text(encoding="utf-8"))
    out: dict[str, list[str]] = {}
    for row in rows:
        native_id = str(row.get("file", "")).removeprefix("collection-").removesuffix(".md")
        tags = [str(t).strip() for t in (row.get("tags") or []) if str(t).strip()]
        if tags:
            out[native_id] = tags
    return out


def load_pending(conn: sqlite3.Connection, *, force: bool, limit: int,
                 only_uids: list[str] | None = None) -> list[dict]:
    """待纠错条目。

    口径必须与守护的 count_pending() 一致（2026-12-04 修正）：
    守护只认 polish_status in ('not_requested', 'failed')，而这里原来用
    `!= 'ok'`——把 **rejected 终态也算成待办**。rejected 是「闸门判定不通过、
    保留原文」的终态条目（实测 209 条，其中 135 条只有 20 来字），
    每轮都被重跑一遍，纯烧 GPU 且永远还是 rejected。

    另外字数太短的（<MIN_CHARS*2）直接跳过：20 字的片段纠错没有意义，
    模型输出必然低于 MIN_CHARS 被闸门拒掉，纯浪费一次调用。

    only_uids：精确指定要重跑的条目（--only 参数）。用于修复存量问题
    （如某条被过度纠错、某条术语没纠正），避免全量 --force 重跑烧 GPU。
    """
    sql = """
        select t.uid, t.native_id, t.text, t.chars, i.title,
               t.polished, t.polish_status, t.polish_note
        from transcripts t
        join items i on i.uid = t.uid
        where t.status = 'ok' and t.chars > 0
    """
    if only_uids:
        # 显式点名要跑某条时不再套 keep_status 过滤：drop 只是「不收录」，
        # 不代表这条稿子不该有正确的纠错结果。若以后被复活（keep），
        # 手上必须是纠错过的稿子，而不是退回的原文。默认路径仍排除 drop。
        marks = ",".join("?" * len(only_uids))
        sql += f" and t.uid in ({marks})"
    else:
        sql += " and coalesce(i.keep_status, '') != 'drop'"
        if not force:
            sql += " and t.polish_status in ('not_requested', 'failed')"
    sql += " order by t.chars desc"
    rows = [dict(r) for r in conn.execute(sql, tuple(only_uids) if only_uids else ())]
    if limit:
        rows = rows[:limit]
    return rows


def mark_too_short(conn: sqlite3.Connection, threshold: int) -> int:
    """把过短的转录落成终态 rejected。

    为什么必须落终态：守护的待纠错计数口径是 polish_status in
    ('not_requested','failed')。若只是「跳过」，这些条目永远停在
    not_requested，守护每轮都认为还有活干 → 空转到退出为止。

    20 字的片段纠错没有意义：模型输出必然短于 MIN_CHARS 被闸门拒掉，
    每轮白烧一次模型调用，且结果永远是 rejected。
    """
    cur = conn.execute(
        """
        update transcripts
        set polish_status = 'rejected',
            polish_note = '原文仅 ' || chars || ' 字，过短无需纠错，保留原文'
        where status = 'ok' and chars > 0 and chars < ?
          and polish_status in ('not_requested', 'failed')
        """,
        (threshold,),
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------- 模型


def check_ollama(model: str) -> None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=5) as resp:
            names = [m.get("name", "") for m in json.loads(resp.read()).get("models", [])]
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"连不上 ollama（{exc}）。先运行：ollama serve") from exc
    if not any(n.split(":")[0] == model.split(":")[0] for n in names):
        raise SystemExit(f"模型 {model} 不在本地。先运行：ollama pull {model}")


class TokenRepeatError(RuntimeError):
    """ollama 因 token 重复中止请求（HTTP 500）。

    触发条件：模型在生成时陷入重复循环，ollama 的 repeat guard 中止生成。
    实测样本：
      - 原文是 662 个 "No no no…"（ASR 退化）→ 模型跟着重复 → 500；
      - 原文是重复句式对白（"没有鱼吃给你吃！没有鲍鱼给你吃！"）→ 同理。

    为什么单独识别：这不是「服务不可达」，重试也没用（同样的输入必然
    再次重复）。当普通失败处理的话，条目会永远停在 failed，
    守护每轮都重试 → 又是「无进展」的死循环。
    """


def call_ollama(prompt: str, timeout: int = 600) -> str:
    body = json.dumps(
        {
            "model": MODEL,
            "prompt": prompt,
            "stream": False,
            "think": False,   # qwen3.5 的思考模式慢 3 倍且对这一任务无收益
            "options": {
                "temperature": TEMPERATURE,
                "num_predict": 4000,
                "num_ctx": NUM_CTX,
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (json.loads(resp.read()).get("response") or "").strip()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        if "token repeat limit" in detail:
            raise TokenRepeatError(f"模型陷入重复循环：{detail}") from exc
        raise


def build_term_hint(text: str) -> str:
    """从术语表里挑出「这段原文里真的出现了」的错写形态，作为对照提示。

    为什么需要（2026-12-05 用户反馈）：
    「汤爆了」应为「夯爆」——模型自己不知道这是「夯爆」的音近误听，
    单靠 prompt 的「纠正同音错字」纠正不了。但术语表里有正确答案，
    把「ASR 错写 → 正确写法」直接摆出来，模型就能照着改。
    这正是用户说的「你搞得比它准，就可以拿来对照」。

    只注入命中的条目，不整表灌进去——整表会稀释注意力且浪费 token。
    """
    hits: list[str] = []
    for wrong, right in TERM_WRONG.items():
        pattern, flags = _term_pattern(wrong)
        if re.search(pattern, text, flags=flags):
            hits.append(f"{wrong} → {right}")
    if not hits:
        return ""
    # 去重并限长
    uniq = list(dict.fromkeys(hits))[:8]
    return ("【术语对照·不要输出】以下词在原文里可能是 ASR 听错的形态，"
            "请按右边的正确写法纠正（只改这些词的写法，别动其它内容）：\n"
            + "、".join(uniq) + "\n")


def build_prompt(text: str, tags: list[str], title: str) -> str:
    term_hint = build_term_hint(text)
    # 【2026-12-07 标题锚点】标题是用户自己写的，比 ASR 可靠。
    # 实测「20 个工具」被纠错成「2 个」、「十佳」被听成「释迦个人」，
    # 错误再扩散进摘要 → 忠实度/数字漂移连环报警。锚点明确禁止改数值与专名。
    # 开源实践：RLLM-CF 三阶段与 Whisper 后处理模板都要求「保留数字、
    # 无法确定就返回原文」；ASR-EC Benchmark 实测无条件 LLM 纠错反而抬高 CER。
    from core.title_anchor import title_anchor_line
    title_anchor = title_anchor_line(title)

    # 标签是最可靠的锚点：用户自己打的词就写在那儿，等于告诉模型「这段话里该出现什么」
    anchors = [t for t in tags if 1 < len(t) <= 20][:12]
    if anchors:
        anchor_line = (
            "【参考资料·不要输出】用户给这条视频打的标签：" + "、".join(anchors)
            + "\n（这些正是原文里出现过的产品名或主题词，被 ASR 听成了别的样子。"
            + "仅供你判断哪些词该被纠正回来，绝对不要把这段参考资料写进你的输出。）"
        )
        if title_anchor:
            anchor_line += "\n" + title_anchor
        return PROMPT.format(anchor=anchor_line, term_hint=term_hint, text=text)
    # 没有标签时退回标题：标题里的英文词通常就是产品名
    title_en = re.findall(r"[A-Za-z][A-Za-z0-9._+-]{2,}", title or "")
    if title_en or title_anchor:
        parts = []
        if title_en:
            parts.append("【参考资料·不要输出】这段视频谈到的产品/工具有："
                         + "、".join(dict.fromkeys(title_en))[:200]
                         + "\n（仅供你判断哪些词该被纠正回来，绝对不要写进你的输出。）")
        if title_anchor:
            parts.append(title_anchor)
        return PROMPT.format(anchor="\n".join(parts), term_hint=term_hint, text=text)
    return PROMPT_NO_TAGS.format(term_hint=term_hint, text=text)


def split_chunks(text: str, size: int = MAX_CHUNK) -> list[str]:
    """超长转录按句切块。跨块的产品名锚定会丢失，这是已知损失。"""
    if len(text) <= size * 1.8:
        return [text]
    parts: list[str] = []
    buf = ""
    for sentence in re.split(r"(?<=[。！？!?\n])", text):
        if buf and len(buf) + len(sentence) > size:
            parts.append(buf)
            buf = ""
        buf += sentence
    if buf.strip():
        parts.append(buf)
    return parts


# ---------------------------------------------------------------- 质量闸门


def gate(raw: str, out: str) -> tuple[bool, str]:
    """不通过就用原文。宁可不动，也不能让模型悄悄改写。

    2026-12-05 增设两道「致幻漂移」判据（core.drift）：
      · 编造：输出大量字原文根本没有（等长替换骗过长度比闸门）
      · 数字改写：同一位置的数字值被换掉（13→3 这类语义反转）
    旧闸门只有长度比与英文词保全，两类错误都能漏网——实测存量里有
    「原文 377 字 → 纠错 732 字」的历史脏数据仍是 ok 状态。
    """
    text = out.strip()
    if len(text) < MIN_CHARS:
        return False, f"输出过短（{len(text)} 字）"

    ratio = len(text) / max(len(raw), 1)
    if ratio < RATIO_LOW:
        return False, f"长度比 {ratio:.2f}，疑似删内容"
    if ratio > RATIO_HIGH:
        return False, f"长度比 {ratio:.2f}，疑似自己加内容"

    # 英文专有名词不能整批消失——那是模型把技术名词「翻译」掉了的典型症状。
    # 阈值放到一半：允许个别词被纠正成正确拼写，但不允许整段英文蒸发。
    tokens = {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9._+-]{3,}", raw)}
    if len(tokens) >= 3:
        low = text.lower()
        kept = sum(1 for t in tokens if t in low)
        if kept / len(tokens) < EN_TOKEN_KEEP:
            return False, f"英文词只剩 {kept}/{len(tokens)}"

    # 致幻漂移：编造 + 数字改写（core.drift 的确定性判据）
    report = audit(raw, text)
    if not report.ok:
        return False, report.summary()

    return True, ""


# ---------------------------------------------------------------- 数字保真
# numeric_drift 在 core/hallucination.py：与 whisper 幻觉检测同层，
# detect_hallucination.py 的存量补扫也复用同一实现。


# ---------------------------------------------------------------- 主流程


def _term_pattern(term: str) -> tuple[str, int]:
    """生成术语的匹配正则与 flags。

    英文术语允许中间有空格/连字符变体（chat gpt / chat-gpt 都算），
    且左右不允许紧跟字母数字（汉字可以）。
    """
    if re.search(r"[a-zA-Z]", term):
        # 按「词段」切分，段间允许 0~N 个空格/连字符/下划线。
        #   "anti gravity" → anti[\s\-_]*gravity
        # 这样 Antigravity / Anti Gravity / Anti-Gravity / anti gravity
        # 全部命中同一个键，避免「原文已对、模型改成另一种形态」修不回来。
        parts = re.split(r"[\s\-_]+", term)
        parts = [p for p in parts if p]
        if not parts:
            return re.escape(term), re.IGNORECASE
        inner = r"[\s\-_]*".join(re.escape(p) for p in parts)
        pattern = r"(?<![A-Za-z0-9])" + inner + r"(?![A-Za-z0-9])"
        return pattern, re.IGNORECASE
    return re.escape(term), 0


def apply_term_fixes(source: str, polished: str) -> tuple[str, int]:
    """按术语表对纠错结果做确定性替换。返回 (新文本, 替换处数)。

    两类行为，分开处理：

    A. 错写纠正（TERM_WRONG）：原文里出现的是 ASR 错写形态
       （汤爆 / Gremini / Teenage / Chadcat）→ 换成正确写法。
       条件：原文命中该错写。模型不认得的音近错写靠提示词纠正不了
       （实测给了术语对照表，模型仍把「汤爆」写成「汤爆啦」），
       所以这里做确定性兜底。

    B. 形态归一（TERM_CANONICAL）：统一大小写与连字符形态
       （chatgpt → ChatGPT、Anti-Gravity → Antigravity）。
       条件：原文命中该变体。
       这同时修掉「过度纠错」——原文本就是 Antigravity 时，
       模型若改成了 Anti-Gravity，这里会还原回去。
    """
    if not polished:
        return polished, 0
    result = polished
    fixed = 0
    for term, right in ALL_TERMS.items():
        pattern, flags = _term_pattern(term)
        if not re.search(pattern, source, flags=flags):
            continue  # 原文里没有这个形态 → 不动
        result, n = re.subn(pattern, right, result, flags=flags)
        if n:
            fixed += n
    return result, fixed


def polish_one(row: dict, tags_by_id: dict[str, list[str]]) -> tuple[str, str, str]:
    """返回 (正文, 状态, 备注)。状态是 ok / rejected / failed。"""
    raw = row["text"]
    tags = tags_by_id.get(str(row["native_id"]), [])

    # 数字/专名先换成占位符：模型拿不到原料，就没法把 Gitabee 改成 GitHub、
    # 也无法凭空增删数字。输出后由代码逐字回填；占位符被改写按失败重试。
    #
    # 关键：整段文本只掩码一次，再切块，各块共用同一份映射。
    # 否则每块的 ⟦E1⟧ 各自从 1 计数，回填时张冠李戴，英文专名会凭空消失
    # （闸门会以「英文词只剩 2/6」把整条拒掉）。
    masked = mask_sensitive(raw) if USE_MASK else None
    source = masked.text if masked else raw

    chunks = split_chunks(source)
    pieces: list[str] = []
    for chunk in chunks:
        prompt = build_prompt(chunk, tags, row.get("title") or "")
        last_err = ""
        for attempt in range(1, 3):
            try:
                output = call_ollama(prompt)
                if masked:
                    restored, problems = unmask(output, masked)
                    if problems:
                        # 被改写（模型造了新占位符）或丢失（模型删掉了
                        # 该处内容）都必须重试：前者会填错，后者会静默丢数字。
                        raise ValueError("占位符异常：" + ",".join(problems[:3]))
                else:
                    restored = output
                pieces.append(restored)
                break
            except TokenRepeatError as exc:
                # 模型陷入重复循环：重试无用（同样输入必然再次重复），
                # 也不该停在 failed 让守护每轮重试。
                # 落 rejected 终态（保留原文，不纠错），转人工。
                return "", "rejected", f"TokenRepeatError: {exc}"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt == 2:
                    return "", "failed", last_err
                time.sleep(2)

    merged = "\n\n".join(p.strip() for p in pieces if p.strip())

    # 术语兜底：模型不认得的音近错写，靠提示词里的对照表纠正不了
    # （实测「汤爆」给了对照表仍被改写成「汤爆啦」——模型不知道这是
    # 「夯爆」的误听，术语表只是提示，不是它自身的语言知识）。
    # 所以纠错输出后再用规则确定性地替换一遍：
    # 只替换「原文里确实是错写形态」的词——原文正确的地方不动。
    merged, term_fixed = apply_term_fixes(raw, merged)

    ok, reason = gate(raw, merged)
    if not ok:
        return "", "rejected", reason
    note = numeric_drift(raw, merged)
    if term_fixed:
        note = (note + "｜" if note else "") + f"术语纠正 {term_fixed} 处"
    return merged, "ok", note


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只统计，不调模型")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 条")
    parser.add_argument("--force", action="store_true", help="已 ok 的也重跑")
    parser.add_argument("--show", default="", help="打印某条的原文与纠错对照")
    parser.add_argument("--model", default="", help="覆盖模型名")
    parser.add_argument("--no-mask", action="store_true", help="关闭数字/专名占位符（仅调试 A/B 用）")
    parser.add_argument("--only", default="",
                        help="只重跑指定 uid（逗号分隔，可重复）；用于定点修复存量条目")
    parser.add_argument("--workers", type=int, default=2,
                        help="并发数，需要 ollama 的 OLLAMA_NUM_PARALLEL 不小于此值")
    args = parser.parse_args()

    global MODEL, USE_MASK
    if args.model:
        MODEL = args.model
    if args.no_mask:
        USE_MASK = False

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row

    if args.show:
        row = conn.execute(
            "select t.native_id, t.text, t.polished, t.polish_status, t.polish_note, i.title"
            " from transcripts t join items i on i.uid=t.uid where t.native_id = ?",
            (args.show,),
        ).fetchone()
        if not row:
            print("没找到")
            return 1
        print(f"标题：{row['title']}\n状态：{row['polish_status']} {row['polish_note']}\n")
        print("=== 原文 ===")
        print(row["text"])
        print("\n=== 纠错后 ===")
        print(row["polished"] or "（未处理）")
        return 0

    tags_by_id = load_tags()
    # 过短条目先落终态（否则守护永远等不到「待纠错清零」）
    short_marked = mark_too_short(conn, MIN_CHARS * 2)
    if short_marked:
        print(f"过短条目（<{MIN_CHARS * 2} 字）落终态 rejected：{short_marked} 条")
    only_uids = [u.strip() for u in args.only.split(",") if u.strip()] or None
    pending = load_pending(conn, force=args.force, limit=args.limit, only_uids=only_uids)

    total_done = conn.execute(
        "select count(*) from transcripts where polish_status='ok'"
    ).fetchone()[0]

    transcribed = conn.execute(
        "select count(*) from transcripts where status='ok' and chars>0"
    ).fetchone()[0]
    print(f"有转录 {transcribed} 条")
    print(f"已纠错 {total_done} 条")
    print(f"本次待处理 {len(pending)} 条")

    if args.dry_run or not pending:
        if pending:
            est = sum(max(r["chars"], 300) / 1000 * 40 for r in pending)
            print(f"预估耗时约 {est / 60:.0f} 分钟（按 1000 字 40 秒估）")
            print("dry-run 结束，没有调用模型。")
        return 0

    check_ollama(MODEL)
    print(f"模型 {MODEL}，开始\n")

    counts = {"ok": 0, "rejected": 0, "failed": 0}
    started = time.time()

    def work(row: dict):
        began = time.time()
        text, status, note = polish_one(row, tags_by_id)
        return row, text, status, note, time.time() - began

    done_n = 0
    workers = max(1, args.workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, row): row for row in pending}
        for fut in as_completed(futures):
            try:
                row, text, status, note, took = fut.result()
            except Exception as exc:  # noqa: BLE001
                row = futures[fut]
                text, status, note, took = "", "failed", f"{type(exc).__name__}: {exc}", 0.0
            counts[status] += 1
            done_n += 1

            # 【2026-12-07 修】force 重跑时若新稿被拒/失败，保留旧 polished，
            # 不能写空——原来 ok 的纠错稿是资产，被一次采样波动（temperature=0.2
            # 不为 0，同一条两次结果可能一 ok 一 rejected）清成空串就是纯损失。
            # 非 force（正常流水线）时旧稿本就为空，逻辑不受影响。
            old_polished = (row.get("polished") or "").strip()
            if status != "ok" and old_polished:
                kept_note = (row.get("polish_note") or "").strip()
                note = (kept_note + " ｜ " if kept_note else "") + \
                    f"[force重跑{status}，保留旧稿：{note[:60]}]"
                text = old_polished
                # status 保持 rejected 记账（反映本次模型判定），但库里留旧稿。
                # 用 polish_status='ok' 写回，避免把已 ok 的资产降级。
                write_status = "ok"
            else:
                write_status = status
            # 【G9 2026-12-07】LLM 纠错会把被偏置抖坏的量词「改得更通顺」：
            # 实测标题「16 万星」→ ASR「16 万新」→ LLM「16 万个新」（自己补了
            # 个「个」）。用标题做确定性纠回，判据见 core/quantity_fix.py。
            if status == "ok" and text:
                from core.quantity_fix import fix_quantity_near_homophone
                fixed, q_fixes = fix_quantity_near_homophone(
                    row.get("title") or "", text)
                if q_fixes:
                    text = fixed
                    note = ((note + " ｜ ") if note else "") + \
                        "数量词纠回：" + "；".join(q_fixes)
            conn.execute(
                "update transcripts set polished=?, polish_status=?, polish_model=?, polish_note=?"
                " where uid=?",
                (text, write_status, MODEL, note, row["uid"]),
            )
            # 【2026-12-07 修2】只认 numeric_drift 的真漂移文案才算 suspect。
            # 「术语纠正 N 处」是确定性的正向修正（把音近错写改对），不是漂移；
            # 「数量词纠回」同理（按标题把被偏置抖坏的量词改回来）。
            # 原实现把整个 note 塞进「数字漂移：」flag，导致纯术语纠正条目被
            # 误标 suspect、主卷挂出「个别数字经纠错调整」的误导提示。
            # numeric_drift 的返回值用「；」连接多段、术语纠正用「｜」拼接，
            # 按「｜」分段剥掉这些修正段，剩下的才是真漂移。
            drift_part = "｜".join(
                seg for seg in (note or "").split("｜")
                if seg and not seg.startswith(_NOTE_NOT_DRIFT)
            )
            if status == "ok" and drift_part:
                # 数字漂移 → suspect 进人工复核清单。
                #
                # 这里必须【合并】而不是覆盖原有的 halluc_note：
                # 原实现用整段 JSON 覆盖，把 whisper 检测出的原始证据
                # （同一句连说3次 / 命中黑名单 / 片段）冲掉了——人工复核时
                # 只能看到「数字漂移」这一条，丢失了更严重的幻觉线索。
                #
                # 用 Python 解析而非 SQLite 的 json_* 函数：库里可能存着
                # 早期版本写入的非严格 JSON，json_extract 遇到它会直接报错，
                # 整个纠错批次因此中断。Python 侧容错更稳。
                row_note = conn.execute(
                    "select halluc_note from transcripts where uid=?", (row["uid"],)
                ).fetchone()
                old_flags, old_review = [], []
                if row_note and row_note[0]:
                    try:
                        old = json.loads(row_note[0])
                        if isinstance(old, dict):
                            old_flags = [str(f) for f in (old.get("flags") or [])]
                            old_review = [str(r) for r in (old.get("review") or [])]
                    except (json.JSONDecodeError, TypeError):
                        old_flags = [str(row_note[0])[:200]]  # 非严格 JSON：原文留证
                drift_flag = f"数字漂移：{drift_part}"
                # 【2026-12-07 修3】force 重跑同一条会反复累加相同 flag
                # （实测一条出现 3 条一模一样的「数字漂移：…」）。去重。
                if drift_flag not in old_flags:
                    old_flags.append(drift_flag)
                merged = json.dumps(
                    {"flags": old_flags, "review": old_review[:6]},
                    ensure_ascii=False,
                )
                conn.execute(
                    "update transcripts set halluc_status='suspect', halluc_note=? where uid=?",
                    (merged, row["uid"]),
                )
            conn.commit()

            raw_len = row["chars"]
            new_len = len(text) if text else raw_len
            mark = {"ok": "✓", "rejected": "·", "failed": "✗"}[status]
            tail = f"  {note}" if note else ""
            print(f"{mark} [{done_n}/{len(pending)}] {row['native_id']}  "
                  f"{raw_len}→{new_len} 字  {took:.0f}s{tail}", flush=True)

    elapsed = time.time() - started
    print(f"\n完成：ok {counts['ok']}　rejected {counts['rejected']}　failed {counts['failed']}"
          f"　耗时 {elapsed / 60:.1f} 分钟")

    checked = counts["ok"] + counts["rejected"]
    if checked and counts["rejected"] / checked > 0.3:
        print("⚠ rejected 超过 30%，prompt 可能有问题，先抽几条看 --show 再批量跑")
    if counts["ok"]:
        print("下一步：python scripts/summarize_batch.py --force 让总结基于纠错后的正文重跑")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
