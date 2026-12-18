#!/usr/bin/env python
"""游戏内容与数码硬件的边界判定。

背景
----
知识库的分域里有一条 `game` 领域，而 `DOMAIN_GROUP["game"] = "数码与工具"`。
原设计只允许「游戏主机 / 游戏外设」进库（见 GROUP_DESC["数码与工具"]），
但实际收录里混进了大量**游戏实况、攻略、枪械配置、阵容搭配、折扣资讯**——
它们对「数码与工具」这个分类是纯噪声：讲的是游戏本身，不是技术。

判定口径
--------
两个分数，谁高谁赢（技术侧得 4 分才算数）：

    tech  = 标题命中技术锚点 × 4 + 正文命中技术锚点 × 1
    game  = 标题命中玩法/作品词 × 4 + 正文命中玩法/作品词 × 1 + 标题命中作品名 × 4

* `tech > game` → 保留（内容主体是硬件/驱动/外设）
* `game >= tech` → 排除（内容主体是「怎么玩这个游戏」）

标题权重 4 倍于正文：标题是作者自己给的题目，最能代表内容主体；
正文里出现「电脑」「设置」几乎每条游戏视频都有，不能当保留依据。

第 3 条保守口径是刻意的：宁可少收，也不要让知识库变成游戏实况站。
用户 2026-12-05 的原话是「烟云/武器配置/cs2 这种明显游戏的为什么进库了呢」，
并点名了「万象棋 / 萤火 / FC24 基础设置教程」。

只读模块：不碰数据库、不改状态。
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- 技术锚点（保留侧）

# 具体的技术产品/系统名词。刻意不收「屏幕/手柄/cpu/帧数/画质/性能」这类
# 泛词——它们在游戏视频里出现得太多，会把攻略内容误救回来。
TECH_ANCHORS: tuple[str, ...] = (
    # 显示 / 外设
    "显示器", "机械键盘", "客制化键盘", "键帽", "鼠标垫", "鼠标", "键盘", "外设",
    # 主机硬件
    "显卡", "显存", "驱动", "n卡", "英伟达", "nvidia", "rtx", "gtx",
    "内存", "固态", "硬盘", "路由器", "掌机", "装机", "nas",
    "扩展坞", "充电宝", "移动电源", "u盘", "水冷", "散热", "主板", "电源",
    "摄像头", "耳机", "音响", "打印机", "平板", "笔记本", "笔记本电脑", "台式机",
    # 图形技术
    "dlss", "fsr", "gsync", "freesync", "垂直同步", "抗锯齿", "光追", "光线追踪",
    "mini led", "oled", "hdr", "3d应用设置",
    # 系统 / 软件
    "电脑知识", "电脑技巧", "电脑设置", "系统设置", "windows", "win11", "win10",
    "输入法", "动态壁纸", "控制面板", "n卡app", "nvidia app",
    # 桌搭 / 房间硬件
    "桌搭", "桌面改造", "电竞房", "电竞桌", "升降桌", "显示器支架", "氛围灯",
    # 硬件品牌
    "雷蛇", "罗技", "达尔优", "凯酷", "ikbc", "filco", "樱桃", "杜伽",
    "varmilo", "leopold", "hyperx", "西部数据", "希捷", "海盗船", "玩家国度",
)

# ---------------------------------------------------------------- 玩法 / 作品词（排除侧）

# 玩法对象：枪械、角色、装备、构筑、进度。
GAMEPLAY_MARKERS: tuple[str, ...] = (
    # 枪械 / 战斗
    "微调", "配枪", "枪配", "改枪", "刷枪", "枪械", "枪法", "压枪", "枪械改装",
    "武器配置", "武器推荐", "霰弹枪", "突击步枪", "冲锋枪", "狙击枪", "瞄准镜",
    "枪管", "弹匣", "灵敏度", "准星", "键位", "无后座力", "后坐力",
    "天梯", "排位", "上分", "段位", "匹配机制", "开黑", "队友", "身法",
    "蹲伏", "跳伞", "落地成盒", "击杀集锦", "精彩击杀", "战绩", "冲超",
    # 养成 / 构筑
    "阵容", "羁绊", "抽卡", "卡池", "养成", "心法", "武学", "奇术", "铭牌",
    "通行证", "战令", "皮肤", "彩蛋", "隐藏任务", "隐藏活动", "速刷",
    "刷材料", "刷装备", "刷经验", "刷等级", "刷币", "开荒", "萌新",
    "新手攻略", "新手教学", "阵容大赛", "流派", "出金",
    "装备搭配", "武器搭配", "天赋", "技能搭配", "掉落", "奖励",
    # 资讯 / 推荐 / 促销（游戏圈信息，不是知识）
    "喜加一", "新游推荐", "游戏推荐", "游戏盘点", "游戏资讯", "试玩",
    "公测", "测试资格", "实况", "解说", "攻略组", "赛季", "版本更新",
    "折扣", "大促", "夏促", "秋促", "史低", "订阅", "白嫖", "兑换码",
    "兑换口令", "礼包", "抽奖", "福利", "预告", "攻略", "游戏教学",
    "游戏设置", "游戏选项", "怎么玩", "玩法", "游戏技巧", "新手须知",
    "入坑", "开黑教学",
    # 足球游戏（FC24 / FIFA）专属
    "角球", "进球", "战术板", "阵型", "球员", "守门", "点球", "任意球",
    "国家队", "经理模式", "外援", "射手", "前锋", "后卫", "滑块", "防守",
)

# 具体作品名（中文/混排，子串匹配）——用来把排除理由写具体，也参与打分。
# 刻意不收「吃鸡 / 崩坏 / 萤火」这类歧义词：美食视频有「好吃鸡蛋」，
# 影视标签有「萤火计划」，收进来就是误伤。真要收，用「吃鸡游戏」「萤火突击」。
GAME_WORKS_CN: tuple[str, ...] = (
    "使命召唤", "战地", "cs2", "csgo", "三角洲", "原神", "黑神话",
    "万象棋", "燕云十六声", "永劫", "无畏契约", "和平精英", "蛋仔",
    "逆水寒", "鬼谷八荒", "文明6", "潜水员戴夫", "遗迹2", "黎明杀机",
    "第一后裔", "原子之心", "萤火突击", "星际战甲", "森林之子",
    "原始部落", "纪元1800", "星露谷", "地平线", "夜莺传说", "幻兽帕鲁",
    "元梦之星", "第五人格", "明日方舟", "蛋仔派对", "王者荣耀", "崩坏3",
    # 2026-12-05 复核补：分类器判不出 game 领域、靠作品名兜住的漏网条目
    "装甲核心", "足球经理", "泰拉瑞亚", "艾尔登法环", "博德之门",
    "赛博朋克2077", "星穹铁道", "绝区零", "鸣潮", "恐怖分子",
)

# 英文/数字作品名——必须按词边界匹配，否则 "fc" 会命中 "fc" 之类噪声。
# 【2026-12-11 R72 收紧】`cod\d{0,2}` 允许零数字，裸英文词 "cod"（鳕鱼）
# 和 Whisper 幻觉伪词（Sprinter 案的「Cast、Cod、Kick」词表）都会撞上
# COD（使命召唤）。改成必须带数字或 m（CODM）；裸 cod 收掉。生产库实测：
# 含裸 cod 的 9 条里，真游戏条目都有其他锚点兜住（「使命召唤」「战地」
# 「开黑」玩法词），收紧后无一漏放。
GAME_WORKS_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?:ea)?fc\d{2,3}"
    r"|fifa\d*"
    r"|cod(?:m|\d+)"     # 使命召唤：COD19/CODM；裸 cod 不是作品名（R72）
    r"|bf\d"
    r"|fm\d{2,3}"          # 足球经理 FM24（分类器判不出 game 领域，只能靠作品名兜）
    r"|warframe|wayfinder|warhaven"
    r"|the\s*finals"
    r")(?![a-z0-9])",
    re.I,
)


def _norm(text: str) -> str:
    return (text or "").lower()


def extract_tags(text: str) -> list[str]:
    """从标题里提 # 话题（与 build_kb / plan_structure 同源口径）。"""
    from core.textutil import extract_tags as _extract

    return _extract(text)


