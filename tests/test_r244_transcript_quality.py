# -*- coding: utf-8 -*-
"""R244（2026-12-18）：转录质量标记的「保留」出口 + 尾部 ASR 卡带清洗。

## 背景

用户反馈：「我想要的留着的，结果这样的问题怎么解决？」——控制台/云端面板的
「转录核查」行只给两个按钮：「通过·回主卷」（实际不回主卷）与「丢弃·不入库」
（**真的会丢**）。中间缺了「这条我留着，转录有瑕疵但内容没问题」这一档。

同时实测 `bilibili:BV1MG41127Po`「这样做PPT封面，肯定让领导眼前一亮！」：
正文 500 字是完整教程，尾部「读完了」×10 只占 53 字（9%），却因这个标记
被 build_kb 隔离进 29-待复核卷——**好内容被踢出主卷**。

本文件锁住两件事：
  ① keep_transcript 决策：只清转录质量标记，四态与摘要一律不动；
  ② trim_repeat_tail：只洗尾部复读，不删正文，护栏齐全。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import store  # noqa: E402
from core.hallucination import trim_repeat_tail  # noqa: E402


# --------------------------------------------------------------------------
# ① keep_transcript
# --------------------------------------------------------------------------

def _seed(db: Path) -> None:
    with store.connect(db) as conn:
        store.upsert_item(conn, {
            "uid": "douyin:999", "platform": "douyin", "native_id": "999",
            "title": "测试条目", "author": "a", "observed_at": "",
            "source_url": "", "bucket": "", "transcript_status": "ok",
            "transcript_len": 10, "note_path": "", "source": "collection",
            "media_kind": "", "image_urls": "", "ocr_text": "",
        })
        conn.execute("update items set decision_layer='asset',"
                     " decision_status='keep' where uid='douyin:999'")
        conn.execute("insert into transcripts (uid, platform, native_id, text,"
                     " chars, status, halluc_status, halluc_note)"
                     " values ('douyin:999','douyin','999','正文',2,'ok','suspect','x')")
        conn.execute("insert into summaries (uid, platform, native_id, summary,"
                     " status, faith_status, faith_note)"
                     " values ('douyin:999','douyin','999','摘要','ok','suspect','y')")
        conn.commit()


def _state(db: Path) -> tuple[str, str, str, str]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        t = conn.execute("select halluc_status, halluc_note from transcripts").fetchone()
        s = conn.execute("select faith_status from summaries").fetchone()
        i = conn.execute("select decision_layer, decision_status from items").fetchone()
    finally:
        conn.close()
    return (t["halluc_status"], t["halluc_note"] or "",
            s["faith_status"], f"{i['decision_layer']}/{i['decision_status']}")


def test_keep_transcript_clears_only_transcript_flag(tmp_path: Path, monkeypatch):
    import apply_review_decisions as ard

    db = tmp_path / "catalog.sqlite3"
    _seed(db)
    monkeypatch.setattr(ard, "DB", str(db))
    assert ard.apply_local("douyin:999", "keep_transcript") is True

    halluc, note, faith, layer = _state(db)
    assert halluc == "clean", "转录质量标记应被清掉"
    assert faith == "suspect", "摘要忠实度不该被动（这是只清转录标记的动作）"
    assert layer == "asset/keep", "四态不该被动（这条用户要留着）"
    assert store.is_human_approved(note), "备注必须带人工通过标记，否则复扫会冲销"


def test_keep_transcript_is_not_drop(tmp_path: Path, monkeypatch):
    """「保留」绝不能落成 drop——那会把用户想要的内容真丢掉。"""
    import apply_review_decisions as ard

    db = tmp_path / "catalog.sqlite3"
    _seed(db)
    monkeypatch.setattr(ard, "DB", str(db))
    ard.apply_local("douyin:999", "keep_transcript")
    conn = sqlite3.connect(db)
    try:
        keep_status = conn.execute("select keep_status from items").fetchone()[0]
    finally:
        conn.close()
    assert keep_status != "drop"


def test_unknown_decision_still_raises():
    """未知 decision 必须报错——绝不能落到 else 被当成 drop。"""
    import apply_review_decisions as ard
    try:
        ard.apply_local("douyin:999", "bogus")
    except ValueError:
        return
    raise AssertionError("未知 decision 应当抛 ValueError")


def test_three_surfaces_expose_keep_transcript():
    """三个出口都得有：落库脚本 / 本机控制台 / 云端面板。"""
    ard_src = (ROOT / "scripts" / "apply_review_decisions.py").read_text(encoding="utf-8")
    cs_src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    cloud_src = (ROOT / "admin-panel" / "index.html").read_text(encoding="utf-8")
    local_src = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "keep_transcript" in ard_src, "落库脚本没有这个决策"
    assert "keep_transcript" in cs_src, "本机控制台白名单没有它"
    assert "keep_transcript" in cloud_src, "云端面板没有「保留」按钮"
    assert "keep_transcript" in local_src, "本机控制台页面没有「保留」按钮"


# --------------------------------------------------------------------------
# ② 尾部 ASR 卡带清洗
# --------------------------------------------------------------------------

_HEAD = ("诸为正片来了咯。首先我们选择PPT中的不规则形状，绘制出一个直角三角形和两个不觌则四边形，"
         "把它们重叠在一起。接着全选它们。右键组合再按住CTRL加SHIFT键往右拖拉复制多一组，"
         "再把它进行垂直翻转以及水平翻载并移动到页面右下角。全选所有形状，右锵取消组，"
         "接着设置背景格式，把图片填充到背景里。所有形象设至无线条，换灯片背景填冲给形犯都加上一个外部阴影。")
_TAIL = ("读完读完了读了读好了读到了读到读得了读的读出来"
         "读完了读完了读完了读完了读完了读完了读完了读完了读完了读完了")


def test_trim_removes_tail_loop_and_keeps_content():
    cleaned, note = trim_repeat_tail(_HEAD + _TAIL)
    assert note, "尾部卡带应被识别"
    assert "换灯片背景填冲给形犯都加上一个外部阴影" in cleaned, "真内容被删了"
    assert not cleaned.endswith("读完了"), "复读残渣还在"
    assert len(cleaned) < len(_HEAD + _TAIL)


def test_trim_is_noop_on_normal_text():
    text = "这是一段正常的内容，没有卡带也没有循环，读完了就读完了。"
    cleaned, note = trim_repeat_tail(text)
    assert cleaned == text and note == ""


def test_trim_is_noop_on_short_text():
    """整条都是循环的短文本不动——删了等于删条目。"""
    assert trim_repeat_tail("读完了读完了读完了读完了读完了读完了读完了")[1] == ""


def test_trim_respects_keep_ratio():
    """尾部占比过大时不动（避免把大半正文删掉）。"""
    text = "内容" + "读完了" * 30
    cleaned, note = trim_repeat_tail(text)
    assert note == "" and cleaned == text


def test_clean_script_is_dry_run_by_default_and_requires_backup():
    src = (ROOT / "scripts" / "clean_asr_tail.py").read_text(encoding="utf-8")
    assert "REQUIRED_BACKUP_TAG" in src
    assert "拒绝写库" in src
    assert "--apply" in src
    # 默认（无 --apply）不得写库
    assert "if not args.apply:" in src
