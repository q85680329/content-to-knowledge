"""关键判定的回归测试。

这些不是「测覆盖率」，是**测那些一旦改错就毁数据的判定**：
- 价值过滤的阈值与拒答识别（错 → 内容被误杀或误放）
- 游戏内容的排除（错 → 攻略混进知识库）
- 图形化 OCR 的识别（错 → 乱码灌进知识库）
- 失败三分类（错 → 坏数据无限重试 / 队列排不空）
- ima 排版规则（错 → 笔记里是一堆竖线或没有层次的行）
- 失败三分类的退避时长
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


# ---------------------------------------------------------------- Q65 价值过滤

def test_quality_threshold_applies_to_all_kinds():
    from quality_filter import decide

    assert decide(None, {"type": "knowledge", "score": 1, "reason": "低"})[0] == "drop"
    assert decide(None, {"type": "knowledge", "score": 8, "reason": "高"})[0] == "keep"
    assert decide(None, {"type": "low", "score": 2, "reason": "x"})[0] == "drop"


def test_quality_threshold_boundary():
    """阈值本身含等于：score == 阈值 保留。"""
    from quality_filter import decide

    assert decide(None, {"type": "knowledge", "score": 5, "reason": "刚好"})[0] == "keep"
    assert decide(None, {"type": "knowledge", "score": 4, "reason": "差一点"})[0] == "drop"


def test_quality_prompt_user_profile():
    """R323：价值画像锚定快消品销售，旧「AI/编程/音乐/数码爱好者」不得回潮。"""
    from quality_filter import PROMPT

    assert "快消品销售" in PROMPT
    assert "AI/编程/音乐/数码爱好者" not in PROMPT
    assert "宁可漏杀" not in PROMPT  # 原则在实现层（decide），不靠提示词


def test_quality_refusal_not_killed():
    """模型拒答时给的 0 分是「没判断」，不是「没价值」。"""
    from quality_filter import decide, is_refusal

    assert is_refusal("无法确定该内容的具体信息，需要更多上下文")
    assert is_refusal("does not provide enough information")
    assert not is_refusal("详细讲解了安装步骤")
    assert decide(None, {
        "type": "knowledge", "score": 0,
        "reason": "无法确定该内容的具体信息",
    })[0] == "keep"


def test_quality_no_output_keeps():
    """LLM 没输出时保留（宁可漏杀）。"""
    from quality_filter import decide

    assert decide(None, None)[0] == "keep"


# ---------------------------------------------------------------- 游戏内容

def test_strategy_game_detected_without_title_work_name():
    """标题里没有游戏名、游戏名只在 OCR/正文里，也要判成游戏内容。

    这就是「王者万象棋还是被收录了」那条漏网的成因。
    """
    from core.game_filter import strategy_game_reason

    title = "禁阵营别慌！5大阵营各5套强势阵容。每局开局随机禁一个阵营"
    body = "日落海、大河流域、三分之地、河洛、逐鹿，各给出5套强势阵容。棋子 阵容 开局 天赋 保底"
    reason = strategy_game_reason(title, [], body)
    assert reason, "应该判成游戏内容"
    assert "游戏内容" in reason


def test_strategy_game_no_false_positive_on_ai_video():
    """AI 视频教程里的「抽卡支出」不是游戏抽卡，不能误判。"""
    from core.game_filter import strategy_game_reason

    title = "用AI做电影级大师镜头，炸裂玩法大全 我总结了7个技巧"
    body = "总结 7 个 AI 制作电影镜头的玩法和技巧。可以用前后大幅变化的视角"
    assert strategy_game_reason(title, [], body) == ""


def test_game_filter_keeps_hardware_content():
    """讲硬件/驱动的必须保留。"""
    from core.game_filter import game_content_reason

    title = "N卡DLSS4.5终极设置教程来了 释放显卡性能"
    body = "显卡 DLSS 光追 显示器 驱动"
    assert game_content_reason(title, [], body) == ""


# ---------------------------------------------------------------- 图形化 OCR

def test_graphic_ocr_detected():
    """吉他谱被压成一列单字符时，要判成图形内容。"""
    from core.ocr_shape import detect_graphic_ocr

    text = "\n".join(["西湖水", "前奏超好听简单指弹", "Standard tuning",
                      "= 120", "制谱：ABCC吉他", "6", "8", "B", "6", "8",
                      "6", "8", "6", "9", "9", "8", "8", "H", "9", "-7",
                      "7—9-11", "8", "8"])
    shape = detect_graphic_ocr(text)
    assert shape.is_graphic, "应该判成图形内容"


def test_graphic_ocr_normal_text_kept():
    """普通段落不能误判成图形。"""
    from core.ocr_shape import detect_graphic_ocr

    text = "这是关于知识库搭建的一段普通文字，讲述如何用向量数据库做检索。"
    shape = detect_graphic_ocr(text)
    assert not shape.is_graphic


def test_graphic_ocr_mixed_segments():
    """混合：一段是文字、一段是图形。只有图形段被替换。"""
    from core.ocr_shape import render_ocr

    text = ("[关键帧] 1) 「画面」：一个清晰的界面截图。\n"
            "「文字」：某个工具的名称\n"
            "[关键帧] 2) 「画面」：谱面\n"
            "「文字」：\n- 6\n- 8\n- B\n- 6\n- 8\n- 6\n- 9\n- 9\n- 8\n- H")
    body, note = render_ocr(text, 2)
    assert note, "应该有提示"
    assert "某个工具的名称" in body, "文字段应保留"
    assert "图形" in body or "请看原图" in body


# ---------------------------------------------------------------- 失败三分类

def test_failure_classification():
    from core.failure_class import classify_failure

    assert classify_failure("取地址失败（风控限流或接口异常，可重试）") == "throttled"
    assert classify_failure("HTTPError: 429 Too Many Requests") == "throttled"
    assert classify_failure("下载失败（含补取重试，可重试）") == "transient"
    assert classify_failure("TimeoutError: timed out") == "transient"
    assert classify_failure("转录为 ASR 重复退化，摘要失去依据") == "terminal"
    assert classify_failure("视频文件不存在") == "terminal"


def test_terminal_failure_not_retried():
    """终态失败重试无意义——再试一万次还是这个结果。"""
    from core.failure_class import should_retry

    assert not should_retry("视频文件不存在", 0)
    assert should_retry("取地址失败（风控限流）", 0)
    assert not should_retry("取地址失败（风控限流）", 3)


def test_backoff_grows_for_throttle():
    from core.failure_class import backoff_seconds

    a = backoff_seconds("throttled", 1)
    b = backoff_seconds("throttled", 3)
    assert b > a, "限流退避应该指数增长"
    assert backoff_seconds("terminal", 1) == 0.0


# ---------------------------------------------------------------- 禁碰保护

def test_protected_folders_blocked():
    from core.ima_target import ProtectedFolderError, assert_not_protected

    for name in ("工作", "工作 / 图片素材", "图片素材", "个人证件与资料"):
        try:
            assert_not_protected(name)
            raise AssertionError(f"{name} 应该被拦住")
        except ProtectedFolderError:
            pass


def test_our_folders_allowed():
    from core.ima_target import assert_not_protected

    for name in ("抖音", "11 AI 与效率", "12 音乐与乐器", "08 工具清单"):
        assert_not_protected(name)


# ---------------------------------------------------------------- 排版规则

def test_md_helpers():
    from core.md_design import bullet_list, meta_table

    # 表格（ima 保留）
    rows = meta_table([("作者", "abc"), ("来源", "http://x")])
    # R45：空表头两列没字段名，读者要猜；加显式表头
    assert rows[0] == "| 字段 | 内容 |"
    assert any("作者" in r for r in rows)

    # 并列项逐行编号；数字+全角空格是纯文字，ima 保留（"- " 会被剥）
    items = bullet_list(["第一条", "第二条"])
    # R45：从压成一行改为逐行编号，消除「一堵墙」
    assert items[0] == "1　第一条" and items[2] == "2　第二条"


def test_entry_format_helpers():
    from core.entry_format import compact_questions, split_step_title

    assert split_step_title("第一步创意裂变：用 nanobanana 将一张图裂变") == (
        "创意裂变", "用 nanobanana 将一张图裂变")
    assert split_step_title("第三步利用 Remotion 进行视频包装")[1].startswith("利用 Remotion")
    q = compact_questions(["问题一？", "问题二？", "问题三？", "问题四？"])
    assert q.count("？") == 3, "最多取 3 个"


def test_step_extraction():
    from core.entry_format import extract_steps

    points = ["原 AI 配音缺乏情绪", "方法一：先做视频再配音", "方法二：先做配音再做视频"]
    steps = extract_steps(points)
    assert len(steps) == 2
    assert "先做视频再配音" in steps[0]


# ---------------------------------------------------------------- 关键帧人话化

def test_keyframe_humanize_two_formats():
    """关键帧 OCR 有两种格式，都要认。"""
    from core.entry_format import humanize_keyframes

    fmt_a = ("[关键帧] 1) 「画面」：界面截图\n"
             "「文字」：工具名\n"
             "[关键帧] 2) 「画面」：另一张\n"
             "「文字」：无")
    fmt_b = ("[关键帧] 画面：界面截图\n"
             "文字：工具名\n"
             "[关键帧] 画面：另一张\n"
             "文字：无")
    for text in (fmt_a, fmt_b):
        out = humanize_keyframes(text)
        assert "画面 1" in out
        assert "工具名" in out
        assert "画面 2" in out


def test_clean_body_strips_ima_unfriendly_marks():
    """粗体、列表符号、分隔线在 ima 里会被剥掉——正文里不该有。"""
    from core.entry_format import clean_body

    out = clean_body("- **Role**：设定角色\n---\n*斜体*")
    assert "**" not in out
    assert not out.strip().startswith("-")
    assert "---" not in out


# ---------------------------------------------------------------- 拆分与截断

def test_short_title_truncates():
    from core.entry_format import short_title

    long_title = "x" * 200
    out = short_title(long_title)
    # R245 批次 6：上限 80 → 150（R242 实测 80 字砍掉大量完整标题的后半段语义）
    assert len(out) <= 151 and out.endswith("…")
    assert len(out) == 151  # 150 字 + 省略号；钉住默认值，防改阈值不同步断言
    assert short_title("短标题") == "短标题"
    # 100 字标题在旧上限 80 会被截断，新上限下应完整保留
    assert short_title("中" * 100) == "中" * 100


def test_split_paragraphs_breaks_long_text():
    """长口播不能是一整段。"""
    from build_kb import split_paragraphs

    text = "这是一句话。" * 200
    out = split_paragraphs(text)
    assert len(out.split("\n\n")) > 1, "应该分段"


# ---------------------------------------------------------------- Q101 图片链接

def test_image_expiry_parse_and_staleness():
    """卷内图片是 CDN 签名直链：能解析 x-expires，过去的时间算过期。"""
    from datetime import datetime, timedelta

    from core.image_link import expires_at, is_stale

    dead = "https://x.example/a.webp?lk3s=1&x-expires=1000000000&x-signature=z"
    alive = "https://x.example/a.webp?x-expires=9999999999"
    stable = "https://x.example/a.webp"

    assert expires_at(dead) is not None
    assert is_stale(dead, now=datetime.now())
    assert not is_stale(alive, now=datetime.now())
    # 没有过期参数（长期链接）不能判成过期——宁可多显示一次，
    # 也不要把还能用的图当破图删掉
    assert expires_at(stable) is None
    assert not is_stale(stable, now=datetime.now())

    soon = int((datetime.now() + timedelta(days=3)).timestamp())
    near = f"https://x.example/a.webp?x-expires={soon}"
    assert is_stale(near, warn_days=7)
    assert not is_stale(near, warn_days=0)


def test_image_local_copy_naming():
    """本地副本按 01.jpg / 02.jpg 命名；越界与不存在的目录返回 None。"""
    import tempfile
    from pathlib import Path

    from core import image_link

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = root / "123456"
        folder.mkdir()
        (folder / "01.jpg").write_bytes(b"x")
        (folder / "02.png").write_bytes(b"x")
        (folder / "cover.jpg").write_bytes(b"x")

        origin = image_link.IMAGE_ROOT
        image_link.IMAGE_ROOT = root
        try:
            assert image_link.local_copy("123456", 1) == folder / "01.jpg"
            assert image_link.local_copy("123456", 2) == folder / "02.png"
            assert image_link.local_copy("123456", 3) is None
            assert image_link.local_copy("no_such", 1) is None
            assert image_link.local_count("123456") == 2
        finally:
            image_link.IMAGE_ROOT = origin


def test_preview_swaps_to_local_when_url_expired():
    """预览页：链接过期后必须换成本地副本，否则验收时是一片破图。"""
    import re

    from build_preview import _LOCAL_IMAGES, _img_tag

    expired = "https://x.example/a.webp?x-expires=1000000000"
    alive = "https://x.example/b.webp?x-expires=9999999999"
    _LOCAL_IMAGES[expired] = "../../media/douyin/1/01.jpg"
    try:
        hit = re.match(r"!\[([^\]]*)\]\(([^)]+)\)", f"![图 1]({expired})")
        assert "media/douyin/1/01.jpg" in _img_tag(hit)
        # 没过期不要换：CDN 的 webp 比本地原图小，预览加载更快
        miss = re.match(r"!\[([^\]]*)\]\(([^)]+)\)", f"![图 2]({alive})")
        assert alive in _img_tag(miss)
    finally:
        _LOCAL_IMAGES.pop(expired, None)


# ---------------------------------------------------------------- Q103 失败次数
def test_transcript_failure_attempts_persist():
    """失败次数必须落库：不落的话「试满 3 次放弃」根本无从判断。"""
    import tempfile
    from pathlib import Path

    from core import store

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "t.sqlite3"
        with store.connect(db) as conn:
            for _ in range(3):
                store.save_transcript(
                    conn, uid="douyin:1", native_id="1", text="",
                    duration=0, model="m", status="failed", error="boom",
                )
                conn.commit()
            row = conn.execute(
                "select attempts from transcripts where uid='douyin:1'").fetchone()
            assert row["attempts"] == 3, "失败三次应累计 3"

            # 成功一次就清零——否则「重转录成功后又失败一次」会被误判为第 4 次
            store.save_transcript(
                conn, uid="douyin:1", native_id="1", text="hello",
                duration=1, model="m", status="ok",
            )
            conn.commit()
            assert conn.execute(
                "select attempts from transcripts where uid='douyin:1'"
            ).fetchone()["attempts"] == 0


# ------------------------------------------------- Q104 记账撞锁不能拖死主流程

def test_llm_cost_logging_does_not_block_on_write_lock():
    """成本记账撞上写锁必须快速放弃，不能把主流程拖住十分钟。

    2026-12-06 实测事故：rescore 每 10 条才 commit，长事务持写锁 →
    下一条调用返回后的记账（独立连接写 llm_calls）等 20×30s →
    整批 133 条零进展、进程 CPU 仅 0.28s，看起来像模型卡死。
    """
    import sqlite3
    import tempfile
    import time
    from pathlib import Path

    from core import schema_llm

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "calls.sqlite3"
        setup = sqlite3.connect(db, timeout=5)
        setup.execute(
            "create table llm_calls (task text, model text, ok int, "
            "prompt_tokens int, eval_tokens int, duration_ms int, at text)"
        )
        setup.commit()
        holder = sqlite3.connect(db, timeout=5)
        holder.execute("begin immediate")
        holder.execute(
            "insert into llm_calls values ('x','y',1,0,0,0,'')"
        )
        origin = schema_llm._CALL_DB
        schema_llm._CALL_DB = db
        try:
            started = time.monotonic()
            schema_llm._log_call("m", "faithfulness", 1, 1, 1)   # 不抛异常
            elapsed = time.monotonic() - started
        finally:
            schema_llm._CALL_DB = origin
            holder.rollback()
            holder.close()
            setup.close()
        assert elapsed < 15, f"记账等锁 {elapsed:.1f}s，退避太长了"


# ---------------------------------------------------------------- R30 静默错误

def test_phrase_loop_is_suspect():
    """ASR 卡带：无标点短语连说 N 次，单字/同句规则都抓不到。"""
    from core.hallucination import detect_text

    r = detect_text("前文" + "的传统中央" * 26 + "后文")
    assert r.status == "suspect"
    assert any("卡带" in f for f in r.flags)


def test_phrase_loop_no_false_positive():
    from core.hallucination import detect_text

    r = detect_text("今天讲混音的三个步骤：第一步 EQ，第二步压缩，第三步混响。"
                    "每个步骤都要先听一遍原声，别一上来就拉增益。")
    assert r.status == "clean"


def _mem_db():
    import sqlite3
    from core import store

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    # keep_status 是历史迁移列，内存库没跑过那批 migration，手动补上
    try:
        conn.execute("alter table items add column keep_status text")
    except sqlite3.OperationalError:
        pass
    return conn


def test_record_content_drifts_skips_completed_body():
    """sync 反复报同一 content 缺失时，已有正文的不该再开死信。"""
    from core import cli, store

    conn = _mem_db()
    conn.execute("insert into items (uid,platform,native_id,transcript_status) "
                 "values ('douyin:1','douyin','1','ok')")
    conn.execute("insert into items (uid,platform,native_id,transcript_status) "
                 "values ('douyin:2','douyin','2','not_requested')")
    conn.execute("insert into deadletter "
                 "(uid,platform,native_id,kind,detected_at,detail,status) "
                 "values ('douyin:1','douyin','1','content','2026-01-01','{}','open')")
    conn.commit()

    drifts = [
        {"kind": "content", "aweme_id": "1"},
        {"kind": "content", "aweme_id": "2"},
    ]
    added, resolved = cli.record_content_drifts(conn, drifts)
    assert added == 1, "缺正文的条目应记一条死信"
    assert resolved == 1, "已有正文的开放死信应自动消解"
    assert len(store.open_deadletters(conn)) == 1
    # 再报一次：不重复新增、不重复消解
    added2, resolved2 = cli.record_content_drifts(conn, drifts)
    assert (added2, resolved2) == (0, 0)
    conn.close()


def test_close_finished_enrich_only_clears_dead_rows():
    """富化队列只收尾已完成/drop 的，真待补的仍留在 pending。"""
    from core import store

    conn = _mem_db()
    for nid, status, keep in [
        ("1", "ok", "keep"), ("2", "filtered", "drop"),
        ("3", "not_requested", "keep"), ("4", "failed", "keep"),
    ]:
        conn.execute("insert into items "
                     "(uid,platform,native_id,transcript_status,keep_status) "
                     "values (?,?,?,?,?)",
                     (f"douyin:{nid}", "douyin", nid, status, keep))
        conn.execute("insert into enrich_queue "
                     "(uid,platform,native_id,state,updated_at) "
                     "values (?,?,?,'pending','')",
                     (f"douyin:{nid}", "douyin", nid))
    conn.commit()

    closed = store.close_finished_enrich(conn)
    assert closed == 2
    left = [r[0] for r in conn.execute(
        "select native_id from enrich_queue where state='pending' order by native_id"
    )]
    assert left == ["3", "4"]
    conn.close()


def test_preview_renders_details_not_literal_tags():
    """ima 用原生 HTML 折叠口播；预览不能把它转义成字面标签。"""
    from build_preview import md_to_html

    h = md_to_html("<details>\n<summary>口播原文（3 字）</summary>\n正文一段\n</details>")
    assert '<details class="fold">' in h
    assert "&lt;details&gt;" not in h
    assert "正文一段" in h


def test_img_tag_uses_local_copy_despite_escaped_ampersand():
    """_inline 先 escape 再调 _img_tag，&amp; 必须还原才能命中本地映射。"""
    import build_preview as bp

    url = "https://x.test/a.jpg?x=1&y=2"
    bp._LOCAL_IMAGES[url] = "../../media/a.jpg"
    try:
        out = bp._inline(f"![图]({url})")
        assert 'src="../../media/a.jpg"' in out
        assert "&amp;" not in out.split('src="')[1].split('"')[0]
    finally:
        bp._LOCAL_IMAGES.pop(url, None)


def test_backfill_bucket_passes_uid():
    """不传 uid 就查不到模型兜底缓存，库里未归类会与卷长期打架。"""
    src = (ROOT / "scripts" / "backfill_bucket.py").read_text(encoding="utf-8")
    assert "uid=row[\"uid\"]" in src


def test_ocr_lead_strips_english_translation_and_dedup():
    """18-2662：双语书法图上的英文翻译不是「讲了什么」，原句也不该印两遍。"""
    from core.textutil import ocr_lead

    ocr = ("[图 01.jpg]\nBehold the moon reflected in water:Do not lament th\n"
           "wind through pines.\n当观水月，莫怨松风。\n“天呐！太喜欢这句”\n"
           "当观水月，莫怨松风。\n释义：\n"
           "应如观水中月般，看透世间幻象、不执着于表象；面对如\n"
           "松风般的无常与扰动，不生嗔怨，保持内心平和、豁达接\n纳。\n"
           "摘自《大唐大安国寺故大德净觉师塔铭》\n\n"
           "[图 02.jpg]\n當\n莫观\n福")
    lead = ocr_lead(ocr)
    assert "Behold" not in lead
    assert "th wind" not in lead
    assert lead.count("当观水月，莫怨松风。") == 1
    assert "当观水月，莫怨松风。" in lead


def test_ocr_lead_dedups_cover_collage():
    """18-0317：书封拼贴的 i / MACHINE PRESS / 重复作者名不能当导读。"""
    from core.textutil import ocr_lead

    ocr = ("[图 01.jpg]\ni\n双雪涛作品\n双雪涛作品\n双雪涛作品\n班宇作品\n"
           "龙哑时代\n平原上的摩西\n冬泳\n飞行家\n班宇著\n双雪涛著\n双雪涛著\n"
           "双雪涛著\n工业出版社\nMACHINE PRESS\n北京教出版社\n"
           "广西师范大学出放社")
    lead = ocr_lead(ocr)
    assert "MACHINE PRESS" not in lead
    assert not lead.startswith("i ")
    assert lead.count("双雪涛作品") == 1
    assert "冬泳" in lead  # 2 字书名不能被当装饰单字丢掉


def test_ocr_three_layer_rules():
    """L1 原文照录不改字；纯英文不误伤；装饰单字不凑导读。

    R35 口径订正：旧用例拿「UNSTOPPABLI RANGEDRIGONM 32330 MLLO UTOPIA」
    代表「纯英文不误伤」，但这串其实是水印/装饰字/识别碎片——实测卷里
    就是它变成了「讲了什么：GAOHES f.d.scran…」。现在 L1 原文层照旧
    逐字保留，L2 导读层只放行真正的英文句子；旧决策（纯英文图文不被
    整体丢掉）改用可读英文句子来守，不再用乱码串当代表。
    """
    from core.textutil import ocr_lead
    from core.ocr_shape import render_ocr

    plain = ("广西师范大学出放社\n释义：\n"
             "应如观水中月般，看透世间幻象、不执着于表象；\n"
             "面对如松风般的无常与扰动，不生嗔怨，保持内心平和、豁达接纳。\n"
             "摘自《大唐大安国寺故大德净觉师塔铭》")
    body, _ = render_ocr(plain, 1)
    assert body == plain  # L1 逐行照录，OCR 错字是证据，不自动纠

    frag = "UNSTOPPABLI\nRANGEDRIGONM\n32330\nMLLO\nUTOPIA"
    assert "UNSTOPPABLI" in render_ocr(frag, 1)[0]  # L1 一个字不丢
    assert ocr_lead(frag) == ""                     # L2 不当「讲了什么」
    assert "Beads for fun" in ocr_lead(
        "Beads for fun. High quality. Love life. Design from ENO studio.")
    assert ocr_lead("[图 01.jpg]\n改\n珠\n搭\n配") == ""


def test_ima_collapsible_uses_quote_not_html():
    """ima 会剥掉 <details> 标签；卷里必须用它确定支持的引用块。"""
    from core.md_design import collapsible

    out = collapsible("口播原文（12 字，以下为全文）", "第一句。\n第二句。")
    assert "<details" not in out and "<summary" not in out
    assert "\n> 第一句。" in out and "\n> 第二句。" in out


def test_keyframe_ui_and_symbols_collapsed():
    """软件界面/指法图/节奏谱/空格长串，四类型都要收敛而非逐条列字墙。"""
    from core.ocr_shape import collapse_fragmented_words, term_notes

    cases = [
        "未命名、Dob Bold、透明度、填充、渐变色、图片、000000 100%、"
        "WHITE MEOW怀特喵、90%鲜肉含量、全价低温烘焙猫粮、而且想怎么改就怎么改",
        "\n".join(["- 我的档案", "- 返回文件", "- 模板", "- 社区", "- 图标",
                   "- 按钮", "- 正文", "- 背景", "- 比例",
                   "- 想被报道吗？提交你的模板 →"]),
        "\n".join(["0", "C", "A", "G", "E", "D", "3", "4", "G-C=7",
                   "根音对准某个音名", "注：G也可以取值15"]),
        "\n".join(["让我们弹奏更加稳定", "你就计时1分钟60秒",
                   "4/4", "X.X", "XXX", "XXXX", "V"]),
        ("Studio One - Newother* 文件 编辑 视图 乐器 轨道 音频 轨道 "
         "Studio One 帮助 100% 24bit 320kbps 16bit 48kHz 192kHz 1.0x "
         "工具栏 用户 混音器 插件 音量 静音 轨道 1 M A L R Master"),
    ]
    for words in cases:
        kept, note = collapse_fragmented_words(words)
        assert note, f"漏判：{words[:40]}"
        assert "XXX" not in kept and "模板" not in kept
    terms = term_notes("Studio One 界面 24bit 48kHz 4/4 CAGED")
    assert any("Studio One" in t and "音乐制作软件" in t for t in terms)
    assert any("4/4" in t and "四四拍" in t for t in terms)


def test_key_signature_not_a_fragment():
    """简谱调号 1=C / 1=bB 是元信息，不能被当零散标号剔掉。

    2026-12-08 实测：`_FRAGMENT_RE` 允许 [0-9A-Za-z./\\-+=]，`1=E` 正好落进去
    被判碎片，11 条谱例的调式因此在卷里消失；同一帧里 `1=#D` 因带 # 反而
    保留，规则自相矛盾。调号是谱的检索入口（用户会搜「G调前奏」「1=E」），
    丢了等于这条谱搜不到。
    """
    from core.ocr_shape import _is_fragment_token, collapse_fragmented_words

    for key in ("1=C", "1=E", "1=#D", "1= G", "1=bB", "1=A"):
        assert not _is_fragment_token(key), f"调号被当碎片剔掉：{key}"
    # 真正该收敛的仍然要收敛，别把口子开太大
    for junk in ("4/4", "X.X", "XXX", "G-C=7", "000000"):
        assert _is_fragment_token(junk), f"该剔的没剔：{junk}"
    # 整帧收敛后调号必须还在
    words = "\n".join(["- 1=E", "- ♩=60", "- 1 0 0 0 0 0 0 0",
                       "- 5 6 1 1 1", "- 4 6 5 5 (5)",
                       "- 笑看风云 前奏", "- 郑少秋"])
    kept, _ = collapse_fragmented_words(words)
    assert any("1=E" in k for k in kept), kept


def test_score_meta_survives_fragment_collapse():
    """谱面整帧被判碎片后，调号/速度仍必须留在「画面上的文字」里。

    2026-12-08 实测：「喜剧之王」「Tokyo Flash」两条吉他谱，整帧文字被
    `render_ocr` 用 `·` 拼成一行，`humanize_keyframes` 二次收敛时按空格拆，
    `0 0 0/3 1 3` 被拆成单字符 → 碎片占比超标 → 唯一非碎片的 `1=C` 也因
    「保留字合计 < 20 字」被清空，卷里只剩一句「本帧属吉他谱/简谱」。
    元信息是这条谱的检索入口，不能跟零散标号一起清。
    """
    from core.ocr_shape import collapse_fragmented_words

    # render_ocr 的真实输出形态：一帧多个词用 `·` 拼成一行
    words = ("· Modoboy · 1=C · 0 0 0/3 1 3 · 6 6 6/3 1 3 · 6 6 6 7 6 "
             "· 4 7 7 7 2 · 5 5 5 7 6 5 · 6 6 6 3 2 1")
    kept, note = collapse_fragmented_words(words)
    assert note, "整帧该被判为碎片帧"
    assert kept == ["1=C"], f"调号被一起清掉了：{kept}"

    # 纯界面帧没有元信息，仍然要清空成只给说明（别把口子开太大）
    ui = "\n".join(["- 未命名", "- 透明度", "- 填充", "- 渐变色",
                    "- 图片", "- 贝斯"])
    kept2, note2 = collapse_fragmented_words(ui)
    assert note2 and kept2 == [], f"界面帧被误放行：{kept2}"


def test_duplicate_desc_frame_merged():
    """同一帧被 OCR 拆成两段时，不重复渲染同一句画面描述。

    2026-12-08 实测 247 条：`[关键帧] 1) 画面：X` 写一遍，下一段再写一遍
    `画面：X` 才接「文字」。卷里于是出现两个「画面 N」配同一句描述。
    `_similar_frame` 当初就是为此写的，但从未被调用过（死代码）。
    只跳过「纯描述且下一段描述相同」的那一段，文字一个字都不能丢。
    """
    from core.entry_format import humanize_keyframes

    raw = ("[关键帧] 1) 「画面」：吉他教学视频界面，包含真人弹奏吉他的画面。\n"
           "[关键帧] 1) 「画面」：吉他教学视频界面，包含真人弹奏吉他的画面。\n"
           "2) 「文字」：1=C")
    out = humanize_keyframes(raw)
    assert out.count("画面 1") == 1, out
    assert "1=C" in out, "去重把文字一起丢了"

    # 两帧各有不同文字时不许合并（会丢内容）
    keep = ("[关键帧] 1) 「画面」：游戏设置界面，展示解说语言选项。\n"
            "2) 「文字」：解说语言 · 中文\n"
            "[关键帧] 2) 「画面」：游戏设置界面，展示解说语言选项。\n"
            "2) 「文字」：冲刺速度 · CPU")
    out2 = humanize_keyframes(keep)
    assert "解说语言" in out2 and "冲刺速度" in out2, out2


def test_generic_figure_hint_has_no_stray_space():
    """无图号时的图注不能拼成「（该图 为截图」（多一个空格）。"""
    from core.ocr_shape import render_ocr

    ocr = ("[关键帧] 1) 「画面」：某软件界面\n2) 「文字」：\n"
           "- 未命名\n- 透明度\n- 填充\n- 渐变色\n- 图片\n- 贝斯\n- 主色\n- 字体")
    body, hint = render_ocr(ocr, 1)
    both = body + (hint or "")
    assert "该图 为" not in both and "以下为 该图 " not in both, both


def test_bullet_list_numbered():
    """R45：并列短项逐行编号——压成一行是「一堵墙」，编号可扫读。"""
    from core.md_design import bullet_list

    out = bullet_list(["短项甲", "短项乙", "短项丙"])
    assert len(out) == 6 and out[0] == "1　短项甲" and out[4] == "3　短项丙"
    # 上限：超出收成提示行，不静默丢条目
    capped = bullet_list([f"第{i}条" for i in range(10)], max_items=8)
    assert any("另有 2 条" in line for line in capped)


def test_one_liner_reader_first():
    """第一屏给结论；OCR 书名堆砌没有句读，不该硬凑一句。"""
    from core.entry_format import one_liner

    assert one_liner("提供写材料时常用的过渡句。适合公文写作人员。") \
        == "提供写材料时常用的过渡句。"
    assert one_liner("双雪涛作品 班宇作品 龙哑时代") == ""
    assert one_liner("") == ""


def test_soft_halluc_notes_do_not_quarantine():
    """采样投票是软信号；卡带重复这类硬证据才进 29-待复核。"""
    import json
    from core.hallucination import drift_only_note

    soft = json.dumps({
        "flags": ["数字漂移：纠错丢失数字 14/15",
                  "采样一致性：3/3 次认为有编造"],
        "selfcheck": {"status": "suspect", "votes": 3, "total": 3},
        "review": [],
    }, ensure_ascii=False)
    hard = json.dumps({
        "flags": ["短语 '的传统中央' 连续重复 26 次（疑似 ASR 卡带，阈值 6）"],
        "selfcheck": {"status": "suspect"},
    }, ensure_ascii=False)
    assert drift_only_note(soft) is True
    assert drift_only_note(hard) is False


# ------------------------------------------- A17 价值过滤口径（Shadow 层）
# 用户 2026-12-06 21:54 拍板「按 A17 来」。这些用例守的是四步改造里
# 最容易改错、且改错就直接毁内容的地方：证据不足不得再判死、弃权态必须
# 存在、纯展示型进素材层而非消失、游戏「怎么玩/怎么调好」不能一刀切。

def _a17_row(**kw):
    base = dict(
        title="", ocr_text="", transcript_text="", summary="", keep_status="",
        keep_score=-1, keep_reason="", transcript_status="not_requested",
        media_kind="video", image_urls="", cover_url="", bucket="",
    )
    base.update(kw)
    return base


def test_a17_p4_method_survives():
    """好物推荐但正文讲「怎么选」→ P4 明确保留，进正式卷。"""
    from core.decision_policy import (
        LAYER_CORE, STATUS_KEEP, R_KNOWLEDGE_METHOD, decide,
    )

    d = decide(_a17_row(title="好物推荐 三款路由器",
                        transcript_text="怎么选路由器" * 40,
                        keep_status="drop", keep_score=8))
    assert (d.layer, d.status) == (LAYER_CORE, STATUS_KEEP)
    assert R_KNOWLEDGE_METHOD in d.reason_codes


def test_a17_no_evidence_never_drops():
    """证据不足一律弃权；历史在无证据阶段判死要单列原因码（病灶①）。

    a17-form-3 把「证据还在路上」和「查过了确实没有」拆开，所以这里要分开测：
      * keyframe 未抽 → pending，不判死（这是 535 条被钉死的老病根）；
      * 抽过帧仍然没字 → 才是真的证据不足，落弃权 + 历史 drop 原因码。
    """
    from core.decision_policy import (
        LAYER_REVIEW, STATUS_HOLD, R_EVIDENCE_PENDING,
        R_LEGACY_DROP_PRE_EVIDENCE, R_NO_EVIDENCE, decide,
    )

    pending = decide(_a17_row(title="好物推荐 平替", keep_status="drop",
                              keep_score=0, transcript_status="filtered"))
    assert (pending.layer, pending.status) == (LAYER_REVIEW, STATUS_HOLD)
    assert pending.pending is True
    assert R_EVIDENCE_PENDING in pending.reason_codes

    d = decide(_a17_row(title="好物推荐 平替", keep_status="drop",
                        keep_score=0, transcript_status="filtered",
                        keyframe_status="done"))
    assert (d.layer, d.status) == (LAYER_REVIEW, STATUS_HOLD)
    assert d.pending is False
    assert R_NO_EVIDENCE in d.reason_codes
    assert R_LEGACY_DROP_PRE_EVIDENCE in d.reason_codes


def test_a17_display_asset_but_teaching_not():
    """纯展示型进素材层；无正文的吉他教学进主卷（a17-form-7 弹奏拍板）。

    历史：B 去掉「标题带展示词」前置门后，两者都曾进素材层（asset）。
    2026-12-11 用户拍板（a17-form-7）：弹奏演示类视频进主卷主列表——
    知识在手上不在嘴上，这正是收藏目的；无正文条目在卷层降级渲染。
    纯展示型（穿搭/壁纸）不受拍板影响，仍进素材层。
    """
    from core.decision_policy import (
        LAYER_ASSET,
        LAYER_CORE,
        R_DISPLAY_ONLY,
        R_PERFORMANCE_DEMO,
        decide,
    )

    d = decide(_a17_row(title="今日穿搭 ootd", cover_url="http://x",
                        keep_status="drop", keyframe_status="done"))
    assert d.layer == LAYER_ASSET
    assert R_DISPLAY_ONLY in d.reason_codes

    d2 = decide(_a17_row(title="好听的吉他教学 和弦", cover_url="http://x",
                         keyframe_status="done"))
    assert d2.layer == LAYER_CORE
    assert R_PERFORMANCE_DEMO in d2.reason_codes

    # 有真实口播的吉他教学不能被当成纯展示
    d3 = decide(_a17_row(title="好听的吉他教学 和弦", cover_url="http://x",
                         keyframe_status="done",
                         transcript_text="先按住六弦三品 然后换到五弦二品 保持右手节奏" * 4))
    assert d3.layer != LAYER_ASSET


def test_a17_game_play_excluded_tuning_kept():
    """游戏玩法排除；讲「怎么调好」的技术锚点保留（项目既定口径）。"""
    from core.decision_policy import LAYER_EXCLUDED, R_GAME_PLAY_GUIDE, decide

    play = decide(_a17_row(title="燕云十六声 阵容攻略",
                           transcript_text="这个阵容怎么搭配" * 30,
                           keep_status="drop", keep_score=3))
    assert play.layer == LAYER_EXCLUDED
    assert R_GAME_PLAY_GUIDE in play.reason_codes
    tuning = decide(_a17_row(title="燕云十六声 画质",
                             transcript_text="怎么设置帧率和分辨率参数" * 30,
                             keep_status="keep", keep_score=8))
    assert tuning.layer != LAYER_EXCLUDED


def test_a17_unscored_and_refusal_abstain():
    """未评分 / 模型拒答都进 hold，不按 0 分硬丢（病灶②）。"""
    from core.decision_policy import (
        LAYER_REVIEW, STATUS_HOLD, R_REFUSAL_ABSTAIN, R_UNSCORED, decide,
    )

    d = decide(_a17_row(title="混响教程",
                        transcript_text="如何设置混响参数" * 30,
                        keep_status="keep"))
    assert (d.layer, d.status) == (LAYER_REVIEW, STATUS_HOLD)
    assert R_UNSCORED in d.reason_codes
    r = decide(_a17_row(title="某条",
                        transcript_text="如何设置混响参数" * 30,
                        keep_status="keep", keep_score=0,
                        keep_reason="unknown(0) 模型未作判断，保留: 无法确定"))
    assert R_REFUSAL_ABSTAIN in r.reason_codes


def test_a17_shadow_fields_never_touch_production():
    """Shadow 只写 v12 新增列；原因码合法；选样层名含被排除样本。"""
    import json
    from core.decision_policy import (
        POLICY_VERSION, REASON_CODES, decide, stratum_of, validate_decision,
    )

    d = decide(_a17_row(title="某条内容",
                        transcript_text="一些说明文字" * 40,
                        keep_status="drop", keep_score=6,
                        keep_reason="low(信息价值4<5)"))
    assert validate_decision(d)
    fields = d.as_fields()
    assert set(fields) == {
        "decision_layer", "decision_status", "reason_codes", "policy_version",
    }
    assert all(code in REASON_CODES for code in json.loads(fields["reason_codes"]))
    assert fields["policy_version"] == POLICY_VERSION
    assert "legacy_drop" in stratum_of(d, "drop")


def test_a17_form_gap_ocr_effective_20_is_evidence():
    """a17-form-3：判定层与卷层同源——20 有效字就算有证据。

    a17-form-2 之前这里是「夹缝」的实证：判定层用原始字 100 门槛、卷层用有效字
    20，同一批 314 条得出两个相反结论。转正后两处都调 ``core.evidence``，夹缝
    在构造上消失，所以这条测试改成**断言同源**：判定层判有证据 ⇔ 卷层判有正文。
    只测数值相等会随阈值调整反复误报，测「两边引用同一判据」才守得住。
    """
    from core.decision_policy import decide
    from core.evidence import has_verifiable_body, ocr_evidence_chars
    from core.forms import speech_evidence_chars

    # 40 个汉字 + 标点：原始字符数 ~80 < 100，有效字 ~40 > 20
    ocr = "音量合成器 空间音效 关闭 输出设备 疑难解答 " * 4
    row = _a17_row(title="声音变小怎么办", ocr_text=ocr,
                   media_kind="video", keyframe_status="done",
                   keep_status="keep", keep_score=6, keep_reason="")
    d = decide(row)
    assert ocr_evidence_chars(ocr) >= 20
    assert has_verifiable_body(speech_evidence_chars("", ""), ocr)
    assert "NO_EVIDENCE" not in d.reason_codes
    assert (d.layer, d.status) == ("core", "keep")

    # 反向：有效字不足 20 → 判定层与卷层同时判「无正文」
    thin = "音量合成器"
    row2 = _a17_row(title="声音变小怎么办", ocr_text=thin,
                    media_kind="video", keyframe_status="done",
                    keep_status="keep", keep_score=6, keep_reason="")
    d2 = decide(row2)
    assert ocr_evidence_chars(thin) < 20
    assert not has_verifiable_body(0, thin)
    assert "NO_EVIDENCE" in d2.reason_codes


def test_a17_form_pending_never_writes_layer():
    """关键帧还没抽 = 证据在路上，不得落任何终态（这是 535 条被钉死的机制）。"""
    import json
    from core.decision_policy import (
        LAYER_REVIEW, STATUS_HOLD, R_EVIDENCE_PENDING, decide_form,
    )

    d = decide_form(_a17_row(title="三款路由器横评", media_kind="video",
                             keyframe_status=""))
    assert (d.layer, d.status) == (LAYER_REVIEW, STATUS_HOLD)
    assert d.reason_codes == (R_EVIDENCE_PENDING,)
    assert d.pending is True
    # 只落 reason_codes：policy_version 一旦写上，--only-unmarked 就不再选它
    fields = d.writable_fields()
    assert set(fields) == {"reason_codes"}
    assert json.loads(fields["reason_codes"]) == [R_EVIDENCE_PENDING]
    # 抽过帧但没字（no_media/missing）是终态，不是 pending
    done = decide_form(_a17_row(title="三款路由器横评", media_kind="video",
                                keyframe_status="no_media"))
    assert done.pending is False


def test_a17_form_legacy_drop_keeps_honest_reason():
    """历史 drop 的复核原因要说真话：模型评过就是评过，别写「无排除依据」。"""
    from core.decision_policy import (
        LAYER_CORE, LAYER_REVIEW, R_LEGACY_DROP_RESCUED, R_LLM_LOW_VALUE,
        STATUS_HOLD, STATUS_KEEP, decide_form,
    )

    body = "总线压缩的阈值和比率怎么设置" * 12
    # ① 模型给过低分 → 尊重，弃权待复核，原因是 LLM_LOW_VALUE
    judged = decide_form(_a17_row(title="混音教程 总线压缩怎么做",
                                  transcript_text=body,
                                  keep_status="drop", keep_score=2))
    assert (judged.layer, judged.status) == (LAYER_REVIEW, STATUS_HOLD)
    assert judged.reason_codes == (R_LLM_LOW_VALUE,)
    # ② 从未评过 → ② 的 UNSCORED 先拦（不拿 0 分硬丢），也不能说成「无依据」
    never = decide_form(_a17_row(title="混音教程 总线压缩怎么做",
                                 transcript_text=body,
                                 keep_status="drop", keep_score=-1))
    assert never.status == STATUS_HOLD
    # ③ 历史 drop 但规则明确保留（推广标题 + 正文讲怎么选）→ 进主卷并打标
    kept = decide_form(_a17_row(title="好物推荐 三款路由器",
                                transcript_text="怎么选路由器" * 40,
                                keep_status="drop", keep_score=6))
    assert (kept.layer, kept.status) == (LAYER_CORE, STATUS_KEEP)
    assert R_LEGACY_DROP_RESCUED in kept.reason_codes


def test_a17_form_display_stays_asset_even_pending():
    """纯展示类进素材层由标题形态决定，不因关键帧没抽而退回待复核。"""
    from core.decision_policy import LAYER_ASSET, decide_form

    d = decide_form(_a17_row(title="今日穿搭 ootd", cover_url="http://x",
                             keep_status="drop", keyframe_status=""))
    assert d.layer == LAYER_ASSET
    assert d.pending is False


_HD_SCHEMA = """
create table items (
    uid text primary key,
    decision_layer text default '', decision_status text default '',
    reason_codes text default '', decided_at text default '');