def _count(words: tuple[str, ...], blob: str) -> list[str]:
    return [w for w in words if w in blob]


def matched_works(text: str) -> list[str]:
    """标题里命中的具体游戏作品名（用于写排除理由）。"""
    out: list[str] = []
    low = _norm(text)
    for w in GAME_WORKS_CN:
        if w in low and w not in out:
            out.append(w)
    for m in GAME_WORKS_RE.finditer(text or ""):
        w = m.group(0)
        if w.lower() not in {o.lower() for o in out}:
            out.append(w)
    return out


def score(title: str, tags=None, body: str = "") -> dict:
    """返回 {'tech': n, 'game': n, 'tech_hits': [...], 'game_hits': [...], 'works': [...]}"""
    title = title or ""
    tags = tags or []
    body = body or ""
    t_blob = _norm(" ".join([title, " ".join(tags)]))
    b_blob = _norm(body)

    t_tech = _count(TECH_ANCHORS, t_blob)
    b_tech = _count(TECH_ANCHORS, b_blob)
    t_game = _count(GAMEPLAY_MARKERS, t_blob)
    b_game = _count(GAMEPLAY_MARKERS, b_blob)
    t_works = matched_works(title)
    b_works = matched_works(body[:300])

    tech_score = 4 * len(t_tech) + len(b_tech)
    game_score = 4 * len(t_game) + len(b_game) + 4 * len(t_works) + len(b_works)
    return {
        "tech": tech_score,
        "game": game_score,
        "tech_hits": t_tech + b_tech,
        "game_hits": t_game + b_game,
        "works": t_works + b_works,
    }


