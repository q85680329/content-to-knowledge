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
    assert rows[0] == "| | |"
    assert any("作者" in r for r in rows)

    # 并列项用「· 」而不是 "- "（ima 会剥掉列表符号）
    items = bullet_list(["第一条", "第二条"])
    # R31：并列短项压成一行，不再每项占两行
    assert items[0] == "· 第一条　· 第二条"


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
    assert len(out) <= 81 and out.endswith("…")
    assert short_title("短标题") == "短标题"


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
    """L1 原文照录不改字；纯英文不误伤；装饰单字不凑导读。"""
    from core.textutil import ocr_lead
    from core.ocr_shape import render_ocr

    plain = ("广西师范大学出放社\n释义：\n"
             "应如观水中月般，看透世间幻象、不执着于表象；\n"
             "面对如松风般的无常与扰动，不生嗔怨，保持内心平和、豁达接纳。\n"
             "摘自《大唐大安国寺故大德净觉师塔铭》")
    body, _ = render_ocr(plain, 1)
    assert body == plain  # L1 逐行照录，OCR 错字是证据，不自动纠
    assert "UNSTOPPABLI" in ocr_lead(
        "UNSTOPPABLI\nRANGEDRIGONM\n32330\nMLLO\nUTOPIA")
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


def test_bullet_list_compact():
    """并列短项压成一行，避免一条收藏被拉成几十行。"""
    from core.md_design import bullet_list

    out = bullet_list(["短项甲", "短项乙", "短项丙"])
    assert len(out) == 2 and "　" in out[0] and out[0].count("·") == 3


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
