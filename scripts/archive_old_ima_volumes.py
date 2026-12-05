#!/usr/bin/env python
"""把 12-03 上传的 11 个旧卷改名归档（默认 dry-run）。

ima 没有删除能力，改名是唯一可逆的归档方式。这里只处理下面这份**冻结名单**，
不会碰到之后新生成的卷，也不会改文件内容。

远端接口有频率限制，脚本对所有列表/改名调用做退避重试；
默认 `--dry-run` 只读，确认清单后才用 `--apply` 真改。
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import ima_openapi as ima  # noqa: E402
from core.ima_target import kb_id  # noqa: E402  Q90：kb_id 单一来源

KB_ID = kb_id()
OLD_NAMES = [
    "02-音乐与乐器-2", "01-AI与编程-1", "01-AI与编程-2", "02-音乐与乐器-1",
    "03-穿搭与数码", "04-设计与剪辑", "05-生活与出行", "06-未归类-1",
    "06-未归类-2", "00-抖音收藏主题总结", "10-抖音-正文样本",
]
PREFIX = "旧版-"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def backoff(fn, *args, **kwargs):
    """对频率超限做退避；其他错误直接抛出。"""
    delays = [0, 30, 60, 120, 240]
    last = None
    for i, delay in enumerate(delays):
        if delay:
            log(f"接口限流，等待 {delay}s 后重试（第 {i + 1}/{len(delays)} 次）")
            time.sleep(delay)
        try:
            return fn(*args, **kwargs)
        except ima.ImaError as exc:
            last = exc
            rate_limited = (str(exc.code) == "200001" or "频率" in str(exc.msg))
            if not rate_limited or i == len(delays) - 1:
                raise
    raise last  # pragma: no cover


def walk(folder_id: str = "", depth: int = 0) -> list[dict]:
    out: list[dict] = []
    if depth > 3:
        return out
    items = backoff(ima.list_knowledge, KB_ID, folder_id=folder_id, limit=50)
    for item in items:
        out.append(item)
        if item.get("media_type") == ima.FOLDER_TYPE and item.get("media_id"):
            time.sleep(1.0)
            out.extend(walk(str(item["media_id"]), depth + 1))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真改名；默认只打印计划")
    args = ap.parse_args()

    log(f"扫描知识库 {KB_ID}，查找 {len(OLD_NAMES)} 个旧卷")
    items = walk()
    time.sleep(1.0)
    found: list[tuple[str, str, str]] = []  # (标题, media_id, 新标题)
    for name in OLD_NAMES:
        cands = [
            it for it in items
            if str(it.get("title") or "").strip().removesuffix(".md") == name
        ]
        if not cands:
            log(f"  ✗ 没找到：{name}")
            continue
        it = cands[0]
        title = str(it.get("title") or "").strip()
        if title.startswith(PREFIX):
            log(f"  = 已是归档名：{title}")
            continue
        found.append((title, str(it.get("media_id")), PREFIX + title))

    log(f"待改名 {len(found)} 个")
    for old, media_id, new in found:
        log(f"  {old}  →  {new}  ({media_id})")
    if not args.apply:
        log("dry-run：没有改动远端。确认清单后加 --apply。")
        return 0

    ok = fail = 0
    for old, media_id, new in found:
        try:
            backoff(ima.rename_knowledge, KB_ID, media_id, new)
            ok += 1
            log(f"  ✓ 已改名：{old} → {new}")
        except ima.ImaError as exc:
            fail += 1
            log(f"  ✗ 改名失败：{old}（{exc}）")
        time.sleep(1.5)
    log(f"完成：成功 {ok}，失败 {fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