# 游戏语境词：用来确认「这条确实是关于电子游戏的」。
# 只在命中具体作品名时才作为旁证，避免把美食/影视里的同形词拉进来。
GAME_CONTEXT: tuple[str, ...] = (
    "游戏", "steam", "手游", "端游", "主机", "xgp", "epic", "ps5", "xbox",
    "攻略", "电竞", "fps", "3a", "玩家", "联机", "单机", "试玩", "实况",
    "通关", "喜加一", "白嫖", "游戏机",
)

# ---------------------------------------------------------------- 策略/棋类游戏
#
# 【2026-12-05 补】用户反馈「王者万象棋还是被收录了」——查出来是**漏网的
# 真正路径**：这类内容的标题里**没有游戏名**（游戏名在 OCR 或正文里），
# 标题写的是「禁阵营别慌！5大阵营各5套强势阵容」「安琪拉模块教学」。
# 作品名匹配只看标题 → 匹配不上 → 规则根本没被触发。
#
# 判据改为**游戏专有词共现**：棋类/策略游戏有一整套别的领域不用的词
# （阵营、棋子、阵容、羁绊、天赋、模块、开局、刷牌…）。
# 单独一个词会误伤（护肤的「皮肤」、混音的「微调」），但**多个一起出现**
# 且标题/正文里没有任何技术锚点时，基本只能是游戏内容。

STRATEGY_GAME_WORDS: tuple[str, ...] = (
    # 棋类 / 策略
    "阵营", "棋子", "棋局", "对局", "开局", "落子", "走法", "吃子", "翻牌",
    "阵容", "羁绊", "流派", "上分", "段位", "出装", "铭牌", "棋谱",
    "天赋", "技能搭配", "装备搭配", "核心装备", "特殊装备",
    "抽卡", "卡池", "出金", "保底", "氪金", "养成",
    "模块", "英雄", "皮肤 兑换", "兑换码", "兑换口令",
    "新手攻略", "新手教学", "阵容大赛", "玩法", "怎么玩",
    "手游", "端游", "steam", "电竞", "游戏实况", "游戏攻略", "游戏教学",
)

# 领域词与游戏词的重叠区：这些词在非游戏语境里也常见，
# 单独命中不算数，必须多个专有词共现。
#
# ⚠ 「抽卡」已从这张表移出（2026-12-05）：AI 视频圈说「一条视频就可以
# 抽卡支出」——抽卡是「随机抽到好片段」的意思，与游戏抽卡无关。
# 实测 seq=1790「用AI做电影级大师镜头」因「抽卡+英雄+玩法」被误判成游戏内容。
STRATEGY_EXCLUSIVE: tuple[str, ...] = (
    "阵营", "棋子", "羁绊", "阵容", "流派", "上分", "段位", "出装",
    "卡池", "出金", "保底", "新手攻略", "阵容大赛",
)


