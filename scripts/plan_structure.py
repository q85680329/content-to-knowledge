#!/usr/bin/env python
"""分应用知识库结构规划（dry-run）。

做三件事，全部只读，不改任何文件：
1. 用「打分制」重判性质（intent）与主题（domain），替代首命中即返回的旧分类器
2. 给出分布、未归类率、抽检样本（含设计文档里已知的 5 个错例）
3. 按「单卷 ≤ 600 条」规划抖音带的卷号分配

用法
----
  python scripts/plan_structure.py
  python scripts/plan_structure.py --app wechat          # 只看别的应用的模板
  python scripts/plan_structure.py --check "冲锋衣怎么选"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
ROWS = ROOT / "scripts" / "rows.json"
sys.path.insert(0, str(ROOT))

from core.textutil import extract_tags  # noqa: E402  单一来源，别再各写一份正则

# ---------------------------------------------------------------- 分类词表
# 领域词：只放能定位领域的词。教程/技巧/设置/电脑 这类泛词一律不进，
# 它们正是旧分类器把 779 条塞进「AI与编程」的原因。
DOMAIN_KEYS: dict[str, tuple[str, ...]] = {
    "music": ("吉他", "吉它", "钢琴", "尤克里里", "唱歌", "说唱", "rap", "混音", "编曲", "音阶",
              "和弦", "节奏", "弹唱", "翻唱", "声卡", "麦克风", "调音", "效果器", "贝斯",
              "架子鼓", "音乐", "演奏", "乐理", "cubase", "kontakt", "音源", "母带", "人声",
              "乐队", "电吉他", "民谣", "摇滚", "鼓手", "五线谱", "简谱", "口琴", "萨克斯",
              # R24（2026-12-06）：待归类里 68 条是音乐，但一个词都没命中——
              # 声乐/编曲/DJ 这条线原表完全没有（「唱歌」认不出「歌唱教学」）。
              "歌唱", "歌手", "声乐", "鼻腔", "共鸣", "混声", "rnb", "r&b", "dj", "midi",
              "mpc", "akai", "音色", "音高", "采样", "remix", "beat", "提琴", "二胡",
              "古筝", "笛子", "作曲", "混响", "乐谱", "看谱", "考级", "琴行", "练琴",
              "买琴", "学琴", "爬格子", "推弦", "扫弦", "指弹", "扒带"),
    "ai": ("ai", "gpt", "chatgpt", "claude", "gemini", "大模型", "智能体", "agent",
           "提示词", "prompt", "llm", "cursor", "编程", "代码", "程序员", "部署", "开源",
           "api", "n8n", "工作流", "mcp", "rag", "微调", "deepseek", "豆包", "kimi",
           "通义", "ollama", "自动化", "知识库",
           # R24：2026 年的新工具名一个都没在表里，AI 内容被判成待归类
           "midjourney", "comfyui", "suno", "runway", "可灵", "即梦", "数字人", "配音",
           "字幕", "爬虫", "excel", "表格", "workbuddy", "生成式", "文生图", "文生视频"),
    "hardware": ("显卡", "电脑", "主机", "nas", "路由器", "硬盘", "显示器", "键盘", "鼠标", "手机",
                 "平板", "相机", "耳机", "cpu", "内存", "装机", "散热", "水冷", "充电", "电池",
                 "笔记本", "扩展坞", "摄像头", "机械键盘", "win10", "win11", "windows", "系统优化",
                 "打印机", "固态", "u盘", "蓝牙", "wifi", "刷机", "越狱", "充电宝", "vr", "投影仪",
                 # R24：机型名与 DIY 装机这条线原表也缺（「#iphone」认不出来）
                 "iphone", "ipad", "mac", "macbook", "安卓", "dlss", "主板", "电源", "机箱",
                 "风扇", "网速", "宽带", "电脑配置", "diy"),
    "design": ("设计", "ui", "ux", "figma", "海报", "排版", "配色", "字体", "logo", "封面",
               "动效", "ppt", "原型", "平面", "视觉", "canva", "演示",
               # R24：摄影/修图这条线全在待归类（「#摄影#摄影技巧」判 0 分）
               "摄影", "拍照", "构图", "修图", "抠图", "出片", "写真", "光影", "打光",
               "机位", "布景"),
    "video": ("剪辑", "剪映", "调色", "转场", "卡点", "运镜", "拍摄", "vlog", "字幕",
              "premiere", "达芬奇", "final cut", "分镜", "镜头", "补光"),
    "fashion": ("穿搭", "衣服", "大衣", "卫衣", "裤", "鞋", "靴", "包", "配饰", "妆容",
                "护肤", "发型", "显瘦", "胶囊衣橱", "秋冬", "夏季", "外套", "衬衫",
                "牛仔", "古着", "裙", "毛衣", "羽绒服", "美妆"),
    "home": ("家居", "收纳", "清洁", "装修", "厨房", "租房", "好物", "神器", "家电",
             "床品", "沙发", "灯具", "卫浴", "收纳盒", "省钱", "小妙招", "居家"),
    "outdoor": ("露营", "徒步", "登山", "自驾", "旅行", "户外", "冲锋衣", "帐篷", "骑行",
                "钓鱼", "路线", "景点", "citywalk", "野餐",
                # R24：赶海、RC 模型、无人机原表都没有
                "赶海", "潮汐", "房车", "越野", "rc", "遥控", "无人机", "航拍", "模型车"),
    "food": ("美食", "探店", "食谱", "做饭", "烘焙", "咖啡", "奶茶", "火锅", "餐厅",
             "好吃", "减脂餐", "小食", "早餐", "菜谱", "家常菜"),
    "auto": ("汽车", "车主", "洗车", "改装", "轮胎", "驾驶", "镀晶", "油耗", "新能源", "车衣"),
    "fitness": ("健身", "减脂", "增肌", "训练", "拉伸", "跑步", "体态", "瑜伽", "康复", "核心"),
    "business": ("副业", "变现", "创业", "流量", "运营", "销售", "简历", "面试", "涨粉",
                 "私域", "商业", "电商", "带货", "职场", "管理"),
    "game": ("游戏", "ps5", "switch", "steam", "手游", "电竞", "xbox", "xgp", "xgpu", "单机",
             "金会员", "燕云", "万象棋", "王者", "战地", "三角洲", "使命召唤", "英雄联盟",
             "原神", "崩坏", "黑神话", "蛋仔", "逆水寒", "永劫", "魔兽", "csgo", "apex",
             "下棋", "副本", "开黑", "攻略组",
             # 足球游戏（EA FC / FIFA）此前被「足球」判成体育领域，
             # 结果一堆「战术板/角球套路/设置教程」混进体育与竞技。
             # 这些是电子游戏，不是真足球——单列出来让游戏排除规则管得住。
             "fifa", "fc24", "fc25", "fc26", "eafc", "gta", "夜莺传说"),
    # 下面四个是 2026-12 补的：inbox 抽样里体育、影视、手工、读书各有一批，
    # 原来的词表一个都没有，全部落到「判不出」。
    "sports": ("足球", "篮球", "中超", "世界杯", "欧冠", "nba", "球员", "联赛", "球迷",
               "羽毛球", "乒乓球", "网球", "滑雪", "马拉松", "国足", "进球", "比赛"),
    "movie": ("电影", "影视", "观影", "解说", "纪录片", "剧集", "动漫", "番剧", "预告片",
              "影评", "短片"),
    "reading": ("诗词", "读书", "书单", "小说", "文学", "名著", "古籍", "古文", "历史"),
    "craft": ("手工", "编绳", "编织", "针线", "缝", "折纸", "黏土", "毛线", "手作", "刺绣",
              # R24：文玩/串珠这条线（5 条文玩、9 条珠改配饰）原先落到待归类
              "手串", "文玩", "珠子", "隔片", "菩提", "核桃", "木作", "皮具", "串珠"),
    # ---------------------------------------------------------------- R24 新增
    # 待归类 202 条里，健康/育儿 31 条、五金维修 18 条一个领域词都没有
    # ——原 17 个领域全按「抖音主流收藏」设计，生活实用类根本不在框架里。
    "health": ("健康", "医学", "医生", "医院", "体检", "药物", "用药", "吃药", "药膏",
               "疫苗", "感染", "血压", "血糖", "睡眠", "颈椎", "腰椎", "牙齿", "护眼",
               "近视", "养生", "中医", "痘印", "扁平疣", "hpv", "戒烟", "戒酒",
               "焦虑", "抑郁", "心理", "育儿", "宝宝", "婴儿", "婴幼儿", "儿科",
               "幼儿园", "早教", "辅食", "孕期", "产妇"),
    "fixit": ("维修", "五金", "螺丝", "螺丝刀", "扳手", "电钻", "钻头", "修边机",
              "水龙头", "下水道", "漏水", "跳闸", "电路", "门锁", "纱窗", "刷墙",
              "瓷砖", "水管", "焊接", "拆机", "家装", "打孔", "胶枪", "密封",
              "马桶", "花洒", "插座", "排线", "走线", "角磨机", "砂纸", "腻子"),
}

DOMAIN_CN = {
    "music": "音乐乐器", "ai": "AI与效率", "hardware": "数码硬件", "design": "设计与演示",
    "video": "剪辑与拍摄", "fashion": "穿搭形象", "home": "家居生活", "outdoor": "户外旅行",
    "food": "美食", "auto": "汽车", "fitness": "健身健康", "business": "商业职场",
    "game": "游戏", "sports": "体育竞技", "movie": "影视", "reading": "读书文化",
    "craft": "手工制作", "health": "健康与育儿", "fixit": "家居维修",
}

# 性质词：回答「我要它干什么」。命中即累加，最高分胜出。
INTENT_KEYS: dict[str, tuple[str, ...]] = {
    "learn": ("教程", "教学", "方法", "步骤", "手把手", "保姆级", "零基础", "拆解", "原理",
              "如何", "怎么", "学会", "入门", "指南", "攻略", "技巧", "实操", "讲解", "必学"),
    # 「推荐」「对比」是泛词，在「音乐推荐」「好片推荐」「同类对比」里大量误判成购物，
    # 抽检里 3 条情感/影视内容就是这么被打成买买买的。购物只认具体的交易信号。
    # 「测评」「实测」归 tool 不归 buy：测的是软件还是实物，看领域更准。
    "buy": ("好物", "平替", "入手", "价格", "链接", "券", "便宜",
            "性价比", "开箱", "种草", "避坑", "值得买", "省钱", "下单", "回购"),
    "make": ("素材", "预设", "模板", "工程文件", "音效包", "资源包", "下载", "插件包", "字体包"),
    "tool": ("软件", "插件", "app", "工具", "开源", "安装", "客户端", "脚本", "小程序", "网站",
             "测评", "实测"),
    "inspire": ("合集", "灵感", "参考", "风格", "审美", "配色", "氛围", "look", "搭配参考"),
    "watch": ("演奏", "翻唱", "现场", "混剪", "剧情", "表演", "欣赏", "纯音乐", "翻弹"),
    "log": ("vlog", "日常", "探店", "记录", "露营", "旅行", "生活", "体验", "打卡"),
}

# 抖音的活动名不是内容，是平台运营标签。它们混在话题里会污染判定：
# 「#音乐种草计划」里的「种草」把情感视频判成购物，「#新星计划」里的「星」
# 又什么都不是。打分成之前先从文本里抹掉，等于还原成「用户到底在讲什么」。
ACTIVITY_WORDS = (
    "种草计划", "新星计划", "萤火计划", "炙热计划", "创作灵感", "创作者中心",
    "抖音精选", "征稿中", "DOU+", "上热门", "小助手", "涨知识", "搜索plus",
    "图文伙伴", "百万新星", "知识大赏",
)


def strip_activity(*texts: str) -> tuple[str, ...]:
    """抹掉活动名。只删平台运营词，不动内容词。"""
    out = []
    for text in texts:
        value = text or ""
        for word in ACTIVITY_WORDS:
            value = value.replace(word, "")
        out.append(value)
    return tuple(out)

INTENT_CN = {
    "learn": "知识教程", "buy": "购物种草", "make": "创作素材", "tool": "工具软件",
    "inspire": "灵感审美", "watch": "娱乐欣赏", "log": "生活记录",
}

# 权重：标签是用户自己打的，最可信；标题次之；描述常常就是标题，权重最低
W_TAG, W_TITLE, W_DESC = 6, 4, 2
REVIEW_THRESHOLD = 4      # 最高分低于这个值 → 进 inbox 待判，不硬塞
SECOND_RATIO = 0.6        # 第二主题达到首主题 60% 才保留

# 同分时的优先级：越具体的越靠前。旧分类器靠列表顺序决定归属，这里把它显式化。
INTENT_ORDER = ("learn", "tool", "make", "buy", "inspire", "watch", "log")
# game 提到 food 前面：游戏内容里大量出现「食谱」「攻略」「装备」，这些泛词
# 会让「七日世界必拿食谱」被判成美食。游戏词更具体，先认游戏。
DOMAIN_ORDER = ("music", "ai", "hardware", "design", "video", "fashion", "home",
                "outdoor", "game", "food", "auto", "fitness", "business",
                "sports", "movie", "reading", "craft", "health", "fixit")


def _valid(word: str) -> bool:
    """单字关键词一律丢弃：「包」会把「包学会」判成穿搭，「车」会把「车主」判成汽车。"""
    return len(word) >= 2 if word.isascii() or word.isalnum() else True


def _prune(keys: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    return {name: tuple(w for w in words if _valid(w)) for name, words in keys.items()}


DOMAIN_KEYS = _prune(DOMAIN_KEYS)
INTENT_KEYS = _prune(INTENT_KEYS)


def _hits(words: tuple[str, ...], low: str) -> list[str]:
    """关键词命中。短英文词（ai/app/ui 等）必须按词边界，否则会误伤：

    实测「#KAILAS凯乐石」里的 ai 让冲锋衣被判成 AI与效率，
    「#球鞋」里的 ai 同理。中文词和长英文词保持子串匹配。
    """
    hits: list[str] = []
    for word in words:
        if word in low:
            if len(word) <= 3 and word.isascii() and word.isalpha():
                # 短英文词：左右不能是字母（中文标签/标点都算边界）
                if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", low):
                    hits.append(word)
            else:
                hits.append(word)
    return hits


def score_table(texts: dict[str, str], keys: dict[str, tuple[str, ...]], cap: int) -> dict[str, int]:
    """按字段权重累加命中词数。同一领域每字段最多计 cap 个词，防止长词表靠数量取胜。"""
    weight = {"tag": W_TAG, "title": W_TITLE, "desc": W_DESC}
    scores: dict[str, int] = {}
    for name, words in keys.items():
        total = 0
        for field, text in texts.items():
            low = (text or "").lower()
            if not low:
                continue
            hits = _hits(words, low)
            if hits:
                total += weight[field] * min(len(hits), cap)
        if total:
            scores[name] = total
    return scores


def classify(row: dict) -> dict:
    tags, title, desc = strip_activity(
        " ".join(row.get("tags") or []), row.get("title") or "", row.get("desc") or ""
    )
    if desc == title:
        desc = ""

    d_scores = score_table({"tag": tags, "title": title, "desc": desc}, DOMAIN_KEYS, cap=3)
    i_scores = score_table({"tag": tags, "title": title, "desc": desc}, INTENT_KEYS, cap=3)

    top_d = sorted(d_scores.items(), key=lambda kv: (-kv[1], DOMAIN_ORDER.index(kv[0])))
    domains = [top_d[0][0]] if top_d and top_d[0][1] >= REVIEW_THRESHOLD else []
    if len(top_d) > 1 and top_d[1][1] >= max(REVIEW_THRESHOLD, top_d[0][1] * SECOND_RATIO):
        domains.append(top_d[1][0])

    top_i = sorted(i_scores.items(), key=lambda kv: (-kv[1], INTENT_ORDER.index(kv[0])))
    intent = top_i[0][0] if top_i and top_i[0][1] >= REVIEW_THRESHOLD else ""

    # 主题明确但性质词没命中（985 条）：这类大多是展示/记录/日常，本身就不带
    # 「教程/购物/工具」信号，不是分类失败。按主题给一个可信的默认性质，
    # 让它们进卷而不是全扔进 inbox——否则 45% 的收藏等于没进知识库。
    inferred = False
    if not intent and domains:
        intent = DOMAIN_DEFAULT_INTENT.get(domains[0], "")
        inferred = bool(intent)

    needs_review = not domains or not intent
    # Q67（2026-12-05）：意图来源要能落库、能统计。
    #   matched   —— 命中性质词（真判出来的）
    #   default   —— 领域对但性质没判出来，用兜底推断的
    #   unjudged  —— 连领域都没有，真没判出来
    #   ''        —— 还没跑分类
    if not domains:
        source = "unjudged"
    elif inferred:
        source = "default"
    elif intent:
        source = "matched"
    else:
        source = "unjudged"
    return {
        "intent": intent or "unjudged",
        "domains": domains,
        "needs_review": needs_review,
        "intent_inferred": inferred,
        "intent_source": source,
        "d_score": top_d[0][1] if top_d else 0,
        "i_score": top_i[0][1] if top_i else 0,
    }


def classify_item(title: str, desc: str = "", tags=None) -> dict:
    """统一入口：按 build_kb 的口径构造行再分类。

    此前 build_image_cards / ima_upload_images 传 `tags=[]` 分类，而 build_kb
    是从标题+描述里提 # 话题（W_TAG=6，权重最高的信号）。同一张图文在两个
    脚本里会落进不同分类——口径必须只有一份。

    参数
    ----
    title : 条目标题
    desc  : 描述段；留空则用标题兜底（与 build_kb 一致）
    tags  : 已提好的标签；None 表示自己从 title+desc 提
    """
    title = (title or "").strip()
    desc = desc or title
    if tags is None:
        tags = extract_tags(f"{title} {desc}")
    return classify({"title": title, "desc": desc, "tags": list(tags)})


# ---------------------------------------------------------------- 分卷规划
VOLUME_CAP = 600

# 领域合成组：ima 只有一级文件夹，13+ 个领域必须合并成可数的几组
# 主题明确但没命中性质词时的默认性质。原则：按这个领域最常见的消费方式选。
# 目的是让「展示/记录/日常」类的视频有合理归属，不硬塞教程或购物。
# 注意：这些是推断值，classify 会返回 intent_inferred=True 供抽检核对。
DOMAIN_DEFAULT_INTENT = {
    "music": "watch",      # 乐队现场、翻唱、纯音乐 → 欣赏
    "ai": "learn",         # AI 内容基本都是讲怎么做
    "hardware": "learn",   # 硬件多为设置/优化教程
    "design": "inspire",   # 设计多看参考和审美
    "video": "learn",
    "fashion": "inspire",  # 穿搭多是看搭配参考
    "home": "inspire",
    "outdoor": "log",      # 户外多是旅行记录
    "food": "log",         # 美食多是探店/做饭记录
    "auto": "learn",
    "fitness": "learn",
    "business": "learn",
    "game": "watch",       # 游戏实况/解说
    "sports": "watch",
    "movie": "watch",
    "reading": "learn",
    "craft": "learn",
    "health": "learn",
    "fixit": "learn",
}

DOMAIN_GROUP = {
    "music": "音乐乐器",
    "ai": "AI与效率", "business": "AI与效率",
    "hardware": "数码与工具", "game": "数码与工具",
    "design": "设计与影像", "video": "设计与影像",
    "fashion": "生活与形象", "home": "生活与形象", "fitness": "生活与形象",
    "craft": "生活与形象",
    # 美食并入生活：不值得单开一卷，卷内用二级标题分节
    "food": "生活与形象",
    "outdoor": "户外与出行", "auto": "户外与出行",
    "movie": "影视与读书", "reading": "影视与读书",
    "sports": "体育与竞技",
    # R24 新增两组：生活实用类内容原先没有落点（260 条待归类的主要来源）
    "health": "健康与育儿",
    "fixit": "家居维修",
}
GROUP_ORDER = ["音乐乐器", "AI与效率", "数码与工具", "设计与影像",
               "生活与形象", "户外与出行", "影视与读书", "体育与竞技",
               "健康与育儿", "家居维修"]

# 抖音带 10-19 的固定语义。写死是为了让文件名永久稳定——ima 没有重命名接口。
DOUYIN_SLOTS = {
    10: ("抖音-总览", None),
    11: ("抖音-知识-音乐乐器", ("learn", "音乐乐器")),
    12: ("抖音-知识-AI与效率", ("learn", "AI与效率")),
    13: ("抖音-知识-数码与工具", ("learn", "数码与工具")),
    14: ("抖音-知识-设计与影像", ("learn", "设计与影像")),
    15: ("抖音-知识-生活与形象", ("learn", "生活与形象")),
    16: ("抖音-知识-户外与出行", ("learn", "户外与出行")),
    17: ("抖音-购物与工具", ("buy_tool", None)),
    18: ("抖音-灵感与娱乐", ("inspire_watch", None)),
    19: ("抖音-杂项-知识", ("learn", "其他")),
}


def plan_douyin(rows: list[dict]) -> tuple[list[tuple[str, int, int]], Counter]:
    """返回 (卷计划, 待判统计)。待判不进 ima，留在本地 inbox 等转录后重判。"""
    counts: Counter = Counter()
    held = Counter()
    for row in rows:
        c = row["_cls"]
        if c["needs_review"]:
            held["待判"] += 1
            continue
        group = DOMAIN_GROUP.get(c["domains"][0] if c["domains"] else "", "其他")
        if c["intent"] == "learn":
            counts[("learn", group)] += 1
        elif c["intent"] in ("buy", "tool", "make"):
            counts[("buy_tool", None)] += 1
        elif c["intent"] in ("inspire", "watch", "log"):
            counts[("inspire_watch", None)] += 1

    plan: list[tuple[str, int, int]] = []
    for slot in sorted(DOUYIN_SLOTS):
        name, key = DOUYIN_SLOTS[slot]
        count = sum(counts.values()) if key is None and slot == 10 else (counts.get(key, 0) if key else 0)
        plan.append((f"{slot}-{name}", count, slot))
    return plan, held


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", default="", help="单独判一条标题")
    args = parser.parse_args()

    rows = json.loads(ROWS.read_text(encoding="utf-8"))
    if args.check:
        print(json.dumps(classify({"title": args.check, "desc": "", "tags": []}),
                         ensure_ascii=False, indent=2))
        return 0

    for row in rows:
        row["_cls"] = classify(row)

    total = len(rows)
    review = sum(1 for r in rows if r["_cls"]["needs_review"])
    empty_domain = sum(1 for r in rows if not r["_cls"]["domains"])

    print(f"总数 {total}")
    print(f"待判（needs_review）{review} 条，占 {review / total * 100:.1f}%")
    print(f"其中判不出主题 {empty_domain} 条\n")

    print("=== 性质分布 ===")
    for intent, n in Counter(r["_cls"]["intent"] for r in rows).most_common():
        print(f"  {INTENT_CN.get(intent, intent):<6} {n:>5}  {n / total * 100:>5.1f}%")

    print("\n=== 主题分布（仅首主题）===")
    for dom, n in Counter(r["_cls"]["domains"][0] for r in rows if r["_cls"]["domains"]).most_common():
        print(f"  {DOMAIN_CN.get(dom, dom):<8} {n:>5}  {n / total * 100:>5.1f}%")

    print("\n=== 已知错例复核（旧分类器判错的 5 条）===")
    checks = [
        "冲锋衣千千万，如何简单高效选择",
        "销售工作总结",
        "XGPU 金会员省钱攻略",
        "混音案例：rap 的 back vocal 怎么设计",
        "五声音阶教学，快速学会",
    ]
    for title in checks:
        c = classify({"title": title, "desc": "", "tags": []})
        doms = "/".join(DOMAIN_CN.get(d, d) for d in c["domains"]) or "判不出"
        print(f"  {title[:20]:<22} → {INTENT_CN.get(c['intent'], c['intent'])} ｜ {doms}")

    print("\n=== 抽样 12 条（看有没有明显离谱的）===")
    step = max(total // 12, 1)
    for row in rows[::step][:12]:
        c = row["_cls"]
        doms = "/".join(DOMAIN_CN.get(d, d) for d in c["domains"]) or "待判"
        print(f"  [{INTENT_CN.get(c['intent'], c['intent'])}|{doms}] {row['title'][:34]}")

    print("\n=== 抖音卷号规划（单卷 ≤ 600 条）===")
    plan, held = plan_douyin(rows)
    for name, count, slot in plan:
        if slot == 10:
            continue
        warn = "  ⚠ 超限，需拆 -1/-2" if count > VOLUME_CAP else ""
        share = count / max(total, 1) * 100
        print(f"  {name:<28} {count:>5} 条 {share:>5.1f}%{warn}")
    print(f"  {'（不进 ima，本地 inbox 等重判）':<28} {held['待判']:>5} 条 "
          f"{held['待判'] / total * 100:>5.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
