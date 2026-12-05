import re, sys, json
from pathlib import Path
from collections import Counter

sys.stdout.reconfigure(encoding="utf-8")
KB = Path(r"D:/douyin-knowledge/douyin-kb")

BUCKETS = [
    ("AI与编程", ["ai", "aigc", "gpt", "chatgpt", "codex", "claude", "cursor", "copilot", "豆包", "agent", "智能体",
                 "大模型", "提示词", "skill", "编程", "代码", "部署", "llm", "n8n", "自动化", "开源", "gemini",
                 "工作流", "mcp", "comfyui", "midjourney", "sora", "runway", "微调", "api", "算法"]),
    ("剪辑与拍摄", ["剪辑", "剪映", "finalcut", "lr", "lightroom", "调色", "修图", "滤镜", "转场", "卡点",
                  "运镜", "vlog", "拍摄", "素材", "字幕", "构图", "分镜", "录屏", "镜头", "打光"]),
    ("设计与演示", ["设计", "排版", "ppt", "keynote", "海报", "配色", "figma", "ui", "ux", "原型", "动效",
                  "封面", "字体", "logo", "canva", "插画", "版式", "视觉", "3d", "渲染", "svg"]),
    ("知识与效率", ["知识库", "笔记", "obsidian", "notion", "飞书", "语雀", "表格", "excel", "文档", "效率",
                  "第二大脑", "沉淀", "anki", "记忆", "读书", "markdown", "白板", "复盘", "清单"]),
    ("音乐乐器", ["吉他", "唱歌", "说唱", "钢琴", "尤克里里", "节奏", "和弦", "弹唱", "翻唱", "beat",
                "混音", "编曲", "母带", "调音", "声卡", "话筒", "鼓", "贝斯", "音源", "音色",
                "音乐", "歌曲", "旋律", "专辑", "听歌", "演奏"]),
    ("穿搭时尚", ["穿搭", "大衣", "长袖", "卫衣", "牛仔", "衬衫", "羽绒", "外套", "裙", "裤", "鞋",
                "背包", "包包", "通勤包", "帽", "围巾", "妆容", "搭配", "秋冬", "胶囊衣橱", "配饰",
                "显瘦", "护肤", "发型", "化妆", "精华", "口红", "面膜"]),
    ("美食探店", ["探店", "好吃", "餐厅", "奶茶", "火锅", "咖啡", "美食", "做饭", "食谱", "烘焙",
                "菜谱", "早餐", "夜宵", "空气炸锅", "烤箱", "调味", "面点", "减脂餐"]),
    ("旅行户外", ["旅行", "自驾", "露营", "徒步", "攻略", "景点", "路线", "citywalk", "酒店", "机票",
                "签证", "骑行", "钓鱼", "爬山", "露营装备"]),
    ("数码硬件", ["nas", "路由器", "手机", "电脑", "笔记本", "显卡", "硬盘", "摄像头", "配件", "桌面",
                "显示器", "键盘", "mac", "windows", "win1", "系统", "装机", "电池",
                "音响", "相机", "vr", "平板", "ipad", "iphone", "安卓", "刷机", "扩容",
                "蓝牙耳机", "头戴耳机", "耳机评测", "充电器", "快充", "充电头"]),
    ("汽车用车", ["汽车", "洗车", "车主", "驾驶", "改装", "轮胎", "镀晶", "保养", "机油", "新能源",
                "电车", "油车", "内饰", "贴膜", "4s", "充电桩"]),
    ("家居好物", ["家居", "收纳", "清洁", "好物", "神器", "装修", "厨房", "租房", "缝补", "缝", "修补",
                "开线", "针法", "改衣", "折叠", "整理", "除味", "去污", "除霉", "清洗", "洗涤",
                "擦拭", "拖地", "冰箱", "洗衣机", "窗帘", "床垫", "床品", "枕头", "沙发", "地漏",
                "水管", "改造", "妙招"]),
    ("健身健康", ["健身", "减脂", "训练", "拉伸", "跑步", "增肌", "体态", "瑜伽", "普拉提", "跳绳",
                "腹肌", "瘦", "健康", "睡眠", "养生", "颈椎", "驼背"]),
    ("商业变现", ["副业", "变现", "创业", "流量", "运营", "销售", "简历", "面试", "涨粉", "私域",
                "电商", "带货", "开店", "供应链", "选品", "投流", "转化", "成交", "招商", "经销商"]),
]
KNOWLEDGE_BUCKETS = {"AI与编程", "剪辑与拍摄", "设计与演示", "知识与效率", "商业变现"}

rows = []
for p in KB.glob("*.md"):
    text = p.read_text(encoding="utf-8", errors="replace")
    title = ""
    author = ""
    m = re.search(r'^title:\s*"(.*)"\s*$', text, re.M)
    if m:
        title = m.group(1)
    m = re.search(r'^author:\s*"(.*)"\s*$', text, re.M)
    if m:
        author = m.group(1)
    desc = title
    # 结尾锚点同时接受 `## Source` 和 `## 来源`：
    # 2026-12-05 起 md 小节名统一为中文（docs/note-typography.md R5），
    # 但历史文件可能残留英文名，两种都要认，否则描述会被整体漏读。
    m = re.search(r"### 原始描述\s*\n\s*\n(.+?)\n+##\s*(?:Source|来源)", text, re.S)
    if m:
        desc = m.group(1).strip()
    rows.append({"file": p.name, "title": title, "author": author, "desc": desc,
                 "tags": re.findall(r"#([^\s#]+)", desc)})

def bucket_of(text_low):
    for name, keys in BUCKETS:
        if any(k in text_low for k in keys):
            return name
    return "未归类"

counts = Counter()
for r in rows:
    r["bucket"] = bucket_of(r["desc"].lower())
    counts[r["bucket"]] += 1

tag_counter = Counter()
for r in rows:
    for t in r["tags"]:
        tag_counter[t] += 1

author_counter = Counter(r["author"] for r in rows if r["author"])

print(f"总数: {len(rows)}")
print("\n=== 主题分布 ===")
for name, n in counts.most_common():
    print(f"{name:<12} {n:>5}  {n/max(len(rows),1)*100:>5.1f}%")

print("\n=== 高频话题 Top 25 ===")
for t, n in tag_counter.most_common(25):
    print(f"#{t:<20} {n}")

print("\n=== 高产作者 Top 12 ===")
for a, n in author_counter.most_common(12):
    print(f"{a:<24} {n}")

short = [r for r in rows if len(r["desc"]) < 40]
kn = [r for r in rows if r["bucket"] in KNOWLEDGE_BUCKETS]
kn_need = [r for r in kn if len(r["desc"]) < 60]
print(f"\n知识类合计: {len(kn)}   其中文案偏短(<60字,转录收益大): {len(kn_need)}")
print(f"全库文案<40字(信息量不足): {len(short)}")

json.dump(rows, open(r"D:/douyin-knowledge/scripts/rows.json", "w", encoding="utf-8"),
          ensure_ascii=False)
print("\n明细已存 rows.json")
