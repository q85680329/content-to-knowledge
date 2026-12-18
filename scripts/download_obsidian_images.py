#!/usr/bin/env python3
"""把 Obsidian vault 里的抖音 CDN 图片下载到本地并改写链接。

背景：现有 1136 张图全是带签名的 CDN URL（x-expires=1798898400，
2026-12-17 到期）。Obsidian 是本地优先，链接失效=图全丢。

安全设计（沿用 R34 下载挂死的教训）：
- 分块读取 + 单图总 deadline + 单图大小上限，慢速吐数据不会无限挂
- 并发有上限，失败写回 manifest，--retry-failed 只重试失败的
- 已存在的本地文件直接复用，不重下
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# R203：与 build_obsidian.resolve_vault 同源——config.json inputs.vault 是唯一默认，
# 环境变量仅作临时覆盖，避免「笔记写进 F:\Obsidian仓库、图片下到项目内旧 vault」的分叉。
# R243：删掉静默 fallback——读不到 config 直接报错，不退回项目内旧目录。
def resolve_vault() -> Path:
    import json
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env)
    cfg_path = ROOT / "config" / "config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"读不到 vault 配置 {cfg_path}：{exc}。vault 根目录唯一来源是 "
            f"config.json -> inputs.vault，不再静默退回项目内旧目录。"
        ) from exc
    vault = (cfg.get("inputs") or {}).get("vault")
    if not vault:
        raise RuntimeError(f"{cfg_path} 里没有 inputs.vault，vault 根目录无法确定。")
    return Path(vault)


VAULT = resolve_vault()
ATTACH = VAULT / "99-附件"
IMAGES = ATTACH / "images"
MANIFEST = ATTACH / "image-manifest.json"

DEADLINE = 120          # 单图总时限（秒）
MAX_BYTES = 20 * 1024 * 1024
CHUNK = 64 * 1024
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36")
_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\r\n\t]+')


def ext_of(url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".webp", ".jpg", ".jpeg", ".png", ".gif", ".bmp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".webp"


def fetch(url: str, target: Path) -> tuple[bool, str]:
    if target.exists() and target.stat().st_size > 0:
        return True, "cached"
    tmp = target.with_suffix(target.suffix + ".part")
    started = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = 0
            with tmp.open("wb") as fh:
                while True:
                    if time.monotonic() - started > DEADLINE:
                        raise TimeoutError(f"total deadline {DEADLINE}s")
                    buf = resp.read(CHUNK)
                    if not buf:
                        break
                    total += len(buf)
                    if total > MAX_BYTES:
                        raise ValueError(f"too large > {MAX_BYTES}")
                    fh.write(buf)
        if total == 0:
            raise ValueError("empty response")
        tmp.replace(target)
        return True, f"{total}B"
    except Exception as exc:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False, f"{type(exc).__name__}: {exc}"


def main() -> int:
    ap = argparse.ArgumentParser(description="本地化 Obsidian 图片")
    ap.add_argument("--retry-failed", action="store_true", help="只重试失败的")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条笔记")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--replace-only", action="store_true",
                    help="图片已在本地时，只做链接替换（不重新下载）")
    args = ap.parse_args()

    if not MANIFEST.exists():
        print("缺少 image-manifest.json，请先跑 build_obsidian.py")
        return 1
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    # all_urls 来自 build_obsidian 扫全库卷 md（含关键帧图），比 notes[].urls
    # 只覆盖图文条目更全（1136 vs 479）。
    urls = list(dict.fromkeys(data.get("all_urls") or []))
    status = dict(data.get("url_status") or {})
    # R208b 自愈：以 vault 实际嵌入为准收割 manifest 漏网的图片 URL
    # （注册口径没盖住的 cover/关键帧），漏网的下载后同样改写，不留在 CDN。
    url_re = re.compile(r"!\[[^\]]*\]\((https?://[^)]+)\)")
    harvested: list[str] = []
    for path in VAULT.rglob("*.md"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "<!-- AUTO: BEGIN" not in text:
            continue
        auto = text.split("<!-- AUTO: BEGIN", 1)[1].split("<!-- AUTO: END -->", 1)[0]
        for u in url_re.findall(auto):
            if u not in status and u not in urls:
                harvested.append(u)
    if harvested:
        print(f"manifest 漏网收割 {len(harvested)} 张（以 vault 实际嵌入为准）")
        urls.extend(dict.fromkeys(harvested))
    if args.retry_failed:
        urls = [u for u in urls if status.get(u) == "failed"] or [
            u for u in urls if status.get(u) != "ok"]
    if args.limit:
        urls = urls[:args.limit]
    IMAGES.mkdir(parents=True, exist_ok=True)

    import hashlib
    def local_of(url: str) -> str:
        return f"img_{hashlib.md5(url.encode()).hexdigest()[:12]}{ext_of(url)}"

    jobs = [(u, IMAGES / local_of(u)) for u in urls]
    ok = fail = 0
    failed_detail = []
    if args.replace_only:
        # 图片已全部下载：按本地文件是否存在直接回填状态，跳过网络
        for url, target in jobs:
            status[url] = "ok" if target.exists() and target.stat().st_size else "failed"
        ok = sum(1 for u in urls if status.get(u) == "ok")
        fail = len(urls) - ok
        print(f"replace-only：本地已就绪 {ok} 张，缺 {fail} 张")
    else:
        print(f"任务 {len(jobs)} 张图")
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(fetch, u, t): (u, t) for u, t in jobs}
            for fut in as_completed(futures):
                url, target = futures[fut]
                good, msg = fut.result()
                status[url] = "ok" if good else "failed"
                if good:
                    ok += 1
                else:
                    fail += 1
                    failed_detail.append({"url": url[:110], "error": msg})

    # 全局替换 vault 笔记里的 CDN 链接：只改 AUTO 区，用户手写区不动。
    # 关键性能点：只处理该笔记实际引用的 URL。早先版本对每篇笔记遍历全部
    # 3172 个 URL，2940×3172≈930 万次正则，跑了 15 分钟还没替换完。
    replaced = 0
    for path in VAULT.rglob("*.md"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "<!-- AUTO: BEGIN" not in text:
            continue
        head, rest = text.split("<!-- AUTO: BEGIN", 1)
        auto, tail = rest.split("<!-- AUTO: END -->", 1)
        present = set(url_re.findall(auto))
        if not present:
            continue
        new_auto = auto
        for url in present:
            if status.get(url) != "ok":
                continue
            new_auto = re.sub(
                r"!\[[^\]]*\]\(" + re.escape(url) + r"\)",
                "![[" + f"images/{local_of(url)}" + "]]",
                new_auto)
        if new_auto != auto:
            # 不动 content_hash：build_obsidian.content_fingerprint() 会把
            # CDN 图与本地图归一成同一指纹，替换前后天然相等。若在这里另算
            # 一次 hash，反而与生成器不一致，导致增量全库误判为变化。
            path.write_text(head + "<!-- AUTO: BEGIN" + new_auto +
                            "<!-- AUTO: END -->" + tail, encoding="utf-8")
            replaced += 1

    data["url_status"] = status
    data["last_download_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    data["failed_detail"] = failed_detail[:200]
    MANIFEST.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"下载成功 {ok}｜失败 {fail}｜改写笔记 {replaced}")
    if fail:
        print("失败明细前 5：")
        for d in failed_detail[:5]:
            print(" ", d)
        print("重跑：python scripts/download_obsidian_images.py --retry-failed")
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
