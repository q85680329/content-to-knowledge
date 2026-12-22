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
from core.human_classify import human_domain  # noqa: E402  A18 人工分类覆盖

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
                 "私域", "商业", "电商", "带货", "职场", "管理",
                 # R32（2026-12-14）：微信收藏里饮料/快消/零售行业分析成批判不出，
                 # 原词表只有「副业创业运营销售」，缺整条消费品行业线。补行业信号词
                 # + 高频品牌名；这些都是消费品专属词，不会误伤 ai/design 等域。
                 "饮料", "饮品", "无糖", "茶饮", "咖啡", "快消", "食品", "乳业", "啤酒",
                 "经销商", "渠道", "终端", "动销", "铺货", "商超", "零售", "门店", "便利店",
                 "品牌", "营销", "财报", "年报", "大盘", "供应链", "消费者", "口味",
                 "元气森林", "东鹏", "农夫山泉", "娃哈哈", "可口可乐", " Walmart", "沃尔玛",
                 "山姆", "盒马", "永辉", "豆本豆", "养元", "露露", "外星人"),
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
    # ---------------------------------------------------------------- R29 新增
    # 待归类里有两族内容整个领域都不存在，补词也判不出：
    #   宠物 6 条（狗粮、德文卷毛猫、流浪狗、剪羊毛农场）
    #   房产 6 条（大连学区房 688/707/720/744/746、155 万叠墅）
    # 只收领域词，不收「猫」「狗」这种单字（「热狗」「狗粮测评」会串到美食/带货）。
    "pet": ("宠物", "猫咪", "狗狗", "猫粮", "狗粮", "犬粮", "猫砂", "铲屎", "养猫",
            "养狗", "撸猫", "遛狗", "流浪猫", "流浪狗", "宠物医院", "品种猫", "德文卷毛",
            "布偶猫", "金毛", "柯基"),
    "estate": ("房产", "学区房", "二手房", "买房", "卖房", "楼盘", "叠墅", "别墅",
               "首付", "房贷", "户型", "房价", "房市", "看房", "学位房", "置换房"),
    # R29：公文/申论/述职/竞聘/演讲稿在库里是一族（「写材料」「笔杆子」「金句」），
    # 原框架里没有落点，模型也只能判 none。并进「影视与读书」（书籍与文字表达）。
    "writing": ("公文", "申论", "述职", "竞聘", "演讲稿", "写材料", "笔杆子",
                "作文素材", "作文", "金句", "观后感", "写作", "文笔", "口才",
                "主持词", "发言稿"),
    # 【2026-12-09】四类「用户明确想留下、但旧 22 域无处安放」的内容。
    # 词表故意留空：它们不靠关键词命中（关键词判这批的实测置信度 0.4-0.5，
    # 全是错配），只由 bge-m3 零样本分类写入 model_classify.json 缓存来决定。
    # 词表空 = 规则层永远判不到它们，对存量条目零回归；删缓存即回退。
    # 领域名来自本地 bge-m3（描述句相似度 0.53-0.75）与开源 zero-shot 方法。
    "emotion": (),    # 情感语录、古风文案、人生感悟、婚恋随想
    "info": (),       # 时事资讯、阅兵、爱国、社会人物纪实
    "fun": (),        # 搞笑段子、情侣日常、趣味萌物、娱乐互动
    "taste": (),      # 审美趣味、艺术鉴赏、颓废美学、小众收藏
}

DOMAIN_CN = {
    "music": "音乐乐器", "ai": "AI与效率", "hardware": "数码硬件", "design": "设计与演示",
    "video": "剪辑与拍摄", "fashion": "穿搭形象", "home": "家居生活", "outdoor": "户外旅行",
    "food": "美食", "auto": "汽车", "fitness": "健身健康", "business": "商业职场",
    "game": "游戏", "sports": "体育竞技", "movie": "影视", "reading": "读书文化",
    "craft": "手工制作", "health": "健康与育儿", "fixit": "家居维修",
    "pet": "宠物", "estate": "房产", "writing": "写作与表达",
    "emotion": "情感与表达", "info": "时事资讯", "fun": "趣味日常", "taste": "审美趣味",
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
                "sports", "movie", "reading", "craft", "health", "fixit",
                "pet", "estate", "writing", "emotion", "info", "fun", "taste")

