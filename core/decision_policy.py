"""A17 价值过滤口径机制（Shadow 层）。

用户 2026-12-06 21:54 拍板「按 A17 来」。本模块是四步改造的**口径唯一来源**：
把「准确分类」与「进不进正式卷」拆成两个维度——分类仍由
``plan_structure.classify_item()`` 唯一入口维护（本模块完全不碰），
这里只回答「进哪一层 / 判不判得动」。

对照 ``scripts/quality_filter.py`` 的三处病灶（见 OPEN_QUESTIONS.md 21:40 段）：
1. **判得太早**：生产规则只把 ``title`` 传给 classify_reason，正文没转录就按
   标题判死。本模块把正文与画面文字一并纳入证据，证据不足一律弃权（hold）。
2. **判得太硬**：生产只有 keep/drop 两态。本模块引入正式 ``hold``（弃权）态，
   未评分 / 模型拒答 / 软推销无知识信号都不再直接 drop。
3. **判完不回流**：本模块输出细化原因码 + ``policy_version``，配合
   ``decision_reviews`` 表做分层选样（含被排除样本）与人工结论写回。

更根本的混用：分类（``bucket``/主题）与入库过滤（``keep_status``）被压成
一个字段。本模块用 ``decision_layer`` 表达「进哪一层」：
  core     正式卷：有可消化成文字的知识
  asset    素材层：有图/可听但无文字知识，不消失、不投 ima
  review   待复核：证据不足 / 矛盾 / 疑似误杀
  excluded 明确排除：纯交易、讲怎么玩（仍留记录，可复活）

**Shadow 约束（A17 第 4 步）**：本模块不写库、不调 LLM、不改任何生产字段。
调用方 ``scripts/shadow_decision.py`` 只把结果写进 v12 新增列。
切换生产（改 quality_filter 默认处置）必须等试点报告 + 用户再次确认。

阈值 ``RAW_MIN_BODY_CHARS=200`` / ``RAW_MIN_OCR_CHARS=100`` 来自本库实测口径
（P4「118 条 drop 有 ≥200 字正文」、A16「纯展示型 OCR≤100 字」），
不是照搬业界经验值；试点后由 Shadow 报告重新定标。
这是**决策层原始字宽筛**，与卷层证据判据（core.evidence 的 40/20 有效字）
用途不同、故意不等，不是待修的口径分叉。

**2026-12-08 修正（a17-form-2，候选未上线）**：实测否掉了上面「两套阈值无害」
的判断——同一批条目出现「决策层判无证据、卷层判有正文」的夹缝（OCR 有效字
20~100 之间），另有 535 条视频因为关键帧还没抽就被判成「没证据」。证据是否
到货是**客观事实**，不该有两个标准。候选口径改用 ``core.forms`` 六形态：
证据判据与卷层同源（有效字 40/20），「还没查」单列 ``EVIDENCE_PENDING`` 且
不落终态。生产口径在本文件里保持原样，直到差异清单被确认。

**2026-12-08 二次修正（同为候选口径）**：素材层（``asset``）**不进卷**
（``core/store.in_volume_where``），所以「谁进素材层」等价于「谁静默消失」。
原判据是 ``not knowledge and has_media``——把 30 个关键词没命中当成「读者读
不出文字」，实测吞掉 179 条：154 条有真实口播（壶铃动作、桌搭思路）、25 条
成块图文（PPT 模板、述职稿、和弦走向、潮汐表）。现改为**以真实文字量兜底**：
口径内口播有效字 ≥ ``MIN_SPEECH_CHARS``、或图片画面文字 ≥
``DISPLAY_ONLY_MIN_OCR_CHARS``（200）就不进素材层，交回「历史 drop → 弃权」
与「其余 → 主卷」两条既有规则。视频**不能**用 OCR 长度判——它的 ``ocr_text``
是模型对关键帧的自述（``[关键帧] 画面：…``），2741 条里约 250~300 条的
「有正文」完全靠这段描述撑着，是下一批要单列的病灶（自检 Q137 已锁现状）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .evidence import MIN_SPEECH_CHARS  # noqa: E402
from .forms import from_row as form_from_row  # noqa: E402
from .game_filter import (  # noqa: E402
    game_content_reason,
    matched_works,
    score,
    strategy_game_reason,
)
from .performance_demo import is_performance_demo, performance_demo_reason  # noqa: E402
from .shopping_filter import classify_reason

# 策略版本：规则/阈值/原因码任一变更都必须升版，否则复核结论无法归因。
# a17-form-3（2026-12-08）：六形态口径转正，并叠加两处修正——
#   A 证据只认画面上的字（core.evidence.ocr_evidence_chars 接 onscreen_only）
#   B 去掉「标题必须带展示词」才进素材层的前置门
# 实切结果（库内逐条重算）：core 2551→2486、asset 493→620、review 207→149、
# excluded 155→151。注意 output/p0-impact-20261208.md 里的 2453/662/140/151
# 是沙盒模拟算的、与实切不符（asset 差 42），那份只作方向参考。
# a17-form-4（2026-12-08）：切断「摘要自证」，并补知识信号的领域词——
#   C 判定正文只读原始证据（转录 + 画面文字），不再把摘要算进去。
#     摘要也是模型生成的二手内容，拿它当证据就是自证循环：模型先写「讲了
#     插件参数」，判定再读到「插件/参数」→ 结论成立，而真正的可核验证据
#     可能一个字都没有。实测 115 条仅摘要含知识词（其中 core 49 条）。
#   D KNOWLEDGE_WORDS 从 26 个通用教学词扩到 68 个（加领域名词）。
#     C 与 D **必须同批**：只做 C 会把 22 条真教程（混音插件、DIY 改装）
#     赶出主卷——它们掉出去不是因为摘要撒谎，而是词表认不出领域名词。
# 实测：core 2486→2484、asset 620→627、review 149→141、excluded 151→154。
# 3 条新排除逐条核过（2 条游戏内容 + 1 条玻璃胶硬推销），不是误杀。
# ↑ 以上均为 form-4 转正当时的历史值，**不要当现状引用**；当前基线（会随
#   `filtered` 救援/新增收藏变化）见 docs/decision-policy.md §4.1.4。
# a17-form-5（2026-12-11，R70）：第三类证据源「画面标签清单」。弹奏演示类
# 视频（吉他教学等）的知识在手上不在嘴上，关键帧字幕是一列技巧名
# （「勾弦、揉弦、切音扫弦」），散文有效字 8~15 过不了 20 字门槛，结构性
# 判 NO_EVIDENCE。标签清单是 L1 真实画面文字（≠R56 关掉的「画面」段模型
# 叙述），判据：≥3 个互不相同的 2~6 字含汉字标签，单源 core/evidence.
# ocr_label_items()，core/forms 与卷层 has_verifiable_body 同源消费。
# 判定层行为变化：NO_EVIDENCE 收窄 → 部分 asset/keep 回 core/keep。
# a17-form-6（2026-12-11）：弹奏演示类归卷拍板（用户原话「勾弦、揉弦、
#   切音扫弦」这些是我需要的，直接判进主卷）。乐器弹奏/演示视频按标题词面
#   （单源 core/performance_demo.PLAY_WORDS）判 core/keep 主列表，**不碰
#   证据口径**——无可核验正文的进主卷后仍降级渲染、不编摘要；改的只是
# a17-form-7（2026-12-11）：form-6 加推销门。弹奏拍板规则不能绕过
#   「明确交易信号」硬推销排除（卖琴卖课带货视频不因标题带吉他进主卷）；
#   泛推销软词不拦（拍板优先）。form-6（同日，无推销门的初版）写入后
#   即被本版取代，入库仅数分钟、无外部引用，入 LEGACY。
# a17-form-6（2026-12-11）：弹奏演示类归卷拍板（用户原话「勾弦、揉弦、
#   切音扫弦」这些是我需要的，直接判进主卷）。乐器弹奏/演示视频按标题词面
#   （单源 core/performance_demo.PLAY_WORDS）判 core/keep 主列表，**不碰
#   证据口径**——无可核验正文的进主卷后仍降级渲染、不编摘要；改的只是
#   asset→core 的归卷落点。伴奏/歌单/说唱盘点等音乐氛围内容不在词表、
#   维持素材层。实切结果见 docs/decision-policy.md §4.3。
# a17-form-8（2026-12-11）：游戏门收紧（R72）。弹奏拍板（form-7）落地时
#   发现 Sprinter 吉他教学被转录幻觉伪词「Cod」撞上 COD 作品名正则排除
#   出卷，同批还有 1 条吉他指板教学、1 条 Gemma 手机部署教程。两处收紧：
#   ① game_filter.GAME_WORKS_RE 的 cod\d{0,2}→cod(?:m|\d+)，裸 cod 不是
#   作品名；② _game_signal ③ 作品名仅在正文命中（标题/标签没有）时必须
#   同时有玩法词才兜底——正文是 ASR/OCR 产物，幻觉伪词/歌词都可能撞名。
#   实切结果见 docs/decision-policy.md §4.4。
# a17-form-9（2026-12-18）：用户主动导入豁免（修 P9 弃权层真缺陷）。
# 导入侧（ingest_generic / bilibili_import）写 keep_reason='用户主动导入，
# 跳过抖音价值过滤' 并直接 keep，但判定链没有对应豁免分支，又用
# classify_reason() 的软推销词把这些条目重新判掉一次。
# 实测后果（生产库核查）：全库 PROMO_SOFT 92 条中 **76 条是误判**，
# 真·抖音带货条目只有 16 条；误伤最重的是用户自己的业务数据——大连办事处
# 考核细则 / 稽查费用明细 / 活动执行分配 / 经销商出库清单 / 销售进度表等
# 75 条 WPS 全停在弃权层（不进主卷 = 检索不到）。
# 根因：这些词出现在**公司内部促销费用核销单**里（「团购/折扣/特价/秒杀」
# 是费用科目，不是带货话术）。
# 改法：keep_reason 含「用户主动导入」时**跳过推销门**（硬推销也跳：用户
# 自己导入的东西，没有"该不该进卷"的疑问），证据门与游戏门照旧。
# 实切：1711 条用户导入条目中恰好 76 条 review/hold→core/keep，其余零变动。
# 详见 docs/decision-policy.md §4.5。
# a17-form-10（2026-12-18）：素材层出口去掉「必须无知识信号」这个必要条件。
#   起因：R241 修了三个 OCR **解析**口径 bug（关键帧单行多段漏分段 / 机械回溯
#   的版本号边界 / 纯英文标签被过滤），画面文字证据随之变准——这本是好事，
#   却连带踩出判定链的一个老缺口：
#   ④ 出口写成 `not knowledge and has_media and not _has_displayable_text(...)`，
#   关键词表只有 30 个词，说唱混音条目的画面文字里偶然出现「混响」「delay」
#   「效果器」，歌单条目出现「字幕」——命中一个词就否决素材层出口，条目掉到
#   ⑤ 的弃权卷。实测 3 条（说唱混音 / King Von 歌单 / 40 分钟歌单）随 R241
#   从 asset/keep 掉进 review/hold：**既白占人工复核名额**（队列 +3），
#   又把「有图可看但读不出文字」的展示类从素材层挪进弃权层。
#   改法：与 ① 出口同源——**读不出足够文字**（口播 <40 且非图片，或图片
#   OCR <200）就是素材层，与有没有命中关键词无关。关键词只在**文字量充足**
#   时用来区分「真讲知识」与「只是展示」。
#   详见 docs/decision-policy.md §4.6。
POLICY_VERSION = "a17-form-10"
POLICY_VERSION_FORM = POLICY_VERSION   # 形态口径就是生产口径，不再两套并存
# 历史版本只为校验存量行（validate_decision / 审计回溯用），不参与判定。
LEGACY_POLICY_VERSIONS: tuple[str, ...] = (
    "a17-form-8", "a17-form-7", "a17-form-6", "a17-form-5", "a17-form-4",
    "a17-form-3", "a17-form-2", "a17-shadow-1")
KNOWN_POLICY_VERSIONS: tuple[str, ...] = (POLICY_VERSION, *LEGACY_POLICY_VERSIONS)

# —— 分层（回答「进哪一层」，不回答「是什么/归哪」）——
LAYER_CORE = "core"
LAYER_ASSET = "asset"
LAYER_REVIEW = "review"
LAYER_EXCLUDED = "excluded"
LAYERS: tuple[str, ...] = (LAYER_CORE, LAYER_ASSET, LAYER_REVIEW, LAYER_EXCLUDED)

# —— 三态（hold 是 A17 新增的正式弃权态）——
STATUS_KEEP = "keep"
STATUS_HOLD = "hold"
STATUS_DROP = "drop"
STATUSES: tuple[str, ...] = (STATUS_KEEP, STATUS_HOLD, STATUS_DROP)

# —— 细化原因码（一条可多码，取代「规则:推销+无知识信号：好物推荐」粗文案）——
R_NO_EVIDENCE = "NO_EVIDENCE"                          # 未转录 / 仅标题 / 无画面文字
R_LEGACY_DROP_PRE_EVIDENCE = "LEGACY_DROP_PRE_EVIDENCE"  # 历史在无证据阶段被判死
R_PROMO_HARD = "PROMO_HARD"                          # 明确交易动作（下单/链接/领券）
R_PROMO_SOFT = "PROMO_SOFT"                          # 泛推销词（好物/平替/种草）
R_KNOWLEDGE_METHOD = "KNOWLEDGE_METHOD"              # 选购方法论/对比/参数/避坑
R_NO_KNOWLEDGE_SIGNAL = "NO_KNOWLEDGE_SIGNAL"
R_EVIDENCE_PENDING = "EVIDENCE_PENDING"              # 证据还在路上（关键帧未抽）
R_LEGACY_DROP_RESCUED = "LEGACY_DROP_RESCUED"        # 历史判死，新口径按证据放行
R_GAME_PLAY_GUIDE = "GAME_PLAY_GUIDE"                # 讲怎么玩（既定排除口径）
R_DISPLAY_ONLY = "DISPLAY_ONLY"                      # 纯展示型穿搭/壁纸/图包
R_AUDIO_ONLY = "AUDIO_ONLY"                          # 纯听觉音乐
R_PERFORMANCE_DEMO = "PERFORMANCE_DEMO"              # 弹奏演示类（a17-form-6 拍板进主卷）
R_REFUSAL_ABSTAIN = "REFUSAL_ABSTAIN"                # 模型拒答 → 弃权
R_LLM_UNAVAILABLE = "LLM_UNAVAILABLE"                # 模型无输出/异常 → 弃权
R_UNSCORED = "UNSCORED"                              # keep_score=-1 未评
R_UNEXPLAINED_LEGACY_DROP = "UNEXPLAINED_LEGACY_DROP"  # 历史 drop 但新口径无排除依据
R_LLM_LOW_VALUE = "LLM_LOW_VALUE"                    # 模型判过低价值（有真实评分依据）
R_HUMAN_DECIDED = "HUMAN_DECIDED"                    # 人工裁定生效（覆盖算法结果）
R_HUMAN_EXCLUDED = "HUMAN_EXCLUDED"                  # 人工明确排除（面板丢弃）
R_KNOWLEDGE_PRESENT = "KNOWLEDGE_PRESENT"
REASON_CODES: tuple[str, ...] = (
    R_NO_EVIDENCE, R_LEGACY_DROP_PRE_EVIDENCE, R_PROMO_HARD, R_PROMO_SOFT,
    R_KNOWLEDGE_METHOD, R_NO_KNOWLEDGE_SIGNAL, R_EVIDENCE_PENDING,
    R_LEGACY_DROP_RESCUED, R_GAME_PLAY_GUIDE,
    R_DISPLAY_ONLY, R_AUDIO_ONLY, R_REFUSAL_ABSTAIN, R_LLM_UNAVAILABLE,
    R_UNSCORED, R_UNEXPLAINED_LEGACY_DROP, R_KNOWLEDGE_PRESENT,
    R_HUMAN_DECIDED, R_HUMAN_EXCLUDED, R_LLM_LOW_VALUE, R_PERFORMANCE_DEMO,
)

# R42 方案 C：显式分层命名。这两个是「决策层原始字宽筛」阈值——
# 只看原始字符数、不过滤幻觉，用于价值判定的第一道粗筛。
# 卷层的 40/20 是「证据层有效字严判」（core.evidence.MIN_SPEECH_CHARS /
# MIN_OCR_EVIDENCE），剔幻觉后判「有没有可核验正文」。
# 两层用途不同、故意不相等，不是待修的口径分叉（Q130 已按此登记）。
RAW_MIN_BODY_CHARS = 200
RAW_MIN_OCR_CHARS = 100

# 素材层（**不进卷**）只收「有图可看但读不出文字」的条目。图片类判断用这个
# 阈值：画面文字有效字达到 200 就不再算纯展示。实测（2026-12-08）壁纸/头像/
# 诗句类 ≤134，PPT 模板/述职稿/和弦走向/潮汐表等知识图文 ≥210，空当 76 字。
# 视频不用这个阈值——它的 ocr_text 是模型对关键帧的描述，长度虚高，见
# ``_has_displayable_text``。
DISPLAY_ONLY_MIN_OCR_CHARS = 200

# 知识信号：正文/画面里出现即说明「有可被消化成文字的知识」。
# 与 shopping_filter.KNOWLEDGE_SIGNALS 同口径并扩到教程/参数类词，
# 用于把「好物推荐但正文讲怎么选」从纯推销里救出来（P4）。
KNOWLEDGE_WORDS = (
    "教程", "教学", "测评", "实测", "评测", "对比", "避坑", "怎么", "如何",
    "为什么", "原理", "设置", "配置", "参数", "攻略", "讲解", "拆解", "盘点",
    "方法", "步骤", "区别", "选购", "选择", "调整", "调校", "阈值", "技巧",
    # 【a17-form-4 2026-12-08】原表只有 26 个通用教学词，认不出**领域名词**：
    # 实测「混音插件分享：Waves Vocal Rider」口播 0、画面文字 354 字（插件界面
    # 参数就在画面里），却因为表里没有「插件」判成无知识信号 → 掉进素材层。
    # 这批条目此前靠「摘要里写了插件二字」才进主卷，正是摘要自证的来源。
    # 补领域词后，同一批条目由真实证据支撑，不再依赖摘要。
    # **只加具体名词**，不加「安装 / 压缩 / 均衡 / 谱」这类泛词——
    # 它们会命中「安装教程已排除」之外的日常句子（营养均衡、离谱、压缩包）。
    "插件", "驱动", "接口", "协议", "脚本", "部署", "命令行", "快捷键",
    "分辨率", "帧率", "采样率", "音色", "和弦", "预算", "改造", "改装",
    "调试", "接线", "算法", "架构", "编译", "依赖", "缓存", "像素",
    "渲染", "调色", "曝光", "构图", "剪辑", "转场", "字幕", "混音",
    "母带", "混响", "推弦", "揉弦", "指法", "手型", "光追", "超频",
    "刷机", "固件",
)
# 形态词只用于「无文字知识但有媒体」时判 asset，必须先排除教学词——
# 台账教训：标题带「好听」被误抓的有相当部分是吉他教学/和弦（seq 1303 同款）。
DISPLAY_WORDS = (
    "穿搭", "ootd", "搭配分享", "今日穿搭", "壁纸", "图包", "头像", "美图",
    "街拍", "look", "封面", "写真",
)
AUDIO_WORDS = ("歌单", "现场版", "单曲循环", "纯音乐", "bgm", "听歌", "循环播放")
TEACH_WORDS = ("教程", "教学", "怎么", "如何", "设置", "参数", "测评", "对比",
               "避坑", "讲解", "原理", "配置", "和弦", "吉他谱", "指弹")
# 「讲怎么调好」的技术锚点。项目铁律：游戏内容讲「怎么玩」排除、
# 讲「怎么调好」保留。不能用泛化的「怎么/攻略」当知识信号——
# 「阵容怎么搭配」是玩法，不是可迁移的设置知识。
TUNING_WORDS = (
    "设置", "配置", "参数", "调校", "优化", "帧率", "画质", "阈值", "均衡",
    "插件", "驱动", "分辨率", "采样率", "混音", "降噪", "超频", "校准",
)
# 生产 quality_filter.game_rule_reason 落库的游戏理由前缀。Shadow 复盘时
# 这是最可信的游戏信号（生产已经过 in_game_scope 门控），直接沿用。
LEGACY_GAME_MARKERS = (
    "规则:游戏", "游戏内容", "游戏领域内容", "游戏实况", "游戏推荐",
)

# ---------------------------------------------------------------------------
# 用户主动导入豁免（2026-12-18 修 P9 弃权层真缺陷）
# ---------------------------------------------------------------------------
#
# 背景：`scripts/ingest_generic.py` 与 `scripts/bilibili_import.py` 导入时
# 直接写 `keep_status='keep', keep_score=10, keep_reason='用户主动导入，
# 跳过抖音价值过滤'`——**导入侧本来就跳过了抖音价值过滤**。
# 但判定链（`_decide`）读的是同一个 `keep_reason`，却没有对应的豁免分支，
# 于是这些条目又被 `classify_reason()` 的软推销词重新判掉。
#
# 实测后果（2026-12-18 现场核查生产库）：
#   全库 PROMO_SOFT 92 条，其中 **76 条是误判**（keep_reason=用户主动导入），
#   真·抖音带货条目只有 16 条。误判词分布：团购 53 / 折扣 9 / 特价 8 /
#   秒杀 3 / 扣1 2 / 私信我 1。
#
# 根因：这些词出现在**公司内部促销费用核销单**里（「活动买赠/团购费用/
# 折扣核销/特价促销」），是业务术语，不是带货话术。
# 被误伤最重的是用户自己的业务数据：大连办事处考核细则、稽查费用明细、
# 活动执行分配、经销商出库清单、销售进度表、终端评分标准——共 75 条 WPS，
# 全部停在弃权层（不进主卷 = 检索不到）。
#
# 修法：判定链认下导入侧已写的这条豁免——`keep_reason` 含本标记时，
# **推销门整体跳过**（硬推销也跳：用户自己导入的东西，没有"该不该进卷"
# 的疑问），直接按证据与知识信号定层。
#
# 为什么用 keep_reason 文本而不是 source 前缀：两者在全库 1711 条上
# **完全等价**（A∩B=1711、A\B=0、B\A=0），但 keep_reason 是导入侧显式
# 写下的**意图**，语义更准，且与 `LEGACY_GAME_MARKERS` 的既有做法一致
# （同一字段、同一文本匹配范式）。
#
# 写入方只有两处（ingest_generic / bilibili_import），都在导入时写同一个
# 字面量；本常量是判定侧唯一的读取点。
USER_IMPORT_MARKER = "用户主动导入"


def is_user_imported(keep_reason: str) -> bool:
    """这条是不是用户自己导入的（导入侧已声明跳过抖音价值过滤）。

    与导入侧写入的 ``keep_reason`` 字面量对齐——**唯一来源**是
    ``core.decision_policy.USER_IMPORT_MARKER``，导入脚本引用它。
    """
    return USER_IMPORT_MARKER in (keep_reason or "")


@dataclass(frozen=True)
class Decision:
    """一条 Shadow 判定。不可变，便于自检与复核对照。"""

    layer: str
    status: str
    reason_codes: tuple[str, ...]
    policy_version: str = POLICY_VERSION
    form: str = ""       # 六形态（core.forms.FORMS）；旧口径为空
    pending: bool = False  # 证据还在路上：不得落任何终态判定

    def codes_json(self) -> str:
        return json.dumps(list(self.reason_codes), ensure_ascii=False)

    def as_fields(self) -> dict[str, str]:
        """写进 items v12 新增列的字段（绝不返回任何生产字段）。"""
        return {
            "decision_layer": self.layer,
            "decision_status": self.status,
            "reason_codes": self.codes_json(),
            "policy_version": self.policy_version,
        }

    def writable_fields(self) -> dict[str, str]:
        """实际该落库的列。

        ``pending`` 的条目只落 ``reason_codes``（让人在面板上看得见「证据在补」），
        **不落 layer / status / policy_version**——policy_version 一旦写上，
        ``shadow_decision --only-unmarked`` 就不会再选中它，证据到货也不会重判，
        这正是把 535 条 V_FRAME 钉死在待复核的机制。
        """
        if self.pending:
            return {"reason_codes": self.codes_json()}
        return self.as_fields()


def _get(row: Any, key: str, default: Any = "") -> Any:
    """同时兼容 dict 与 sqlite3.Row（Row 没有 .get）。"""
    getter = getattr(row, "get", None)
    if getter is not None:
        return getter(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _has_knowledge_signal(*texts: str) -> bool:
    blob = " ".join(t or "" for t in texts).lower()
    return any(word in blob for word in KNOWLEDGE_WORDS)


def _has_displayable_text(form_aware: bool, speech_chars: int,
                          ocr_chars: int, is_image: bool) -> bool:
    """条目里到底有没有「能读的文字」。素材层（不进卷）只该收真没有的。

    实测分界（2026-12-08，657 条候选素材层）：

    * **视频看口播，不看 OCR**：``ocr_text`` 是「``[关键帧]`` 画面：…／文字：…」
      的模型描述，长度虚高（562/657 条如此），拿它当画面文字会把纯展示视频
      全判成"有证据"。口播有效字 ≥ ``MIN_SPEECH_CHARS`` 就是有文字知识，
      哪怕一个关键词都没命中。
    * **图片看 OCR**：``ocr_text`` 是真实画面文字。壁纸/头像/诗句类
      ≤134 有效字；知识图文（PPT 模板、述职稿、和弦走向、潮汐表）≥210；
      中间有 76 字空当，取 200 分得开。

    非候选口径一律返回 False —— 生产口径的资产分层行为保持不变。
    """
    if not form_aware:
        return False
    if speech_chars >= MIN_SPEECH_CHARS:
        return True
    return is_image and ocr_chars >= DISPLAY_ONLY_MIN_OCR_CHARS


def _display_or_audio(title: str) -> bool:
    low = (title or "").lower()
    if any(word in low for word in TEACH_WORDS):
        return False
    return any(word in low for word in DISPLAY_WORDS + AUDIO_WORDS)


def _has_tuning_signal(*texts: str) -> bool:
    blob = " ".join(t or "" for t in texts).lower()
    return any(word in blob for word in TUNING_WORDS)


def _game_signal(title: str, body: str, legacy_reason: str) -> str:
    """游戏玩法信号，带生产同款门控。

    不能直接调 ``game_content_reason``：它对无游戏词的标题也会兜底返回
    「游戏领域内容，无硬件/技术锚点」（实测「今日穿搭」「某条内容」都命中）。
    生产 ``quality_filter.game_rule_reason`` 先用 ``in_game_scope`` 门控
    （游戏须为首选领域）才调用它。Shadow 不重算分类（分类唯一入口是
    plan_structure），改用三个等价且不依赖分类器的门控：
      ① 生产已落库的游戏理由（最可信，直接沿用）
      ② strategy_game_reason 的专有词共现
      ③ matched_works 命中具体作品名后才允许 game_content_reason 兜底

    【2026-12-11 R72 收紧 ③】作品名命中还要分「在哪命中」：
    标题命中（作者自己给的题目）才允许无玩法词兜底；**仅正文命中**时必须
    同时有玩法词（s["game"] > 0）才兜底。理由：正文是 ASR/OCR 产物，
    幻觉伪词、歌词、外文词表都可能撞上作品名——Sprinter 吉他教学被转录
    伪词「Cod」撞上 COD 排除出卷（a17-form-7 实锤），Gemma 手机部署教程
    被伪词流连带误判，同批还有 1 条吉他指板教学。标题命中没有这个问题
    （作者写「cod19」就是讲使命召唤）。
    """
    if any(marker in legacy_reason for marker in LEGACY_GAME_MARKERS):
        return legacy_reason
    strategy = strategy_game_reason(title, body=body)
    if strategy:
        return strategy
    if matched_works(title):
        return game_content_reason(title, body=body)
    if matched_works(body):
        s = score(title, body=body)
        if s["game"] > 0:
            return game_content_reason(title, body=body)
    return ""


def stratum_of(decision: Decision, legacy_keep_status: str) -> str:
    """分层选样的层名。

    必须带上 ``legacy_`` 前缀：**选样要含被排除样本**（现 keep_status='drop'），
    否则复核永远看不见误杀（业界回流闭环的第一条）。
    """
    return f"{decision.layer}/{decision.status}/legacy_{legacy_keep_status or 'none'}"


def validate_decision(decision: Decision) -> bool:
    """自检用的形状校验：层/态合法、原因码非空且已知、版本已知。"""
    return (
        decision.layer in LAYERS
        and decision.status in STATUSES
        and bool(decision.reason_codes)
        and all(code in REASON_CODES for code in decision.reason_codes)
        and decision.policy_version in KNOWN_POLICY_VERSIONS
    )


def _decide(row: Any, *, form_aware: bool, display_gate: bool = True) -> Decision:
    """判定主链。``form_aware`` 只切换「证据算不算到了」这一个判断。

    ``True``  = 现行生产口径（a17-form-10，六形态 + 有效字 40/20，与卷层同源）。
    ``False`` = 历史口径 a17-shadow-1（原始字宽筛 200/100）。**已不是生产口径**，
    只保留给回滚与历史对照；任何「用 False 才代表生产」的旧注释都作废。

    两条口径共用后面的规则链（游戏/推销/知识信号/分数），避免复制出第二套
    规则——这个项目已经因为「同一条内容两个结论」踩过五次。
    """
    title = str(_get(row, "title") or "")
    ocr = str(_get(row, "ocr_text") or "")
    transcript = str(_get(row, "transcript_text") or "")
    summary = str(_get(row, "summary") or "")
    # 【a17-form-4 2026-12-08】判定用的「正文」**只读原始证据**，不含摘要。
    # 摘要也是模型生成的二手内容，把它当证据就是自证循环：模型先写「这讲了
    # 插件参数」，判定再读到「插件/参数」两个词，于是结论成立——而真正可核验
    # 的证据可能一个字都没有。实测 115 条仅摘要含知识词（其中 core 49 条）。
    # 这与 faith 那条铁律「摘要不能自证」本来是一回事，此处补齐。
    # 代价已实测（补领域词后）：core 2486→2484、review 149→141、excluded 151→154，
    # 3 条新排除逐条核过都是游戏内容/硬推销，不是误杀。
    body = transcript.strip()
    # 历史口径（form_aware=False）必须逐条保持原样，否则「回滚」回不到旧结论。
    # 它当年确实把摘要算进正文，这里只是把两条口径的输入分开，不改历史行为。
    body_all = (transcript + "\n" + summary).strip()
    legacy = str(_get(row, "keep_status") or "")
    legacy_reason = str(_get(row, "keep_reason") or "")
    media_kind = str(_get(row, "media_kind") or "")
    has_media = bool(
        str(_get(row, "image_urls") or "").strip()
        or str(_get(row, "cover_url") or "").strip()
        or media_kind == "image"
    )
    try:
        score = int(_get(row, "keep_score", -1))
    except (TypeError, ValueError):
        score = -1

    if form_aware:
        form = form_from_row(row)
        evidence_ok = form.has_text
        pending = form.pending
        form_name = form.name
        policy = POLICY_VERSION_FORM
        # 纯展示的判据必须看真实文字量，不能只看关键词是否命中
        # （关键词表只有 30 个词，见 DISPLAY_ONLY_MIN_OCR_CHARS 注释）。
        speech_chars = form.speech_chars
        ocr_chars = form.ocr_chars
        is_image = form.name.startswith("IMG")
    else:
        speech_chars = 0
        ocr_chars = 0
        is_image = False
        # 决策层原始字宽筛：只看原始字符数，**含摘要**（历史口径，保持不动）。
        evidence_ok = (
            len(body_all) >= RAW_MIN_BODY_CHARS
            or len(ocr.strip()) >= RAW_MIN_OCR_CHARS
        )
        pending = False
        form_name = ""
        policy = POLICY_VERSION

    def mk(layer: str, status: str, codes: tuple[str, ...],
           pend: bool = False) -> Decision:
        # 「历史被判死、但新口径按证据与规则照样保留」要留审计痕：否则那些
        # 人工拍板进主卷的条目，重跑后没人能解释为什么还在。
        if form_aware and status == STATUS_KEEP and legacy == "drop":
            codes = tuple(codes) + (R_LEGACY_DROP_RESCUED,)
        return Decision(layer, status, codes, policy, form_name, pend)

    # 规则层重跑（零成本、纯字符串）。与生产唯一差别：**把正文和画面文字
    # 一起送进去**，而不是只给 title —— 这正是「判得太早」的修法。
    # 现口径用 body（只读原始证据）；历史分支用 body_all（含摘要），保持旧结论
    # 可复现——两条口径输入不同是**有意**的，不是漏改。
    src = body if form_aware else body_all
    promo = classify_reason(title, (src + " " + ocr)[:800])
    # 画面文字也要进游戏门控：图文游戏条目的作品名可能只在 OCR 里
    # （生产 quality_filter.game_rule_reason 对 image 形态正是用 ocr 当 body）。
    game = _game_signal(title, src + " " + ocr, legacy_reason)
    knowledge = _has_knowledge_signal(src, ocr)
    tuning = _has_tuning_signal(src, ocr)

    # 用户主动导入豁免（2026-12-18）：导入侧已声明「跳过抖音价值过滤」，
    # 判定链必须认下同一条声明，否则同一批内容被打两遍——
    # 实测 76 条用户自己的业务数据（大连办事处考核/稽查费用/活动执行/
    # 经销商出库等）因「团购/折扣/特价/秒杀」这些**核销单里的业务术语**
    # 被判 PROMO_SOFT 而停在弃权层（不进主卷 = 检索不到）。
    # 豁免只跳推销门，**证据门与游戏门照旧**：没证据的照样弃权，
    # 游戏玩法照样排除。
    _user_imported = is_user_imported(legacy_reason)
    if _user_imported:
        promo = ""

    # ⓪ 弹奏演示类拍板（a17-form-6，2026-12-11）：乐器弹奏/演示视频进主卷
    #    主列表，无论有没有可核验正文——知识在手上不在嘴上，这正是用户收藏
    #    这批内容的目的。不碰证据口径：无可核验正文的进主卷后由卷层降级
    #    渲染（标题+口播原文+标签清单+⚑），不编摘要。排在证据分支之前才能
    #    同时接住 ①（无证据）和 ④（有证据无知识信号）两条 asset 出口。
    #    游戏玩法排除照旧生效（《吉他英雄》类攻略不因词面误进主卷）；
    #    「明确交易信号」硬推销同样照旧（卖琴卖课的带货视频不因标题带
    #    吉他绕过排除）——泛推销软词不拦，拍板优先。
    #    伴奏/歌单/说唱盘点不在词表，维持素材层——词面单源
    #    core/performance_demo.PLAY_WORDS，审计痕记录命中词。
    _perf_hit = (media_kind == "video"
                 and performance_demo_reason(title)
                 and not game
                 and not (promo and promo.startswith("明确交易信号")))
    if _perf_hit:
        return mk(LAYER_CORE, STATUS_KEEP, (R_PERFORMANCE_DEMO,))

    # ① 证据不足：绝不判 drop。有媒体且是纯展示/纯听觉形态 → 素材层
    #    （A17 第 2 步「进素材层而非消失」）；否则正式弃权待复核。
    if not evidence_ok:
        # display_gate=False：去掉「标题必须带展示词」这道前置条件。
        # 判据的主语是「读不出字」，不是「标题像不像壁纸」。实测去掉后
        # 285 条本该进素材层的条目不必绕道弃权卷——它们本就没有可核验正文，
        # 进弃权卷只是让空壳占住人工复核的名额。
        if (has_media and (not display_gate or _display_or_audio(title))
                and not promo and not game
                and not _has_displayable_text(form_aware, speech_chars,
                                              ocr_chars, is_image)):
            return mk(LAYER_ASSET, STATUS_KEEP, (R_DISPLAY_ONLY,))
        # 证据还在路上（关键帧未抽）：只留痕，不判死。
        # 该结论**不落 layer/version**，证据到货后会被重新判一次。
        if pending:
            return mk(LAYER_REVIEW, STATUS_HOLD, (R_EVIDENCE_PENDING,), True)
        codes = [R_NO_EVIDENCE]
        if legacy == "drop":
            codes.append(R_LEGACY_DROP_PRE_EVIDENCE)
        return mk(LAYER_REVIEW, STATUS_HOLD, tuple(codes))

    # ② 模型没真正下判断（拒答 / 异常 / 未评分）→ 弃权，不按分数硬丢。
    #    对应 A17 病灶②「缺弃权态」：274 条未评、拒答 0 分都不该被当低分杀掉。
    if "模型未作判断" in legacy_reason or "无法判断" in legacy_reason:
        return mk(LAYER_REVIEW, STATUS_HOLD, (R_REFUSAL_ABSTAIN,))
    if "LLM异常" in legacy_reason or "LLM 无有效输出" in legacy_reason:
        return mk(LAYER_REVIEW, STATUS_HOLD, (R_LLM_UNAVAILABLE,))
    if score == -1:
        return mk(LAYER_REVIEW, STATUS_HOLD, (R_UNSCORED,))

    # ③ 规则只打标/降层：有证据后才终审。
    #    游戏玩法沿用既定「讲怎么玩排除」口径（台账 225 条非误杀）；
    #    但正文出现调校/参数等技术锚点时按「讲怎么调好」保留，不排除。
    if game and not tuning:
        return mk(LAYER_EXCLUDED, STATUS_DROP, (R_GAME_PLAY_GUIDE,))
    if promo:
        if promo.startswith("明确交易信号") and not knowledge:
            return mk(LAYER_EXCLUDED, STATUS_DROP,
                      (R_PROMO_HARD, R_NO_KNOWLEDGE_SIGNAL))
        if knowledge:
            # P4：选购方法论/对比/参数/避坑明确保留，进正式卷。
            return mk(LAYER_CORE, STATUS_KEEP, (R_KNOWLEDGE_METHOD,))
        return mk(LAYER_REVIEW, STATUS_HOLD,
                  (R_PROMO_SOFT, R_NO_KNOWLEDGE_SIGNAL))

    # ④ 有证据、无排除信号、但也没有文字知识 → 素材层，不硬造空壳。
    #    **必须排在「历史 drop」前面**：纯展示类（穿搭/壁纸/桌搭）一旦被关键帧
    #    OCR 补上画面文字，就有了"证据"，若先判历史 drop 就会被拽进弃权卷——
    #    实测 64 条。它们的归属由形态决定，不该由历史结论决定。
    #
    #    2026-12-08 再修：`not knowledge` **不等于**「纯展示」。关键词表只有
    #    30 个词，实测漏掉 154 条有真实口播（有效字 ≥40）和 25 条成块图文
    #    （画面文字 ≥200 字，如 PPT 模板/述职稿/和弦走向/潮汐表）——它们全被
    #    判成素材层，而**素材层不进卷**，等于静默消失。素材层的定义是「有图
    #    可看但读不出文字」，所以必须用真实文字量兜底，不能只看关键词。
    #    只在 `form_aware=True` 生效。`False` 是 a17-shadow-1 的历史分支，
    #    已不是生产口径（2026-12-08 转正），只为回滚保留。
    #
    #    【2026-12-18 R241 踩坑记录】曾试把 `not knowledge` 从必要条件里去掉
    #    （改成 `not knowledge or not _has_displayable_text(...)`），想救那 3 条
    #    误入弃权层的说唱/歌单条目——**dry-run 直接打出 192 条 core/keep →
    #    asset/keep**：图文类条目（图片 OCR 有效字 40~199 的「空当区」）本来靠
    #    `not knowledge` 这个必要条件留在主卷，一旦去掉就整批掉进素材层
    #    （素材层不进主卷 = 静默消失，正是 12-08 修过的坑，反向重犯）。
    #    结论：**关键词命中与否不能用来判素材层**；出口条件必须窄。
    #
    #    【2026-12-18 R241 再踩一次】试过把「读不出足够文字」提到关键词之上
    #    （`not knowledge or not _has_displayable_text(...)`）→ 192 条掉出主卷；
    #    收窄到只对**视频**放宽（`_video_display`）→ 仍有 49 条 core/keep →
    #    asset/keep。两次都伤主卷，说明「口播不足」不能当素材层的判据：
    #    真正能区分的是**模型有没有判低价值**（见 ⑤ 的 R241 补）。
    if not knowledge and has_media and not _has_displayable_text(
            form_aware, speech_chars, ocr_chars, is_image):
        return mk(LAYER_ASSET, STATUS_KEEP, (R_DISPLAY_ONLY,))

    # ⑤ 历史被判死、但规则找不到排除依据 → 弃权待复核。
    #    这里必须分清「模型给过分数」和「从没评过」：
    #      * `keep_score>=0`：模型真的判过低价值（12-08 补跑 207 条里 112 条
    #        被判成带货/娱乐/低价值），尊重它，但**不直接 excluded**——这批正是
    #        用户留着要人工裁定的 C 类池，直接排除等于替他做了决定。
    #      * `keep_score=-1`：② 已经拦下（UNSCORED），不会走到这里。
    #    旧口径把两种情况都写成 `UNEXPLAINED_LEGACY_DROP`（「无排除依据」），
    #    与被模型明确否掉的事实不符，复核时看不出该不该救。
    if legacy == "drop":
        # 【2026-12-18 R241 补】模型判低价值 + **读不出足够文字** + 有媒体
        # → 素材层，而不是弃权待裁定。
        # 起因：这 3 条说唱/歌单条目（说唱混音演示 / King Von 歌单 /
        # 40 分钟歌单）随 R241 的 OCR 解析修复有了 20~123 字画面文字，
        # 于是不再走 ① 的「证据不足 → 素材层」出口，落到 ⑤ 被判弃权——
        # **证据变多反而让条目从素材层掉进弃权层**：既白占人工复核名额
        # （队列 +3），又把「有图可看但读不出文字」的展示类挪了层。
        # 判据用「模型判低价值」而不是「口播不足」：前者是**价值判断**
        # （这批内容本来就没知识价值，放弃权层只是让人白看），后者会误伤
        # 49 条「口播少但确有知识」的条目（两次 dry-run 实测，见上）。
        if has_media and not _has_displayable_text(form_aware, speech_chars,
                                                    ocr_chars, is_image):
            return mk(LAYER_ASSET, STATUS_KEEP, (R_DISPLAY_ONLY,))
        return mk(LAYER_REVIEW, STATUS_HOLD, (R_LLM_LOW_VALUE,))

    # ⑥ 其余：有可消化知识 → 正式卷。
    return mk(LAYER_CORE, STATUS_KEEP, (R_KNOWLEDGE_PRESENT,))


def decide(row: Any) -> Decision:
    """生产口径（a17-form-10）：六形态 + 严格证据 + 不做展示词前置门。

    基线是 2026-12-08 用户拍板 A+B 转正的 a17-form-3，与上一版
    ``a17-form-2`` 的两处差别（后续 form-9/10 修正见模块头注释）：

      A. 证据只认「画面上的字」（``core.evidence.ocr_evidence_chars`` 接
         ``core.keyframe_text.onscreen_only``）。``[关键帧]「画面」：一位演奏者
         在弹吉他`` 是**模型写的叙述**，不是画面文字，不再计入证据。
      B. 删除「标题必须带展示词才准进素材层」的前置门。判据的主语是
         「读不出字」，不是「标题像不像壁纸」——后者让 285 条空壳绕道弃权卷，
         白占人工复核名额。

    这两处必须同批上：只做 A 会把 207 条弃权推到 404（空壳掉出证据后又撞上
    展示词门），同批做 B 反而降到 140。已有实测矩阵见
    ``output/p0-impact-20261208.md``。

    row 需要的键（缺失按空处理）：title / ocr_text / transcript_text /
    polished / summary / keep_status / keep_score / keep_reason /
    media_kind / keyframe_status / image_urls / cover_url / bucket。
    """
    return _decide(row, form_aware=True, display_gate=False)


def decide_form(row: Any, *, display_gate: bool = False) -> Decision:
    """显式指定展示词门的入口，主要给 ``decision_diff`` 做变体对照。

    生产链路统一走 ``decide()``（等价于 ``display_gate=False``）。保留本函数
    是为了 dry-run 能复现 ``display_gate=True`` 的旧行为，做前后对比；**不要**
    在守护链路里用它。

    Args:
        display_gate: ``True`` 恢复「标题带展示词才进素材层」的旧门（a17-form-2
            行为），仅用于对照，不是生产口径。
    """
    return _decide(row, form_aware=True, display_gate=display_gate)
