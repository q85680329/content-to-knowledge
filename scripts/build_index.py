import json, re, sys
from pathlib import Path
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(r"D:/douyin-knowledge")
rows = json.load(open(ROOT / "scripts/rows.json", encoding="utf-8"))
OUT = ROOT / "ima-import"
LOCAL = ROOT / "local-index"
for d in (OUT, LOCAL):
    d.mkdir(exist_ok=True)
    for f in d.glob("*.md"):
        f.unlink()

RULES = {
    "AI与编程": [("Agent 与 Skill", ["agent", "智能体", "skill", "工作流", "n8n", "mcp", "claude code"]),
               ("编程与开发", ["编程", "代码", "codex", "cursor", "github", "部署", "api", "python", "前端", "开源"]),
               ("豆包与国产模型", ["豆包", "deepseek", "通义", "kimi", "智谱", "文心", "minimax", "混元"]),
               ("AI 图像与视频", ["生图", "绘图", "绘画", "图像", "即梦", "可灵", "midjourney", "mv", "视频生成", "配音"]),
               ("AI 办公与写作", ["ppt", "表格", "文档", "报告", "写作", "会议", "简历"]),
               ("模型与原理", ["大模型", "llm", "rag", "原理", "训练", "微调", "提示词", "token"])],
    "设计与演示": [("演示与 PPT", ["ppt", "演示", "幻灯片", "汇报"]),
               ("视觉与排版", ["排版", "配色", "字体", "封面", "海报", "logo", "品牌"]),
               ("产品与界面", ["ui", "figma", "原型", "交互", "界面", "设计稿"])],
    "剪辑与拍摄": [("剪辑技法", ["剪辑", "剪映", "卡点", "转场", "调色"]),
               ("拍摄与运镜", ["拍摄", "运镜", "镜头", "灯光"])],
    "知识与效率": [("知识库搭建", ["知识库", "第二大脑", "obsidian", "notion", "图谱"]),
               ("办公效率", ["飞书", "表格", "笔记", "文档", "效率"])],
    "商业变现": [("内容与流量", ["流量", "涨粉", "运营", "内容"]),
               ("变现与副业", ["副业", "变现", "创业", "私域", "销售"])],
}
IMA_BUCKETS = {"AI与编程": "01-AI与编程", "设计与演示": "02-设计与演示",
               "剪辑与拍摄": "03-剪辑与拍摄", "知识与效率": "04-知识与效率",
               "商业变现": "04-知识与效率"}
GOLD = ["教程", "教学", "方法", "步骤", "手把手", "保姆级", "拆解", "实测", "推荐",
        "工具", "免费", "开源", "原理", "讲清", "带你", "零基础", "指南", "攻略", "技巧"]


def subgroup(r, bucket):
    text = r["desc"].lower()
    for name, keys in RULES.get(bucket, []):
        if any(k in text for k in keys):
            return name
    return "其他"


def clean(s, n):
    return re.sub(r"\s+", " ", s or "").strip()[:n]


def is_gold(r):
    return any(k in r["desc"] for k in GOLD)


def body(items, bucket):
    sub = defaultdict(list)
    for r in items:
        sub[subgroup(r, bucket)].append(r)
    out = []
    order = [n for n, _ in RULES.get(bucket, [])] + ["其他"]
    for key in [k for k in order if k in sub]:
        group = sorted(sub[key], key=lambda x: (not is_gold(x), x["title"]))
        out.append(f"## {key}（{len(group)} 条）")
        out.append("")
        for i, r in enumerate(group, 1):
            title = re.sub(r"\s+", " ", r["title"]).strip()
            desc = re.sub(r"\s+", " ", r["desc"]).strip()
            aid = Path(r["file"]).stem.replace("collection-", "")
            out.append(f"**{i}. {title[:90]}**")
            meta = f"- 作者：{r['author'] or '未知'}"
            if r["tags"]:
                meta += "　话题：" + " ".join(f"#{t}" for t in r["tags"][:8])
            out.append(meta)
            if desc and desc != title and len(desc) > len(title) + 8:
                out.append(f"- 文案：{desc[:400]}")
            out.append(f"- 链接：https://www.douyin.com/video/{aid}")
            out.append("")
    return out


