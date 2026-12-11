"""R71/R72 机制缺口闭环的回归测试（a17-form-8，2026-12-11）。

R71：英文幻觉流探测（core/hallucination.py）
  - 「请保留原名」meta 模板（生产校准 21 处命中 0 误报）
  - 外文伪词流：外文 token 用中文顿号/逗号串接 run 数 ≥3 才标
    （校准：幻觉条 7~10 run，真名单 1~2 run）
R72：伪词撞游戏锚点（core/game_filter.py + core/decision_policy.py）
  - GAME_WORKS_RE 裸 cod 收紧（cod19/codm 保留、裸 cod/鳕鱼不中）
  - 作品名仅正文命中时须玩法词佐证才兜底排除
  - Sprinter 案回归：吉他教学被伪词 Cod 撞排除 → 翻案进主卷
"""
from __future__ import annotations

from core.hallucination import (
    FOREIGN_RUN_RE,
    SALAD_RUN_MIN,
    detect_text,
)
from core.game_filter import matched_works, score


# ---------------------------------------------------------------- R71

def test_meta_template_flagged():
    """「请保留原名」meta 幻觉模板 → suspect（生产 21 处命中 0 误报）。"""
    res = detect_text("朋友好今天我们做菜。请保留原名：内容可能涉及人工智能。接下来切菜")
    assert res.status == "suspect"
    assert any("请保留原名" in f for f in res.flags)


def test_meta_template_mid_text_clean_body_still_suspect():
    """幻觉句插在正常正文中间（洗车条实锤形态）也要标。"""
    res = detect_text(
        "酸性和中性的洗车液区别在于酸碱度。其中英文产品名请保留原名，例如，"
        "另外常用的还有碱性洗车液。"
    )
    assert res.status == "suspect"


def test_salad_stream_flagged():
    """外文伪词流 ≥3 run → suspect（Sprinter 案形态：run 之间隔着中文）。"""
    run = "CodeX、CubeX、Solo、CabinX、Global、Cardio、Combat、Campus"
    text = "请保留原名：例如１内容、" + "。中文正文分隔。" + run + (
        "，其中英文产品名是。内容例如、" + run)
    res = detect_text(text + "。再来一段。" + run)
    assert res.status == "suspect"
    assert any("外文伪词流" in f for f in res.flags)


def test_salad_single_run_not_flagged():
    """真名单 1 run 不标（校准样本：AI 工具盘点、说唱歌手名单）。"""
    res = detect_text(
        "做AI项目最常用的工具有 Chat、GPT、DeepSeek、Gemini、Grok，"
        "各有所长。今天讲它们的适用场景和定价。" * 3
    )
    salad_flags = [f for f in res.flags if "外文伪词流" in f]
    assert salad_flags == []


def test_salad_threshold_boundary():
    """run 数正好到阈值才标；阈值来自生产校准（幻觉 7~10、真名单 1~2）。

    注意：seg 允许 token 内含空格（「Miss Fizz、Michael Jackson」形态），
    所以空格分隔的两组词表会合并成 1 个 run——真名单的多个 run 是被
    中文正文隔开的（说唱名单实锤形态），按真实形态构造。
    """
    assert SALAD_RUN_MIN == 3
    run = "Drum、Drop、Drag、Draw、Dropping、Dram"
    # 2 run（说唱名单实锤形态）不标
    two = run + "。都是说唱歌手。" + run
    assert len(FOREIGN_RUN_RE.findall(two)) == 2
    res = detect_text("名单：" + two + "。")
    assert [f for f in res.flags if "外文伪词流" in f] == []
    # 3 run（过了阈值）标
    res = detect_text(("指板音名：" + run + "。记住这些音名位置。") * 3)
    assert any("外文伪词流" in f for f in res.flags)


def test_english_lyrics_not_flagged():
    """真实英文歌词（空格分隔、句法完整）不触发伪词流规则。"""
    res = detect_text(
        "I need somebody to heal, somebody to know, somebody to have, "
        "somebody to hold. It's easy to fall." * 3
    )
    salad_flags = [f for f in res.flags if "外文伪词流" in f]
    assert salad_flags == []


# ---------------------------------------------------------------- R72