create table human_decisions (
    id integer primary key autoincrement,
    uid text not null, action text not null, field text not null default '',
    old_value text not null default '', new_value text not null default '',
    reason_codes text not null default '', note text not null default '',
    reviewer text not null default 'local', decided_at text not null default '',
    applied integer not null default 0, applied_at text not null default '',
    undone integer not null default 0);
"""


def _hd_conn():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_HD_SCHEMA)
    conn.execute("insert into items (uid, decision_layer, decision_status)"
                 " values ('u1', 'core', 'keep')")
    conn.commit()
    return conn


def test_human_decide_register_idempotent_and_apply():
    """人工裁定：登记幂等、dry-run 不改库、落库后 override 生效。"""
    from core import human_decide as hd

    conn = _hd_conn()
    first = hd.register(conn, "u1", "excluded", ["HUMAN_EXCLUDED"],
                        hd_note := "面板人工丢弃", applied=False)
    second = hd.register(conn, "u1", "excluded", ["HUMAN_EXCLUDED"], hd_note,
                         applied=False)
    assert first == second > 0, "同 uid 同 note 重复登记必须幂等"
    assert hd.load_overrides(conn) == {}, "applied=0 不算生效"

    preview = hd.apply_pending(conn, dry_run=True)
    assert preview == [("u1", "excluded", "core")]
    assert conn.execute(
        "select decision_layer from items where uid='u1'").fetchone()[0] == "core"

    hd.apply_pending(conn, dry_run=False)
    row = conn.execute(
        "select decision_layer, decision_status from items where uid='u1'").fetchone()
    assert (row[0], row[1]) == ("excluded", "drop")
    over = hd.load_overrides(conn)["u1"]
    assert over.status == "drop"


def test_human_override_beats_policy():
    """人工结论压过算法：即使 decide() 说 core/keep，也要按人工的 excluded 走。"""
    from core import human_decide as hd
    from core.decision_policy import (
        LAYER_CORE, LAYER_EXCLUDED, R_HUMAN_DECIDED, STATUS_KEEP, decide,
    )

    row = _a17_row(title="混音教程", transcript_text="总线压缩阈值怎么设" * 30,
                   keep_status="keep", keep_score=9)
    assert decide(row).layer == LAYER_CORE
    over = hd.Override("u9", LAYER_EXCLUDED, ("HUMAN_EXCLUDED",), "面板人工丢弃")
    got = hd.override_decision(decide(row), over)
    assert got.layer == LAYER_EXCLUDED and got.status != STATUS_KEEP
    assert R_HUMAN_DECIDED in got.reason_codes
    assert hd.override_decision(decide(row), None).layer == LAYER_CORE


def test_a18_human_classify_empty_is_noop(tmp_path, monkeypatch):
    """A18：人工覆盖文件为空时，分类结果必须与改动前逐条一致。

    build_kb 归卷靠 classify_item_with_fallback() 实时算 domain，
    接入人工层时若顺序放错会悄悄改判存量条目 —— 这类错不报错、只能靠断言钉住。
    """
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    import plan_structure as ps
    from core import human_classify as hc

    monkeypatch.setattr(hc, "HUMAN_CLASSIFY_PATH", tmp_path / "absent.json")
    monkeypatch.setattr(hc, "_CACHE", None)
    assert hc.load_human_classify() == {}
    assert hc.human_domain("any-uid") == ""

    def old_logic(title, desc, tags, extra_tags, media_kind, uid):
        cls = ps.classify_item(title, desc=desc, tags=tags)
        if cls["domains"]:
            return cls
        if extra_tags and media_kind != "image":
            base = list(tags) if tags is not None else list(
                ps.extract_tags(f"{title} {desc or title}")
            )
            alt = ps.classify_item(title, desc=desc,
                                   tags=base + list(extra_tags))
            if alt["domains"]:
                return alt
        if uid:
            hit = ps.load_model_classify().get(uid) or {}
            domain = hit.get("domain") or ""
            if domain in ps.DOMAIN_KEYS:
                return ps._as_model(domain, float(hit.get("confidence") or 0))
        return cls

    samples = [
        ("混响参数怎么设置 压缩器 threshold ratio", "video", "u1"),
        ("三款路由器怎么选 对比测评", "image", "u2"),
        ("今日穿搭 ootd 分享", "image", "u3"),
        ("吉他和弦走向 G Em C D 怎么练", "video", "u4"),
        ("学区房怎么选 Attention", "video", "u5"),
    ]
    for title, mk, uid in samples:
        args = dict(title=title, desc=title, tags=None,
                    extra_tags=None, media_kind=mk, uid=uid)
        new = ps.classify_item_with_fallback(**args)
        old = old_logic(**args)
        assert (new["domains"], new["intent"], new["intent_source"]) == \
               (old["domains"], old["intent"], old["intent_source"])


def test_a18_human_override_has_highest_priority(monkeypatch):
    """人工指定领域必须压过规则判定，否则「分类纠正」是假功能。"""
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    import plan_structure as ps

    monkeypatch.setattr(ps, "human_domain", lambda uid: "music" if uid else "")
    out = ps.classify_item_with_fallback(
        "显卡驱动怎么设置 超频参数", uid="target-uid")
    assert out["domains"] == ["music"], out
    assert out["intent_source"] == "model"


def test_verdict_chinese_aliases():
    """人工结论四值中文可输入，库内仍存英文代号（不改存储契约）。"""
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    import decision_review as dr

    expected = {
        "同意": "confirm",
        "改判保留": "overturn_keep",
        "改判排除": "overturn_drop",
        "证据不足待补": "need_evidence",
    }
    for cn, code in expected.items():
        assert dr.normalize_verdict(cn) == code
        assert dr.normalize_verdict(code) == code       # 英文代号仍兼容
        assert dr.verdict_cn(code) == cn                # 展示回中文
    assert dr.normalize_verdict(" 同意 Shadow ") == "confirm"
    assert dr.verdict_cn("") == "（未复核）"
    try:
        dr.normalize_verdict("随便写个")
    except SystemExit as exc:
        assert "同意" in str(exc) and "改判保留" in str(exc)
    else:
        raise AssertionError("非法结论必须被拒绝且给出中文提示")
    assert set(dr.VERDICT_CN.values()) == set(expected)
    assert set(dr.VALID_VERDICTS) == set(expected.values())


def test_graphic_label_stream_with_prose_collapses():
    """图形块的标签流夹少量说明句时也要收敛（理想音响均衡器图 02/03）。

    旧判据：16 行里 3 句说明 → prose 占比 19% > 15% → is_label_stream
    返回 False → 整块放弃，卷里「自定义/默认/干/摇滚…」一行一词铺满一屏。
    新判据：短标签 ≥60% 且说明 ≤35% → 收敛；标签行与说明句各自成行，
    不混排；参数值（低音：6丨…）逐字保留（L1 原文层不改字）。
    """
    from core.ocr_shape import is_label_stream, render_ocr

    text = (
        "[图 02.jpg]\n爵士\n"
        "低音：6丨中低音：2丨中音：5丨中高音：0丨高音：-6\n"
        "自定义\n默认\n干\n摇滚\n流行\n低音\n中低音\n中音\n中高音\n高音\n"
        "低音的抬升可以使节奏感增强，\n整体使人声演奏更加饱满清晰。\n"
        "让爵士乐的演唱与即兴演奏更加迷人。\n小红书号：103625361"
    )
    assert is_label_stream(text.splitlines(), allow_prose=True)
    assert not is_label_stream(text.splitlines())  # 严格判据仍不放行

    body, _ = render_ocr(text, 3)
    out = [ln for ln in body.splitlines() if ln.strip()]
    assert len(out) <= 7, f"应收敛到个位数行，实际 {len(out)}"
    assert "低音：6丨中低音：2丨中音：5丨中高音：0丨高音：-6" in body
    assert "自定义 · 默认 · 干 · 摇滚 · 流行" in body
    # 说明句合并成一行，且不跟 UI 标签混在同一行
    prose_lines = [ln for ln in out if "节奏感增强" in ln]
    assert len(prose_lines) == 1
    assert "自定义" not in prose_lines[0]
    # 原文一个字不丢：三句说明都还在
    for frag in ("节奏感增强", "饱满清晰", "即兴演奏更加迷人"):
        assert frag in body


def test_keyframe_text_splits_description_from_onscreen():
    """关键帧 OCR 必须能拆开「画面」描述与「文字」原文。

    病根：items.ocr_text 以 [关键帧] 开头的是模型两段输出拼的，「画面」是
    模型自己的叙述。ocr_evidence_chars 把两者一起数，于是模型描述被当成
    画面上的字——实测 2871 条里 319 条的「有正文」完全靠描述撑着。
    """
    from core import keyframe_text as kt

    # 写法 A：1) 「画面」/ 2) 「文字」，换行分隔
    d, o = kt.split("[关键帧] 1) 「画面」：一个人正在折叠牛仔裤。\n"
                    "2) 「文字」：TOMMY HILFIGER\nCoca-Cola")
    assert "折叠牛仔裤" in d and "TOMMY" not in d
    assert "TOMMY HILFIGER" in o and "折叠" not in o

    # 写法 B：[关键帧] 画面：…|文字：… （620 条同款）
    d, o = kt.split("[关键帧] 画面：电脑屏幕录制界面。|文字：配置 Surround、PhysX")
    assert "录制界面" in d
    assert "PhysX" in o and "录制" not in o

    # 写法 C：1. 「文字」：无 —— 「无」不是文字
    _, o = kt.split("[关键帧] 1. 「画面」：吉他教学视频。|2. 「文字」：无")
    assert o == ""

    # 字幕要点算画面上的字（无口播视频常常只有字幕）
    _, o = kt.split("[关键帧] 画面：喷雾瓶场景。|字幕要点：隔天穿的话难免会有些异味")
    assert "隔天穿" in o

    # 没有「文字」段 → 证据记 0，但描述照旧留着给人看
    d, o = kt.split("[关键帧] 1) 「画面」：只有描述没有文字段。")
    assert "只有描述" in d and o == ""

    # 失败标记不产证据
    assert kt.onscreen_only("[关键帧失败] 下载超时") == ""

    # 非关键帧格式（图片 OCR 全是真文字）原样返回，不猜不改写
    img = "[图 01.jpg]\n述职报告模板\n完成情况"
    assert kt.onscreen_only(img) == img
    assert not kt.is_keyframe_text(img)


def test_backup_guard_pick_keep_never_drops_marked_or_eldest():
    """轮转判据：带意图标记的快照与最老一份，任何 keep_n 下都必须留下。

    病根场景：切生产前打了 pre-switch，切完发现要回滚，而这一份已经被
    「只留最近 N 份」的规则挤掉了——最需要它的时候它不在。
    """
    import backup_guard as bg
    from datetime import datetime

    def mk(name, day, hour=0):
        return (Path(name), datetime(2026, 12, day, hour))

    # 同一 ISO 周内 5 份，keep_n=1：只按「最近 1 份」会删掉标记与最老
    files = [
        mk("catalog-20261208-2006-pre-switch.sqlite3", 8, 20),
        mk("catalog-20261208-1000.sqlite3", 8, 10),
        mk("catalog-20261207-0000.sqlite3", 7),
        mk("catalog-20261206-0000.sqlite3", 6),
        mk("catalog-20261204-1207.sqlite3", 4),
    ]
    keep, drop = bg.pick_keep(files, 1)
    kept = {p.name for p in keep}
    assert "catalog-20261208-2006-pre-switch.sqlite3" in kept, "标记快照被删了"
    assert "catalog-20261204-1207.sqlite3" in kept, "最老一份被删了"
    assert "catalog-20261206-0000.sqlite3" in kept, "上一周锚点没留"
    assert len(keep) + len(drop) == len(files), "有文件既不在留也不在删"
    # 同周、非标记、非最老 → 该删（keep_n=1 只保最近一份）
    dropped = {p.name for p in drop}
    assert "catalog-20261208-1000.sqlite3" in dropped
    assert "catalog-20261207-0000.sqlite3" in dropped

    # keep_n=3：最近三份都在，12-07 这时才该留
    keep3, _ = bg.pick_keep(files, 3)
    assert "catalog-20261207-0000.sqlite3" in {p.name for p in keep3}

    # 跨周：每周第一份作为周锚点保留（防止一天跑十次把历史挤空）
    files2 = [
        mk("catalog-20261208-0000.sqlite3", 8),
        mk("catalog-20261207-0000.sqlite3", 7),
        mk("catalog-20261130-0000.sqlite3", 30),
        mk("catalog-20261128-0000.sqlite3", 28),
    ]
    keep2, _ = bg.pick_keep(files2, 1)
    kept2 = {p.name for p in keep2}
    assert "catalog-20261208-0000.sqlite3" in kept2
    assert "catalog-20261130-0000.sqlite3" in kept2, "周锚点没留"


def test_backup_guard_probe_reads_state_and_flags_missing(tmp_path):
    """_probe 必须报出「回滚过去会得到什么状态」，否则备份不可判定能不能用。

    只看文件名的备份是不敢在出事那天第一次打开的。
    """
    import sqlite3

    import backup_guard as bg
    from core import store

    db = tmp_path / "t.sqlite3"
    with store.connect(db) as conn:
        store.migrate(conn)
        for i, (layer, status) in enumerate(
                [("core", "keep"), ("core", "keep"), ("review", "hold"),
                 ("asset", "keep"), ("excluded", "drop")]):
            conn.execute(
                "insert into items(uid, platform, native_id, title, decision_layer,"
                " decision_status) values (?,?,?,?,?,?)",
                (f"u{i}", "douyin", f"n{i}", "t", layer, status))
        conn.execute(
            "insert into human_decisions(uid, action, field, new_value,"
            " applied, undone) values ('u0','set_layer','decision_layer','core',1,0)")
        conn.commit()

    info = bg._probe(db)
    assert info["schema"] == store.SCHEMA_VERSION
    assert info["has_evidence_fp"] is True
    assert info["items"] == 5
    assert info["core/keep"] == 2
    assert info["review/hold"] == 1
    assert info["asset/keep"] == 1
    assert info["excluded/drop"] == 1
    assert info["人工裁定"] == 1

    # 空库（没有 items 表）：schema 读得到，计数读不到 → 记 None 而不是抛异常
    blank = tmp_path / "blank.sqlite3"
    sqlite3.connect(blank).close()
    bad = bg._probe(blank)
    assert bad["items"] is None


def test_ocr_evidence_excludes_failure_notes():
    """处理故障留痕不能算画面文字。

    病根：generate_video_keyframes 失败时把 `[关键帧失败] ValueError: 抽帧为空`
    拼进 items.ocr_text，而 ocr_evidence_chars 只剔 `[图 ` 行。于是
    「OperationalError: database is locked」被数成 37 字有效证据——
    实测 9 条 failed 条目里 7 条靠这行撑起「有正文」，是技术故障冒充内容。
    """
    from core.evidence import ocr_evidence_chars

    only_fail = "[关键帧失败] OperationalError: database is locked"
    assert ocr_evidence_chars(only_fail) == 0

    # 真实画面文字 + 失败留痕：只数真实的部分
    mixed = "右侧栏显示 GPU 温度 62 度\n[关键帧失败] ValueError: 抽帧为空"
    assert ocr_evidence_chars(mixed) == ocr_evidence_chars("右侧栏显示 GPU 温度 62 度")
    assert ocr_evidence_chars(mixed) > 0


def test_keyframe_failure_notes_are_idempotent():
    """失败留痕不能累积——重试几次就堆几行，卷面无法判断哪句是真的。"""
    import generate_video_keyframes as g

    src = "原有一句画面文字\n[关键帧失败] ValueError: 抽帧为空\n[关键帧失败] ValueError: 抽帧为空"
    assert g.failure_count(src) == 2
    clean = g.strip_failure_notes(src)
    assert clean == "原有一句画面文字"
    assert g.failure_count(clean) == 0
    # 清理是幂等的
    assert g.strip_failure_notes(clean) == clean


def test_has_video_stream_detects_audio_only(monkeypatch, tmp_path):
    """纯音频视频要能和「有画面但抽帧失败」分开。

    抖音音乐/图文类下载下来只有音频流，抽帧必定失败。标成 failed 会让它
    永远挂在失败里、每次重试都白跑；标 no_visual 才是终态。
    探测本身失败时返回 True——不能因为探测失误就判死一条有画面的视频。
    """
    import subprocess

    import generate_video_keyframes as g

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")

    class _R:
        def __init__(self, out):
            self.stdout = out

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: _R('{"streams":[{"codec_type":"audio"}]}'))
    assert g.has_video_stream(video) is False

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: _R('{"streams":[{"codec_type":"audio"},{"codec_type":"video"}]}'))
    assert g.has_video_stream(video) is True

    def _boom(*a, **k):
        raise FileNotFoundError("ffprobe 不在 PATH")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert g.has_video_stream(video) is True


def test_in_volume_where_asset_only_for_build():
    """素材层进卷只对建卷生效（R50，2026-12-08）。

    病根：asset 的判据是「读不出可核验正文」，此前 asset 不进卷，于是
    吉他六线谱、图表、操作演示这类「知识载体在画面里」的内容一旦被判进
    asset 就从知识库静默消失（实测 65 条真教程）。

    修法：asset 进 31 素材与图集卷，但**只对 build_kb 生效**。
    两个方向都必须锁住：
      - 默认口径含 asset → 质检/重写池/待办计数会给读不出正文的条目排队，
        守护永远做不完（12GB 显存上这就是灾难）；
      - build_kb 不含 asset → 素材再次消失，等于没修。
    """
    import sqlite3

    from core import store

    default = store.in_volume_where("")
    with_asset = store.in_volume_where("", include_asset=True)

    assert "asset" not in default, "默认口径（质检/待办）不能纳入 asset"
    assert "asset" in with_asset, "建卷口径必须纳入 asset，否则素材又消失"
    assert "core" in default and "review" in default, "主卷与弃权卷不能丢"

    # 别名要真的拼进去：写死 i. 在无别名的查询里会报 no such column
    assert "i.decision_layer" in store.in_volume_where("i")
    assert "i.decision_layer" not in default

    conn = sqlite3.connect(":memory:")
    # Q68（2026-12-10）：gone_at 已收进 in_volume_where 唯一口径，
    # 失效条目（取消收藏/被删）任何口径都不进卷——测试表必须带这一列，
    # 并显式验证失效条目被排除，防止口径回退。
    conn.execute("create table items(decision_layer text, decision_status text, gone_at text default '')")
    conn.executemany("insert into items values(?,?,?)", [
        ("core", "keep", ""), ("review", "hold", ""),
        ("asset", "keep", ""), ("excluded", "drop", ""),
        ("core", "keep", "2026-12-10T00:00:00+00:00"),  # 失效的 core/keep
    ])
    n_default = conn.execute(
        f"select count(*) from items where {default}").fetchone()[0]
    n_asset = conn.execute(
        f"select count(*) from items where {with_asset}").fetchone()[0]
    assert (n_default, n_asset) == (2, 3), (n_default, n_asset)
    conn.close()


def test_a17_form4_summary_is_not_evidence():
    """摘要不能当证据：只改 summary，判定结果必须完全不变。

    摘要也是模型生成的二手内容。把它算进 `body` 就是自证循环——模型先写
    「这讲了插件参数」，判定再读到「插件/参数」→ 结论成立，而真正可核验的
    证据可能一个字都没有。实测 115 条仅摘要含知识词（core 49 条）。
    """
    from core.decision_policy import decide

    base = _a17_row(title="日常记录", ocr_text="", transcript_text="",
                    media_kind="video", keyframe_status="done",
                    keep_status="keep", keep_score=5, keep_reason="",
                    cover_url="http://x")
    no_sum = decide({**base, "summary": ""})
    with_sum = decide({**base, "summary": "这是一篇教程，讲解设置与参数调整的方法与步骤"})
    assert (no_sum.layer, no_sum.status) == (with_sum.layer, with_sum.status)
    assert no_sum.reason_codes == with_sum.reason_codes


def test_a17_form4_domain_words_carry_knowledge_signal():
    """领域名词也算知识信号（词表只有通用教学词时，插件/和弦类教程被判无信号）。

    这批条目此前靠「摘要里写了插件二字」才进主卷，正是摘要自证的来源；
    补领域词后由真实证据支撑。同时验回归：泛词没被加进来（离谱/营养均衡）。
    """
    from core.decision_policy import (
        KNOWLEDGE_WORDS, LAYER_CORE, _has_knowledge_signal, decide,
    )

    assert _has_knowledge_signal("", "Waves 插件 参数 采样率")
    assert not _has_knowledge_signal("这件事有点离谱", "")
    for bad in ("谱", "安装", "压缩", "均衡"):
        assert bad not in KNOWLEDGE_WORDS, f"泛词 {bad} 会误伤日常句子"

    # 画面文字 354 字（插件界面）→ 有知识信号 → 主卷
    ocr = "Waves Vocal Rider 插件界面 参数 采样率 阈值 自动化 音量推子 " * 8
    d = decide(_a17_row(title="混音日记分享7", ocr_text=ocr, media_kind="video",
                        keyframe_status="done", keep_status="keep",
                        keep_score=6, keep_reason=""))
    assert (d.layer, d.status) == (LAYER_CORE, "keep"), (d.layer, d.status, d.reason_codes)
