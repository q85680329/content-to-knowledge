"""Q85（2026-12-05）：双写日志（人类 txt + 机器 JSONL）与 10MB×5 轮转。

此前 54 个日志文件 7.2M 全部 ``open(..., "a")`` 硬追加，pipeline.log 单文件
2.6M 无限增长；时间戳靠各脚本自己拼串，logging 模块零使用。

本模块给四个常驻进程（daemon/supervisor/watchdog/refresh）统一提供：

- txt 行：``[YYYY-MM-DD HH:MM:SS] 消息``——人读，控制台 /api/log 继续可用
- JSONL 行：``{"ts","level","step","uid","duration_ms","msg",...}``——
  机器读，``jq 'select(.level=="error")'`` 可筛
- 轮转：写前检查大小，超 10MB 则 .1→.2 … .4→.5 逐位平移后当前改 .1，
  最多保 5 份历史（os.replace 原子覆盖，无窗口期丢行）

JSONL 侧车文件名 = 原日志名换 .jsonl 后缀；控制台 /api/logs 只列 *.log，
侧车不会出现在面板文件清单里。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_BYTES = 10 * 1024 * 1024  # 单文件上限（验收：≤10MB）
KEEP = 5                      # 保留历史份数 .1~.5


def _rotate(path: Path) -> None:
    """超限时把当前文件挪到 .1，历史逐位后移，最旧的 .5 被覆盖。"""
    try:
        if not path.exists() or path.stat().st_size < MAX_BYTES:
            return
        for i in range(KEEP - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            if src.exists():
                src.replace(path.with_name(f"{path.name}.{i + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
    except Exception:
        # 轮转失败不拦写日志——丢轮转好过丢日志
        pass


class DualLogger:
    """txt + JSONL 双写，都带轮转。所有 IO 失败静默（日志不能拖垮业务）。"""

    def __init__(self, log_path: Path, step: str) -> None:
        self.txt = Path(log_path)
        self.jsonl = self.txt.with_suffix(".jsonl")
        self.step = step

    def write(self, message: str, *, level: str = "info",
              uid: str = "", duration_ms: int | None = None,
              **fields: Any) -> None:
        now = datetime.now()
        line = f"[{now:%Y-%m-%d %H:%M:%S}] {message}"
        _rotate(self.txt)
        try:
            self.txt.parent.mkdir(parents=True, exist_ok=True)
            with self.txt.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

        record: dict[str, Any] = {
            "ts": now.isoformat(timespec="milliseconds"),
            "level": level,
            "step": self.step,
            "msg": message,
        }
        if uid:
            record["uid"] = uid
        if duration_ms is not None:
            record["duration_ms"] = duration_ms
        record.update(fields)
        _rotate(self.jsonl)
        try:
            self.jsonl.parent.mkdir(parents=True, exist_ok=True)
            with self.jsonl.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass
