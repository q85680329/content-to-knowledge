#!/usr/bin/env python3
"""手动执行 Obsync 的拉取+落盘+ack（复刻插件 writeArticle 逻辑）。

用途：插件自动同步未触发时，用云端 token 把文章按插件完全相同的格式
写进 00-收件箱，并调用 ack 通知云端，避免插件后续重复拉取。

用法：
    python scripts/obsync_manual_pull.py            # 拉取并落盘
    python scripts/obsync_manual_pull.py --dry-run  # 只看不写
"""
import argparse
import json
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

DATA_FILE = Path(r"F:\Obsidian仓库\.obsidian\plugins\wechat-obsync\data.json")
API_BASE = "https://ob.agentok.top"

# R347：仅对幂等 GET 做有限次指数退避 + 等抖动（Equal Jitter）。
# 公开依据：AWS Durable Execution SDK《Retry Strategies》exponentialBackoff
# （maxAttempts / initialDelay / maxDelay / JitterStrategy.FULL|HALF）与 AWS
# Builders' Library《Timeouts, retries, and backoff with jitter》：有限重试、
# 带抖动、不重试 4xx 与非幂等 POST（HTTP GET 幂等性见 RFC 9110 §9.2.2）。
API_RETRIES = 2
API_BASE_SEC = 1.5
API_CAP_SEC = 12.0
RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
TRANSIENT_MARKERS = (
    "timed out", "timeout", "connection", "reset", "broken pipe",
    "remote disconnected", "eof", "ssl", "temporarily",
)


def is_retryable_api_error(exc: BaseException) -> bool:
    """只认瞬态网络故障与可重试 HTTP 状态码；4xx 认证/业务错误绝不重试。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRYABLE_HTTP_CODES
    low = str(exc).lower()
    return any(m in low for m in TRANSIENT_MARKERS)


def backoff_delay(attempt: int, *, base: float = API_BASE_SEC,
                  cap: float = API_CAP_SEC, rng=None) -> float:
    """等抖动指数退避：delay = cap_exp/2 + uniform(0, cap_exp/2)，attempt 从 1 起。"""
    ceiling = min(cap, base * (2 ** max(0, int(attempt) - 1)))
    return ceiling / 2 + (rng or random).uniform(0, ceiling / 2)


def api(path, token, method="GET", body=None, *, retries: int = API_RETRIES, rng=None):
    headers = {"User-Agent": "Mozilla/5.0", "content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    for attempt in range(1, max(0, int(retries)) + 2):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            if method == "GET" and attempt <= retries and exc.code in RETRYABLE_HTTP_CODES:
                time.sleep(backoff_delay(attempt, rng=rng))
                continue
            raise
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            if method == "GET" and attempt <= retries and is_retryable_api_error(exc):
                time.sleep(backoff_delay(attempt, rng=rng))
                continue
            raise


def sanitize(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|#^\[\]]+', " ", value)).strip()[:120]


def build_content(article: dict) -> tuple:
    fm = [
        "---",
        f"source_url: {json.dumps(article.get('sourceUrl', ''), ensure_ascii=False)}",
        f"title: {json.dumps(article.get('title', ''), ensure_ascii=False)}",
    ]
    if article.get("account"):
        fm.append(f"account: {json.dumps(article['account'], ensure_ascii=False)}")
    if article.get("author"):
        fm.append(f"author: {json.dumps(article['author'], ensure_ascii=False)}")
    if article.get("publishedAt"):
        fm.append(f"published_at: {json.dumps(article['publishedAt'], ensure_ascii=False)}")
    fm.append(f"saved_at: {json.dumps(article.get('savedAt', ''), ensure_ascii=False)}")
    fm.append(f"sync_id: {json.dumps(article.get('id', ''), ensure_ascii=False)}")
    fm.append(f"parse_status: {json.dumps(article.get('parseStatus', ''), ensure_ascii=False)}")
    fm.append("---")
    content = "\n".join(fm) + f"\n\n# {article.get('title', '')}\n\n{article.get('markdown', '').strip()}\n"
    date = (article.get("publishedAt") or article.get("savedAt") or "")[:10]
    base = sanitize(f"{date} - {article.get('title') or '未命名公众号文章'}")
    return content, base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    token = cfg["token"]
    folder = Path(r"F:\Obsidian仓库") / cfg.get("syncFolder", "00-收件箱")
    folder.mkdir(parents=True, exist_ok=True)

    resp = api("/v2/sync/articles", token)
    arts = resp.get("articles", [])
    print(f"云端待同步: {len(arts)} 篇 | 目标目录: {folder}")
    if not arts:
        return 0

    for art in arts:
        aid = art.get("id", "")
        content, base = build_content(art)
        target = folder / f"{base}.md"
        idx = 2
        while target.exists():
            target = folder / f"{base} {idx}.md"
            idx += 1
        print(f"  写: {target.name} ({len(content)} 字符)")
        if not args.dry_run:
            target.write_text(content, encoding="utf-8")
            api(f"/v2/sync/articles/{aid}/ack", token, method="POST", body={"writtenPath": str(target)})
            print(f"    ack 已发")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