def write_file(items, path, title, bucket):
    gold = [r for r in items if is_gold(r)]
    lines = [f"# {title}", "",
             f"> 共 {len(items)} 条，源自个人抖音收藏（仅文案层，未含视频口播转录）。", ""]
    if gold:
        lines += [f"## 干货速览（{len(gold)} 条含教程/方法/工具信号）", ""]
        for i, r in enumerate(sorted(gold, key=lambda x: x["title"])[:60], 1):
            aid = Path(r["file"]).stem.replace("collection-", "")
            lines.append(f"{i}. {clean(r['title'], 70)} — {r['author'] or '未知'}（https://www.douyin.com/video/{aid}）")
        lines += ["", "---", ""]
    lines += body(items, bucket)
    path.write_text("\n".join(lines), encoding="utf-8")
    return len(items), path.stat().st_size / 1024


dist = Counter(r["bucket"] for r in rows)
grouped = defaultdict(list)
for r in rows:
    if r["bucket"] in IMA_BUCKETS:
        grouped[IMA_BUCKETS[r["bucket"]]].append(r)

print("=== ima-import ===")
for name, items in sorted(grouped.items()):
    n, kb = write_file(items, OUT / f"{name}.md", name.split("-", 1)[1], next(b for b, t in IMA_BUCKETS.items() if t == name))
    print(f"  {name}.md  {n} 条  {kb:.0f} KB")

LOCAL_MAP = [("音乐乐器", "05-音乐乐器"), ("穿搭时尚", "06-穿搭时尚"), ("数码硬件", "07-数码硬件"),
             ("家居好物", "08-家居生活"), ("旅行户外", "09-旅行户外"), ("美食探店", "10-美食探店"),
             ("汽车用车", "11-汽车用车"), ("健身健康", "12-健身健康"), ("未归类", "13-未归类")]
print("=== local-index ===")
total_local = 0
for bucket, name in LOCAL_MAP:
    items = [r for r in rows if r["bucket"] == bucket]
    if not items:
        continue
    p = LOCAL / f"{name}.md"
    sub = defaultdict(int)
    for r in items:
        sub["x"] += 1
    lines = [f"# {name.split('-', 1)[1]}", "", f"> 共 {len(items)} 条（本地索引，未入 ima）。", ""]
    for i, r in enumerate(sorted(items, key=lambda x: x["title"]), 1):
        aid = Path(r["file"]).stem.replace("collection-", "")
        lines.append(f"{i}. {clean(r['title'], 80)} — {r['author'] or '未知'}（https://www.douyin.com/video/{aid}）")
    p.write_text("\n".join(lines), encoding="utf-8")
    total_local += len(items)
    print(f"  {name}.md  {len(items)} 条  {p.stat().st_size/1024:.0f} KB")

tagc = Counter()
for r in rows:
    for t in r["tags"]:
        tagc[t] += 1
auth = Counter(r["author"] for r in rows if r["author"])
ima_total = sum(len(v) for v in grouped.values())
ov = ["# 抖音收藏总览", "",
      f"- 收藏总量：**{len(rows)} 条**（2026-12-03 全量抓取）",
      f"- 已整理进 ima 的主题：**{ima_total} 条**（分布在 4 份主题索引）",
      f"- 保留在本地索引：**{total_local} 条**（含吉他、穿搭、数码、游戏等）",
      "- 数据层级：仅文案与话题，**未做视频口播转录**",
      "", "## 主题分布", "", "| 主题 | 条数 | 占比 | 去处 |", "|---|---|---|---|"]
for b, n in dist.most_common():
    where = "ima" if b in IMA_BUCKETS else "本地"
    ov.append(f"| {b} | {n} | {n/len(rows)*100:.1f}% | {where} |")
ov += ["", "## 高频话题 Top 30", ""]
ov += [f"{i}. #{t}（{n}）" for i, (t, n) in enumerate(tagc.most_common(30), 1)]
ov += ["", "## 收藏来源作者 Top 15", ""]
ov += [f"{i}. {a}（{n}）" for i, (a, n) in enumerate(auth.most_common(15), 1)]
ov += ["", "## 使用方式", "",
       "- 想找某个工具/方法：直接问「我收藏里关于 XXX 的有哪些」",
       "- 需要精读：点条目里的抖音链接回原视频",
       "- 想要视频里的口播原话：需另行转录，当前索引不含"]
(OUT / "00-总览.md").write_text("\n".join(ov), encoding="utf-8")
print(f"\n 00-总览.md  {(OUT/'00-总览.md').stat().st_size/1024:.0f} KB")
