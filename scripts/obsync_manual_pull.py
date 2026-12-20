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
import re
import urllib.request
from pathlib import Path

DATA_FILE = Path(r"F:\Obsidian仓库\.obsidian\plugins\wechat-obsync\data.json")
API_BASE = "https://ob.agentok.top"


def api(path, token, method="GET", body=None):
    headers = {"User-Agent": "Mozilla/5.0", "content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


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