# R28（2026-12-06 用户定口径）：AI × 音乐一律归「AI与效率」。
#
# 实测 96 条 AI 音乐内容被劈成两堆（ai 58 / music 29 / 同分 8）：这类内容
# 讲的是「用 AI 工具生成/处理音乐」（Suno、udio、AI 写歌、AI 翻唱、声音克隆），
# 工具是主体、音乐是场景。用户要的是「按工具学习」——想学的是这个工具怎么用，
# 所以统一归 AI。音乐侧的损失由标签与综述主题补（条目标签里有「AI 音乐」）。
#
# 只认**主体信号**，不是「提到 AI 就算」：标题/话题/模型标签里出现下列词才改判。
# 同分优先级（music 在 ai 前）不动——它服务的是纯音乐内容内部的稳定性。
AI_FIRST_SIGNALS = (
    "ai音乐", "ai 音乐", "ai写歌", "ai 写歌", "ai编曲", "ai 编曲", "ai作曲",
    "ai 作曲", "ai歌曲", "ai 歌曲", "ai歌手", "ai 歌手", "ai翻唱", "ai 翻唱",
    "ai配音", "ai 配音", "ai音频", "ai 音频", "ai人声", "ai 人声", "ai生成",
    "ai调音", "ai音乐人", "ai创作", "ai remix", "suno", "udio", "ai singer",
    "声音克隆", "虚拟歌手", "ai 生成歌",
)


def _ai_first(text: str) -> bool:
    low = (text or "").lower()
    return any(sig in low for sig in AI_FIRST_SIGNALS)


def _valid(word: str) -> bool:
    """单字关键词一律丢弃：「包」会把「包学会」判成穿搭，「车」会把「车主」判成汽车。"""
    return len(word) >= 2 if word.isascii() or word.isalnum() else True


