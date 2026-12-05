import asyncio, json, sys, urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(r"D:/douyin-knowledge")
WORK = ROOT / "pilot30"
AUDIO = WORK / "audio"
AUDIO.mkdir(parents=True, exist_ok=True)
for d in (WORK,):
    pass

SUBS = [("Agent与Skill", ["agent", "智能体", "skill", "工作流", "n8n", "mcp", "claude code"], 8),
        ("编程与开发", ["编程", "代码", "codex", "cursor", "github", "部署", "api", "python", "前端", "开源"], 7),
        ("豆包与国产模型", ["豆包", "deepseek", "通义", "kimi", "智谱", "文心", "minimax", "混元"], 3),
        ("AI图像与视频", ["生图", "绘图", "绘画", "图像", "即梦", "可灵", "midjourney", "mv", "视频生成", "配音"], 4),
        ("AI办公与写作", ["ppt", "表格", "文档", "报告", "写作", "会议", "简历"], 3),
        ("模型与原理", ["大模型", "llm", "rag", "原理", "训练", "微调", "提示词", "token"], 3),
        ("其他", [], 2)]
GOLD = ["教程", "教学", "方法", "步骤", "手把手", "保姆级", "拆解", "实测", "推荐", "免费",
        "开源", "原理", "讲清", "带你", "零基础", "指南", "攻略", "技巧"]


def group_of(desc):
    low = desc.lower()
    for name, keys, _ in SUBS:
        if keys and any(k in low for k in keys):
            return name
    return "其他"


def pick():
    rows = [r for r in json.load(open(ROOT / "scripts/rows.json", encoding="utf-8"))
            if r["bucket"] == "AI与编程"]
    pool = {}
    for r in rows:
        pool.setdefault(group_of(r["desc"]), []).append(r)
    chosen = []
    for name, _, n in SUBS:
        items = pool.get(name, [])
        items.sort(key=lambda r: (not any(k in r["desc"] for k in GOLD), -len(r["desc"])))
        for r in items[:n]:
            rid = Path(r["file"]).stem.replace("collection-", "")
            chosen.append({"aweme_id": rid, "group": name, "title": r["title"],
                           "author": r["author"], "desc": r["desc"]})
    return chosen


async def fetch_urls(items):
    from douyin_favorites_knowledge.browser_collector import BrowserCollector
    c = BrowserCollector()
    await c.open(headless=True)
    try:
        await c.navigate()
        for i, it in enumerate(items, 1):
            try:
                urls = await c.refresh_play_urls(it["aweme_id"])
            except Exception:
                urls = []
            it["play_urls"] = urls[:2]
            print(f"[{i}/{len(items)}] {it['group']} urls={len(urls)} {it['title'][:24]}", flush=True)
            await asyncio.sleep(0.6)
    finally:
        await c.close()


def download(items):
    ok = 0
    for i, it in enumerate(items, 1):
        if not it.get("play_urls"):
            print(f"  跳过(无地址): {it['aweme_id']}")
            continue
        dest = AUDIO / f"{it['aweme_id']}.mp4"
        if dest.exists() and dest.stat().st_size > 20000:
            it["local"] = str(dest)
            ok += 1
            continue
        for url in it["play_urls"]:
            try:
                req = urllib.request.Request(url, headers={
                    "Referer": "https://www.douyin.com/",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                })
                with urllib.request.urlopen(req, timeout=45) as resp, open(dest, "wb") as f:
                    f.write(resp.read())
                if dest.stat().st_size > 20000:
                    it["local"] = str(dest)
                    ok += 1
                    print(f"  下载成功 {i}: {dest.stat().st_size/1024:.0f} KB")
                    break
            except Exception as exc:
                print(f"  下载失败 {i}: {type(exc).__name__}")
        else:
            continue
    return ok


items = pick()
print(f"选中 {len(items)} 条")
for it in items:
    print(f"  [{it['group']}] {it['title'][:40]} — {it['author']}")

asyncio.run(fetch_urls(items))
n = download(items)
json.dump(items, open(WORK / "picked.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(f"\n下载完成 {n}/{len(items)} 条，清单已存 picked.json")
