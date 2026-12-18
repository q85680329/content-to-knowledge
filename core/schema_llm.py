"""Q46（2026-12-05）：JSON Schema 约束解码。

此前三处 LLM 调用都只传 ``"format": "json"``——那只保证「输出是 JSON」，
不保证**字段名对、类型对、取值在枚举里**。于是：
- 质检的 ``type`` 偶尔吐出 ``"knowlege"``（拼错）→ 落到 unknown 桶
- ``score`` 偶尔是字符串 ``"8"`` → ``int()`` 抛异常 → 整条判成「LLM 无输出」
  → 默认 keep（本该 drop 的低价值条目被放行）
- 忠实度的 ``problems`` 数组偶尔写成对象 → 解析失败 → 判定失效

Ollama 0.40 的 ``/api/chat`` 支持把 JSON Schema 直接传给 ``format``，
由模型侧做约束解码——输出必然满足 schema。本模块提供三处共用的 schema
与调用封装，避免各写各的。

注意：**必须同时传 ``think: false``**。qwen3.5 是 thinking 模型，
思考会吃光 ``num_predict`` 预算，导致 content 为空（实测 num_predict=120
时 content 是空串，done_reason=length）。这是比 JSON 解析更隐蔽的坑。
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

# 质检：价值过滤的判定
QUALITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": ["knowledge", "shopping", "entertainment", "low"],
        },
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
        "reason": {"type": "string"},
    },
    "required": ["type", "score", "reason"],
}

# 忠实度：摘要里有没有原文支撑不了的说法
# 【Q52 2026-12-05】加 claims：RAGAS 风格的断言分解。
# 分数 = 被蕴含的断言数 / 断言总数（faithfulness 口径）。
FAITHFULNESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    # p4（2026-12-07）：**不再要 problems 自由文本与 claims 分解**。
    #
    # 实测原因：加了 violations/omissions 之后，模型开始在 problems 里
    # 长篇大论（一条 541 字的证据写成 1300 字），900 token 全被吃掉、
    # JSON 被截断 → 解析失败 → 整批 unknown。一条 76~176 秒还白跑。
    #
    # 设计取舍：判定只需要回答「有没有硬违规、是哪个类型」。
    # 分数（RAGAS）只是模型的主观汇总，与 violations 冲突时本来就以
    # violations 为准，去掉它不损失判别力，却把输出从 1300 字压到几十字
    # （多数条目 violations=[] ⇒ 十几 token 就结束）。
    "properties": {
        "violations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "type": {"type": "string"},
                },
                "required": ["claim", "type"],
            },
        },
        "omissions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["violations"],
}


# Q73：LLM 调用记账。写入失败**绝不能**影响调用本身——
# 成本统计是辅助功能，不能因为它把主流程搞挂。
#
# E5（2026-12-16）：从 4.1GB 主库 catalog.sqlite3 拆到专用小库
# llm_calls.sqlite3。原来每笔记账都要跟守护 / 摘要 / 重建抢主库写锁，
# 失败记录直接丢；小库只有这一路写者，锁冲突从根上消失。
# 旧库历史不清空，读者经 core.llm_ledger.ledger_reader() 合并读取。
_CALL_DB = Path(__file__).resolve().parents[1] / "config" / "state" / "llm_calls.sqlite3"
_READY_DBS: set[str] = set()


def _call_table_exists(path: Path) -> bool:
    """只读探测账本表是否已经建好（不拿写锁、不等锁）。"""
    import sqlite3
    if not path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1)
        try:
            return bool(conn.execute(
                "select count(*) from sqlite_master "
                "where type='table' and name='llm_calls'").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _ensure_call_db(path: Path) -> None:
    """首次写入前幂等建表；表已存在时只读探测直接返回，不抢写锁。"""
    key = str(path)
    if key in _READY_DBS:
        return
    if _call_table_exists(path):
        _READY_DBS.add(key)
        return
    from core.llm_ledger import ensure_ledger
    ensure_ledger(path)
    _READY_DBS.add(key)


def _log_call(model: str, task: str, prompt_tokens: int, eval_tokens: int,
              duration_ms: int, *, ok: bool = True) -> None:
    """记一条 LLM 调用（token 数 + 耗时）。

    **写不进去不能静默**——之前这里 `except: pass`，结果守护进程持写锁时
    成本记录整段丢失（实测：守护在写库时记账全部失败，报告里 0 条记录，
    看不出是「没调用」还是「记不上」）。

    现在：写专用小库（不与 4.1GB 主库抢锁）+ 短退避，仍失败就打到
    stderr，让控制台的日志里能看到「成本记账失败」。
    """
    try:
        from datetime import datetime, timezone
        import sqlite3
        import time
        try:
            _ensure_call_db(_CALL_DB)
        except sqlite3.OperationalError:
            # 建表也会撞锁：本轮跳过，insert 循环下面还有短退避。
            pass
        conn = sqlite3.connect(_CALL_DB, timeout=2)
        try:
            params = (task or "", model or "", 1 if ok else 0,
                      int(prompt_tokens or 0), int(eval_tokens or 0),
                      int(duration_ms or 0),
                      datetime.now(timezone.utc).isoformat(timespec="seconds"))
            # **这里刻意用短退避（3 次 × 2 秒），不用 core.db_retry 的
            # 20 次 × 30 秒**：记账是辅助功能，绝不能因为等锁把主流程拖住。
            # 2026-12-06 实测事故：rescore 每 10 条才 commit，第 2 条调用
            # 返回后记账撞上主连接未提交的写锁 → 等 10 分钟 → 整批 133 条
            # 零进展、进程 CPU 只有 0.28 秒，看起来像「模型卡死」。
            for attempt in range(3):
                try:
                    conn.execute(
                        "insert into llm_calls (task, model, ok, prompt_tokens, "
                        "eval_tokens, duration_ms, at) values (?,?,?,?,?,?,?)",
                        params,
                    )
                    conn.commit()
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) or attempt == 2:
                        raise
                    time.sleep(1.5)
        finally:
            conn.close()
    except Exception as exc:      # noqa: BLE001  记账失败不影响主流程
        print(f"[llm_cost] 记账失败：{exc}", file=sys.stderr)


def chat_json(
    host: str,
    model: str,
    prompt: str,
    schema: dict[str, Any],
    *,
    timeout: int = 300,
    num_predict: int = 800,
    num_ctx: int = 8192,
    temperature: float = 0.1,
    system: str = "",
    task: str = "",
    images: list[bytes] | None = None,
) -> dict[str, Any] | None:
    """带 schema 约束地调用 ollama，返回解析后的 dict。失败返回 None。

    失败一律返回 None 而不是抛异常——调用方的既有约定是「LLM 异常时
    默认保留」，改抛异常会让一批条目因为模型抖动被误处理。

    ``images`` 可选：给 vision 调用传 JPEG/PNG 原始字节（base64 由本函数做）。
    默认 None，三处既有文本调用的行为完全不变。
    """
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    user_message: dict[str, Any] = {"role": "user", "content": prompt}
    if images:
        user_message["images"] = [base64.b64encode(b).decode() for b in images]
    messages.append(user_message)
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        # thinking 模型必须显式关：否则思考吃光 num_predict，content 为空。
        "think": False,
        # Q46：传 schema 而非 "json"，字段与取值由模型侧约束。
        "format": schema,
        "options": {
            "temperature": temperature,
            "num_predict": num_predict,
            "num_ctx": num_ctx,
        },
    }
    request = urllib.request.Request(
        f"{host}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:      # noqa: BLE001  网络/模型异常一律按「无输出」处理
        _log_call(model, task, 0, 0, 0, ok=False)
        return None
    # Q73：记录这次调用的 token 数与耗时（成本可见）。
    _log_call(
        model, task,
        int(data.get("prompt_eval_count") or 0),
        int(data.get("eval_count") or 0),
        int(data.get("total_duration") or 0) // 1_000_000,
        ok=True,
    )
    content = (data.get("message") or {}).get("content", "") or ""
    if not content.strip():
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