def _prune(keys: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    return {name: tuple(w for w in words if _valid(w)) for name, words in keys.items()}


DOMAIN_KEYS = _prune(DOMAIN_KEYS)
INTENT_KEYS = _prune(INTENT_KEYS)


def load_vocab_layer() -> dict[str, int]:
    """读「可增长词表」数据层，返回各领域新增词数。

    R29（2026-12-06 用户要求「词表全面升级」）：词表原来是硬编码在代码里的
    元组，每加一个词都要改代码、过一遍评审，规模上不去。现在拆成两层：

      - 代码层 DOMAIN_KEYS：基础词，跨领域冲突在这里挡住（人工维护）
      - 数据层 config/domain_vocab.json：由 scripts/grow_vocab.py 从
        已归类条目里**统计生成**的词（purity ≥0.75、出现 ≥4 次），可重生成

    只增不删、与代码层取并集；同一词已在别的领域里则不采纳（避免一词两主）。
    文件缺失/坏 JSON 一律当作空层——词表坏了不该让整条链路起不来。
    """
    import json

    path = Path(__file__).resolve().parent.parent / "config" / "domain_vocab.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    added = data.get("added") or {}
    if not isinstance(added, dict):
        return {}
    taken = {w for words in DOMAIN_KEYS.values() for w in words}
    counts: dict[str, int] = {}
    for domain, words in added.items():
        if domain not in DOMAIN_KEYS or not isinstance(words, list):
            continue
        bucket = list(DOMAIN_KEYS[domain])
        for word in words:
            word = str(word).strip()
            if not word or not _valid(word) or word in bucket or word in taken:
                continue
            bucket.append(word)
            counts[domain] = counts.get(domain, 0) + 1
        DOMAIN_KEYS[domain] = tuple(bucket)
    return counts


VOCAB_ADDED = load_vocab_layer()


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

    # R28：AI × 音乐统一归 AI（用户 2026-12-06 定口径：按工具学习）。
    # 只认主体信号（suno / ai音乐 / 声音克隆…），不是「提到 AI 就算」。
    # 保留被顶掉的领域作第二主题，供交叉标签与综述使用。
    if (domains and domains[0] != "ai"
            and _ai_first(f"{tags} {title} {desc}")):
        domains = ["ai"] + [d for d in domains if d != "ai"]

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


def model_tags(raw: str, media_kind: str = "") -> list[str]:
    """摘要模型读完全文后打的标签（summaries.tags），竖线分隔。

    图文条目返回空：图文的口播是背景音乐，模型据此编出「社会人心、江湖争斗」
    这类与内容无关的标签（R26 实测），拿它分类等于按歌词归类。
    """
    if media_kind == "image" or not raw:
        return []
    return [t.strip() for t in raw.replace("|", "、").split("、") if t.strip()]


# 模型兜底分类缓存（scripts/model_classify.py 写入）。
# 为什么不写库：分类是派生值，build_kb 每轮实时重算，缓存只是「模型判过的结论」，
# 放 JSON 里可一眼回退（删文件即恢复纯规则口径），也不用动 schema 与迁移。
MODEL_CLASSIFY_PATH = ROOT / "config" / "state" / "model_classify.json"
_MODEL_CACHE: dict[str, dict] | None = None


def load_model_classify() -> dict[str, dict]:
    """读取模型兜底结果：{uid: {domain, confidence, reason}}。坏文件按空处理。"""
    global _MODEL_CACHE
    if _MODEL_CACHE is None:
        try:
            raw = json.loads(MODEL_CLASSIFY_PATH.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else None
            _MODEL_CACHE = {k: v for k, v in (items or {}).items() if isinstance(v, dict)}
        except (OSError, json.JSONDecodeError):
            _MODEL_CACHE = {}
    return _MODEL_CACHE


def reload_model_classify() -> None:
    """缓存写入后清内存副本（model_classify.py 自己跑完要立刻生效）。"""
    global _MODEL_CACHE
    _MODEL_CACHE = None


def _as_model(domain: str, confidence: float) -> dict:
    """把模型判定的领域包装成与 classify() 同形状的返回值。"""
    intent = DOMAIN_DEFAULT_INTENT.get(domain, "")
    return {
        "intent": intent or "unjudged",
        "domains": [domain],
        "needs_review": not intent,
        "intent_inferred": bool(intent),
        "intent_source": "model",
        "d_score": 0,
        "i_score": 0,
        "model_confidence": confidence,
    }


# ---- R210（2026-12-15）：领域二次修正层 --------------------------------
# 背景：用户抽查公众号收藏，发现三类系统性误判（用户 16:35 拍板按此规则修正）。
#   ① PPT 内容散在 ai/business/design 三卷 → 三分规则：
#      汇报/述职场景 → business；模板/版式/设计 → design；AI 工具/提示词 → ai
#   ② 软件工具类（App/下载器/NAS/插件…）被「神器」「家庭」字样带进家居生活 → hardware
#   ③ 商业职场混入足球攻略/网盘工具/虚拟定位/Gemini 内容 → 各归各位
#   ④ 个人信息（联系方式/电话/户名）不进任何领域卷 → 留待判断（用户处置）
# 原则：只动「关键词组合明确指向另一领域」的条目，宁缺毋滥；人工裁定
# （human_domain）优先级最高，修正层不碰；命中时在 cls["_r210"] 留痕。
_R210_PPT_BIZ = ("汇报", "述职", "老板", "打工人", "年终", "周报",
                 "销售汇报", "运营可视化", "职场", "会议纪要")
_R210_PPT_DESIGN = ("模板", "版式", "排版", "美化", "审美", "设计")
_R210_PPT_AI = ("AI", "ai", "提示词", "Gemini", "生成", "NotebookLM",
                "Kimi", "Skill", "Agent", "GPT", "DeepSeek")
# 注意：不放「神器」「工具」「打卡」「系统」「Star」「白嫖」——
# 「系统学习」「Pol Star」「白嫖干货」首轮实测全误伤（16:41 收紧），
# 系统类用复合词，Star 用 "k Star"（GitHub star 数格式）。
_R210_TOOL = ("App", "APP", "app", "软件", "下载", "磁力", "直播源", "NAS",
              "Docker", "插件", "安装包", "网盘", "浏览器", "脚本", "开源",
              "GitHub", "k Star", "TVBox", "虚拟定位", "破解", "越狱",
              "Windows", "Win10", "Win11", "win10", "PC端", "PC", "模拟器",
              "网站", "Dism", "驱动", "重装系统", "系统优化", "管理系统",
              "操作系统", "纯净系统", "系统镜像", "精简系统")
_R210_SPORTS = ("实况足球", "PES", "pes", "球员", "阵型", "战术", "足球",
                "妖人", "球探", "金童", "教练面板", "eFootball", "FIFA",
                "fifa", "工资帽", "阵容搭配")
_R210_PERSONAL = ("联系方式", "户名", "手机号")


def _r210_recorrect(title: str, cls: dict) -> dict:
    """R210 领域二次修正：只重排 domains[0]，不产生新结构。"""
    if not cls.get("domains"):
        return cls
    cur = cls["domains"][0]
    t = title or ""

    # ④ 个人信息：电话/户名/联系方式 → 不进领域卷（domains 置空 → 待判断）
    # 手机号用前后断言防抖音长数字 ID 误匹配（首轮实测 "Douyin favorite
    # 7149…" 被误判，16:38 修正）。
    if any(w in t for w in _R210_PERSONAL) or re.search(r"(?<!\d)1[3-9]\d{9}(?!\d)", t):
        fixed = dict(cls)
        fixed["domains"] = []
        fixed["_r210"] = "personal-info → 待判断"
        return fixed

    # ① PPT 三分规则（用户拍板：工具看AI、场景看职场、模板看设计）
    if "PPT" in t or "ppt" in t:
        if any(w in t for w in _R210_PPT_BIZ) and cur != "business":
            fixed = dict(cls)
            fixed["domains"] = ["business"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = f"PPT汇报场景: {cur} → business"
            return fixed
        if any(w in t for w in _R210_PPT_DESIGN) and cur != "design":
            fixed = dict(cls)
            fixed["domains"] = ["design"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = f"PPT模板设计: {cur} → design"
            return fixed
        # AI 做PPT 的工具/提示词归 ai：已在 ai 则不动，在别卷也归 ai
        if any(w in t for w in _R210_PPT_AI) and cur != "ai":
            fixed = dict(cls)
            fixed["domains"] = ["ai"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = f"PPT工具提示词: {cur} → ai"
            return fixed

    # ③ 商业职场混入的非商业内容（足球攻略/工具/AI）
    if cur == "business":
        if any(w in t for w in _R210_SPORTS):
            fixed = dict(cls)
            fixed["domains"] = ["sports"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = "足球攻略误入商业职场 → sports"
            return fixed
        if any(w in t for w in _R210_TOOL):
            fixed = dict(cls)
            fixed["domains"] = ["hardware"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = "软件工具误入商业职场 → hardware"
            return fixed
        if any(w in t for w in _R210_PPT_AI):
            fixed = dict(cls)
            fixed["domains"] = ["ai"] + [d for d in cls["domains"][1:]]
            fixed["_r210"] = "AI内容误入商业职场 → ai"
            return fixed

    # ② 家居生活混入的软件工具（NAS/App/下载器/直播源…）
    if cur == "home" and any(w in t for w in _R210_TOOL):
        fixed = dict(cls)
        fixed["domains"] = ["hardware"] + [d for d in cls["domains"][1:]]
        fixed["_r210"] = "软件工具误入家居生活 → hardware"
        return fixed

    # 音乐乐器里的盗版歌曲下载器（「VIP付费歌曲免费下载神器」不是乐器内容）。
    # 注意不能放宽到「插件/安装包/破解」——混响插件、机架声卡调试是正经
    # 音乐制作内容（首轮实测误伤 45 条，16:40 收窄）。
    if cur == "music" and any(w in t for w in (
            "付费歌曲", "免费下载", "无损下载", "VIP歌曲", "歌曲下载",
            "破解版")):
        fixed = dict(cls)
        fixed["domains"] = ["hardware"] + [d for d in cls["domains"][1:]]
        fixed["_r210"] = "下载工具误入音乐乐器 → hardware"
        return fixed

    return cls


def classify_item_with_fallback(
    title: str,
    desc: str = "",
    tags=None,
    extra_tags=None,
    media_kind: str = "",
    uid: str = "",
) -> dict:
    """判不出领域时，按两条兜底链重判：先模型标签，再模型判定缓存。

    R27（2026-12-06）：21-待归类 的 172 条里，用现口径（标题+#话题）判出 0 条，
    单靠摘要正文只多 11 条，而把模型标签当 tag 能判出 65 条——平台话题
    （#抖音图文来了）是运营词，模型标签（「混音教程」「音频插件」）才是内容词。

    但**合并**两套标签有代价：已归好的条目被模型标签顶到别的领域，实测
    46 条组级迁移，抽样 3 条明显错位（任务栏音乐控制器 → 音乐乐器）。
    所以只做兜底：现口径判得出就绝不看第二证据源，对存量零回归。

    R29（2026-12-06）：剩下 107 条的标题和话题里根本没有领域词（学区房、
    狗粮、公文写作），补词救不了。这时才查 model_classify.py 的结果——
    模型读标题+标签+摘要判定、只收高置信度，uid 为空则不查（零回归）。
    """
    # A18（2026-12-06）：人工裁定最高优先。文件不存在 / 为空时
    # human_domain() 恒为空串，此分支不进入，对存量归卷零影响；只有
    # apply_decisions.py 双开关确认后写入的 uid 才会改判。
    override = human_domain(uid) if uid else ""
    if override in DOMAIN_KEYS:
        return _as_model(override, 1.0)

    cls = classify_item(title, desc=desc, tags=tags)
    if cls["domains"]:
        # R210：分类结果过二次修正层（人工裁定已在上面的 override 返回，不经修正）
        return _r210_recorrect(title, cls)
    if extra_tags and media_kind != "image":
        base = list(tags) if tags is not None else list(extract_tags(f"{title} {desc or title}"))
        alt = classify_item(title, desc=desc, tags=base + list(extra_tags))
        if alt["domains"]:
            return _r210_recorrect(title, alt)
    if uid:
        hit = load_model_classify().get(uid) or {}
        domain = hit.get("domain") or ""
        if domain in DOMAIN_KEYS:
            return _r210_recorrect(title, _as_model(domain, float(hit.get("confidence") or 0)))
    return cls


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
    "pet": "log",          # 宠物多是日常记录/经验分享
    "estate": "learn",     # 房产多是选筹讲解
    "writing": "learn",
    # 新四类：情感/时事/趣味是欣赏或记录，审美偏灵感；都不带教程信号。
    "emotion": "watch", "info": "watch", "fun": "watch", "taste": "inspire",
}

DOMAIN_GROUP = {
    "music": "音乐乐器",
    # R207（2026-12-15）：business 拆出独立卷组「商业职场」。
    # 旧映射 business→AI与效率 是 ima 时代「夹删不掉，能复用就不新增」的妥协
    # （R29 注释）；现在 ima 首投延后、Obsidian vault 是主输出，文件夹可自由
    # 新建，前提失效。商业/职场内容（销售总结、管理汇报、市场分析，库内 100 条）
    # 塞在 AI与效率 里语义全错——用户是销售，这是他最常用的分类。
    "ai": "AI与效率", "business": "商业职场",
    "hardware": "数码与工具", "game": "数码与工具",
    "design": "设计与影像", "video": "设计与影像",
    "fashion": "生活与形象", "home": "生活与形象", "fitness": "生活与形象",
    "craft": "生活与形象",
    # 美食并入生活：不值得单开一卷，卷内用二级标题分节
    "food": "生活与形象",
    "outdoor": "户外与出行", "auto": "户外与出行",
    "movie": "影视与读书", "reading": "影视与读书",
    # R293 结构精简：长尾三组（体育与竞技 59 / 健康与育儿 56 /
    # 家居维修 24，合计 139 条）并入「生活与形象」。理由与实现见
    # build_kb.py 同名注释；domain key 保持不变（sports/health/fixit
    # 仍是 domain 名），只改它指向的组——这样 frontmatter 的
    # domain 与 tags 仍保留原始细分，可检索、可反查。
    "sports": "生活与形象",
    # R24 新增两组：生活实用类内容原先没有落点（260 条待归类的主要来源）
    "health": "生活与形象",
    "fixit": "生活与形象",
    # R29：宠物与房产都按「家庭生活决策」并进生活与形象，不新开夹
    # （ima 的夹删不掉，能复用就不新增）
    "pet": "生活与形象",
    "estate": "生活与形象",
    "writing": "影视与读书",
    # 新四类映射到现有卷组，不新开夹：ima 夹删不掉，能复用就不新增。
    # 情感/审美并入影视与读书（都是文字欣赏类），时事并入同组，趣味并入生活。
    "emotion": "影视与读书",
    "info": "影视与读书",
    "fun": "生活与形象",
    "taste": "影视与读书",
}
# R293：长尾三组已并入生活与形象，组数 11 → 8。
GROUP_ORDER = ["音乐乐器", "AI与效率", "商业职场", "数码与工具", "设计与影像",
               "生活与形象", "户外与出行", "影视与读书"]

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