def in_game_scope(domains, title: str, tags=None, body: str = "") -> bool:
    """这条内容是否属于「电子游戏」范畴——决定要不要用排除规则。

    两条入口：
    1. 分类器把 game 放进 domains（首选或次选都算）；
    2. 分类器没判成 game（EA FC 之类曾被判成体育），但标题里有**具体作品名**
       且有游戏语境或玩法词作旁证。

    还有一条**弱旁证**（第 3 条）：标题里没有作品名，但**话题标签**里有作品名
    （「标题平淡 + #cs2」这种写法），且同时有游戏语境词，也算游戏范畴。
    这条只影响「要不要检查」，**不改打分权重**——作品名依然只看标题，
    否则「#原神 的桌搭展示」会被当成游戏内容误杀。
    实测对在库 2203 条零影响（纯防未来增量采集漏网）。
    """
    if "game" in (domains or []):
        return True
    tags = tags or []
    if matched_works(title):
        blob = _norm(" ".join([title or "", " ".join(tags)]))
        if _count(GAME_CONTEXT, blob) or _count(GAMEPLAY_MARKERS, blob):
            return True
        b_blob = _norm((body or "")[:400])
        return bool(_count(GAME_CONTEXT, b_blob) or _count(GAMEPLAY_MARKERS, b_blob))
    # 第 3 条：标签旁证
    if matched_works(" ".join(tags)):
        blob = _norm(" ".join([title or "", " ".join(tags)]))
        if _count(GAME_CONTEXT, blob) or _count(GAMEPLAY_MARKERS, blob):
            return True
    return False


def game_content_reason(title: str, tags=None, body: str = "") -> str:
    """判定这条是不是「游戏内容」。

    返回空串 = 保留（技术内容）；返回非空 = 应排除，值是排除理由。
    """
    s = score(title, tags, body)
    if s["tech"] > s["game"]:
        return ""
    if s["game"] == 0:
        # game 领域里既没玩法词也没作品名、又没技术锚点：讲的是游戏本身
        # （评测、吐槽、赛季闲聊），同样不是可复用知识。
        return "游戏领域内容，无硬件/技术锚点"
    hits = s["game_hits"][:3]
    if s["works"]:
        tag = f"游戏内容（{s['works'][0]}）"
        if hits:
            tag += "：" + "、".join(hits)
        return tag
    return "游戏内容：" + "、".join(hits)


def strategy_game_reason(title: str, tags=None, body: str = "") -> str:
    """判定「游戏专有词共现」——补上作品名只在 OCR/正文里的漏网。

    【2026-12-05】用户发现「王者万象棋」仍被收录。查出来两条（seq=2943/2949）：
    标题里**没有游戏名**（写的是「禁阵营别慌！5大阵营各5套强势阵容」、
    「安琪拉模块教学」），游戏名在 OCR 与正文里。作品名匹配只看标题 →
    匹配不上 → 规则压根没触发。

    判据：**多个游戏专有词共现**（阵营+棋子+阵容…），且没有任何技术锚点。
    单词会误伤（护肤的「皮肤」、混音的「微调」），但多个专有词同时出现
    且零技术锚点时，基本只能是游戏内容。

    返回空串 = 保留；非空 = 应排除。
    """
    s = score(title, tags, body)
    if s["tech"] > 0:
        return ""          # 有技术锚点 → 是「用技术做某事」，保留
    blob = _norm(" ".join([title or "", " ".join(tags or []), (body or "")[:600]]))
    exclusive = _count(STRATEGY_EXCLUSIVE, blob)
    generic = _count(STRATEGY_GAME_WORDS, blob)
    # 两级判据：
    # - ≥2 个**排他词**（阵营/棋子/羁绊/阵容…，这些词别的领域基本不用）
    # - 或 ≥1 个排他词 + ≥3 个游戏词（模块/英雄/玩法… 单独太泛，要凑够量）
    # 单词会误伤（护肤的「皮肤」、混音的「微调」），多词共现才安全。
    if len(exclusive) >= 2 or (len(exclusive) >= 1 and len(generic) >= 3):
        hits = list(dict.fromkeys(exclusive + generic))[:3]
        return "游戏内容（策略/棋类）：" + "、".join(hits)
    return ""


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=游戏门旧实现；真相源 decision_policy + in_game_scope()
def is_game_primary(domains) -> bool:
    """只有「游戏」是首选领域时才用这套规则。

    domains[0] 是分类器给出的主领域。若主领域是 ai / hardware 等，
    这条内容本身讲的可能是别的领域，不该被游戏规则误伤。
    """
    return bool(domains) and domains[0] == "game"