def test_bare_cod_not_a_work():
    """裸 cod（鳕鱼/幻觉伪词）不是作品名；cod19/codm 仍是。"""
    assert matched_works("Cast、Cod、Kick 伪词流") == []
    assert matched_works("清蒸鳕鱼 cod 做法") == []
    assert matched_works("cod19 新赛季玩法") == ["cod19"]
    assert matched_works("CODM 手枪配装") == ["CODM"]


def test_body_only_work_needs_gameplay_marker():
    """作品名仅在正文命中（标题没有）→ 必须有玩法词才兜底排除。

    Sprinter 案机制：标题纯吉他教学、正文幻觉伪词「Cod」→ 旧口径
    matched_works(title+body) 命中就允许 game_content_reason 兜底，排除出卷。
    """
    from core.decision_policy import _game_signal

    salad = "Drum、Drop、Cod、Drand、Dry、Drun、" * 8
    # 幻觉伪词撞名、零玩法词 → 不再兜底排除
    assert _game_signal("Sprinter - Dave, Central Cee吉他 #吉他初学者", salad, "") == ""
    # 正文命中作品名 + 有玩法词 → 仍排除（真游戏）
    assert _game_signal(
        "某条内容", " cod19 的配枪和压枪技巧 " * 10, "",
    ) != ""
    # 标题命中作品名 → 仍兜底（作者自己写的题目）
    assert _game_signal("cod19 新赛季指南", "随便一些正文", "") != ""


def test_sprinter_case_rescued_to_core():
    """端到端回归：Sprinter 吉他教学不再被伪词 Cod 排除，走弹奏规则进主卷。"""
    from core.decision_policy import (
        LAYER_CORE, R_PERFORMANCE_DEMO, STATUS_KEEP, decide,
    )

    salad = ("Drum、Drop、Drag、Draw、Dropping、Dram、Drafting、Cover、"
             "Decoder、Dream、Drama、Drom、Draft、Dorm、Dract、Drain、"
             "Drav、Dop、Drak、DRA、Dump、Rap、Doc、Drip、Cack、Claw、"
             "Cook、Cast、Cod、Kick、C、Caw、Cuc、Cack、") * 3
    d = decide(_row := dict(
        title="Sprinter - Dave, Central Cee吉他 #吉他初学者 #吉他谱 #和弦转换",
        ocr_text="[关键帧] 画面文字若干吉他和弦图",
        transcript_text=salad,
        summary="", keep_status="keep", keep_score=6, keep_reason="",
        transcript_status="ok", media_kind="video",
        image_urls="", cover_url="", bucket="",
    ))
    assert (d.layer, d.status) == (LAYER_CORE, STATUS_KEEP), d
    assert R_PERFORMANCE_DEMO in d.reason_codes


def test_real_game_still_excluded_after_cod_tighten():
    """cod 收紧后真游戏不进主卷。

    WorldWar3 条（生产 7148713572317580579）：正文裸 COD 提及不再被 works
    识别，旧 form-7 的排除路径（GAME_PLAY_GUIDE）消失；该条 legacy 理由是
    entertainment 低价值（score 2）→ 落 review/hold 弃权，**不进主卷**——
    结果方向安全（hold 不污染主卷，进待复核清单人工可见）。净漂移全库
    仅此 1 条，故断言只锁「不进 core/asset 主卷层」。
    """
    from core.decision_policy import decide

    d = decide(dict(
        title="多人联机游戏来了 缝合了COD和2042的WorldWar3 适合寝室开黑",
        ocr_text="", transcript_text="这游戏有着COD的动作、大战场FPS游剧," * 20,
        summary="", keep_status="drop", keep_score=2,
        keep_reason="entertainment: 标题仅为游戏宣传引流，缺乏具体玩法解析",
        transcript_status="ok", media_kind="video",
        image_urls="", cover_url="", bucket="",
    ))
    assert d.layer not in ("core", "asset"), (d.layer, d.status, d.reason_codes)


def test_score_cod_changes():
    """score() 的 works 命中随正则收紧同步变化。"""
    s = score("吉他教学", body="Cast、Cod、Kick 伪词流")
    assert s["works"] == []
    s2 = score("cod19 上分", body="codm 配枪")
    assert s2["works"] == ["cod19"] or "codm" in [w.lower() for w in s2["works"]]
