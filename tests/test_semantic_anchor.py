"""语义锚点回归测试：钉死 2026-12-07 用户举的三个真实案例。

这些不是构造的玩具样例，全部来自 config/state/catalog.sqlite3 的真实标题
与正文（见 output/self-audit-20261207.md §0）。任何一条挂了，说明又退化回
「盯数字、不看语义主体」或「把写法差异推给人复核」。
"""

from core.semantic_anchor import (
    build_item_prompt,
    extract_anchors,
    extract_hotwords,
    find_asr_name_errors,
    semantic_coverage,
)

TITLE_JIUSAN = (
    "九三大阅兵，让我们共同见证中国力量，续写新时代的和平篇章！"
    "#祖国强大 #原创视频 #阅兵 #93阅兵 #抗战胜利"
)
BODY_JIUSAN = (
    "对于每一位中华儿女而言，9 月 3 号永远是心中最庄重的期待。"
    "天安门广场将再一次以一场盛大的阅兵向历史和未来致敬。"
)

TITLE_WIN = (
    "可以养老的Windows版本，老爷机也能流畅运行"
    "#电脑 #Windows #软件 #Windows11 #Windows10 #Win11 #Win10"
)
BODY_WIN = "十隔一年半,Wen11洋老板终于来了。就是这个最近搞机圈的大热门Tany11版本。"

TITLE_GUITAR = (
    "73集：下集《最后一页》电吉他间奏教学视频。"
    "演奏用琴：法丽达5020天空蓝+Joyo Dc15s 音箱 #电吉他 #最后一页"
)
BODY_GUITAR = (
    "每日练一天十遍，今天我们练的是《最后一页》，示范加上一个视频。"
    "我们看到这首歌的第一小节，先是一个二弦十二品。"
)


def test_semantic_subject_is_quoted_title():
    """《最后一页》必须作为高置信锚点被抓到，而不是去比对 73/5020/15。"""
    anchors = extract_anchors(TITLE_GUITAR)
    assert any(a.text == "最后一页" and a.kind == "quoted" and a.confidence == "high"
               for a in anchors)
    assert not any(a.text in {"73", "7", "15", "12"} for a in anchors)


def test_jiusan_not_cross_word_split():
    """「九三|大阅兵」不得被切成数量词「三大」。"""
    assert not any(a.text == "三大" for a in extract_anchors(TITLE_JIUSAN))
    assert find_asr_name_errors(TITLE_JIUSAN, BODY_JIUSAN) == []


def test_guitar_body_covers_subject():
    """正文首句出现《最后一页》→ 标 covered，不报「正文缺失」。"""
    rep = semantic_coverage(TITLE_GUITAR, BODY_GUITAR)
    assert any(a.text == "最后一页" for a in rep["covered"])
    assert rep["suspect_asr"] == []
    assert rep["coverage_rate"] > 0


def test_windows11_real_asr_error_is_caught():
    """真错字 Windows11→Wen11 要抓到（旧字符法只报 10→11，属漏检）。"""
    hits = find_asr_name_errors(TITLE_WIN, BODY_WIN)
    assert any(a.lower().startswith("windows") and b.lower().startswith("wen")
               for a, b, _ in hits), hits


def test_cjk_homophone_is_caught():
    assert any(a == "指板逻辑" and b == "纸板逻辑" and basis == "中文同音"
               for a, b, basis in find_asr_name_errors(
                   "指板逻辑 #指板逻辑", "今天讲纸板逻辑，先找根音"))


def test_wording_differences_are_not_reported():
    """写法差异不得推给人复核（用户明确要求不再反复人工复核）。"""
    for title, body in [
        ("skills #skills", "创建专属 Skill，让 AI 按你的风格做视频"),
        ("sora2 #sora2", "sora 免费白嫖方法"),
        ("Voice-Pro #Voice-Pro", "voicepro 识别在这儿"),
        ("PPTX #PPTX", "生成原生可编辑 ppt"),
        ("LIVE #LIVE", "OFFICIAL LIKE VIDEO"),
        ("NAS+ #NAS+", "自定义听书源加 nas"),
    ]:
        assert find_asr_name_errors(title, body) == [], (title, body)


def test_item_prompt_is_short_and_never_feeds_back_stt():
    p = build_item_prompt(TITLE_GUITAR, base="以下是普通话口播视频的转写。")
    assert "最后一页" in p
    assert len(p) <= 180
    assert "二弦十二品" not in p       # 正文绝不能回灌进解码提示
    assert "Wen11" not in build_item_prompt(TITLE_WIN, base="以下是普通话口播视频的转写。")


def test_item_prompt_falls_back_when_no_anchor():
    base = "以下是普通话口播视频的转写。"
    assert build_item_prompt("", base=base) == base
    assert build_item_prompt("随便一条没有专名的日常内容", base=base) == base


def test_item_prompt_never_uses_imperatives():
    """initial_prompt 是「上文」，模型会续写。指令式实测会把转录崩掉
    （701→39 字）。这里钉死「不得再出现祈使句/括注」。"""
    p = build_item_prompt("OpenClaw+Agency Agents系统提示词模版！",
                          base="以下是普通话口播视频的转写。")
    assert "不要输出" not in p and "请保留" not in p and "【" not in p


def test_hotwords_plain_and_deduped():
    """hotwords 走 sot_prev 独立通道：空格分隔、不重复注入子串锚点。"""
    hot = extract_hotwords("OpenClaw+Agency Agents系统提示词模版！")
    assert hot
    parts = hot.split()
    assert len(parts) == len(set(parts))
    assert not any(a != b and a in b for a in parts for b in parts)
    assert "【" not in hot and "、" not in hot
    # 无锚点必须为空 → 调用方不传 hotwords，行为与旧版完全一致
    assert extract_hotwords("随便一条没有专名的日常分享") == ""
    assert extract_hotwords("") == ""
