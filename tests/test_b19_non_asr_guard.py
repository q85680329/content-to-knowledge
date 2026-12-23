"""B19：--rescan-clean 非 ASR 跳过门禁回归 + 负向测试。

入库时有意跳过幻觉检测的非 ASR 文本（B站字幕/公众号正文/通用文章），
halluc_note 含「跳过幻觉检测」；detect_text() 只按 platform 跳过文档平台，
不认 halluc_note。没有门禁时，rescan_clean 会把歌词/真实重复误升级 suspect
→ 触发隔离建卷（审查禁错清单 §7.14，实测 20 条）。

负向测试：同一文本去掉跳过备注后必须被升级，证明拦截来自门禁而非文本不触发。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.store import NON_ASR_SKIP_MARK, is_non_asr_skipped  # noqa: E402
from detect_hallucination import rescan_clean  # noqa: E402

SUSPECT_TEXT = "♪ 音乐 ♪\n♪ 音乐 ♪\n♪ 音乐 ♪"


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("create table items (uid text primary key, platform text)")
    conn.execute("create table transcripts (uid text primary key, text text, "
                 "chars integer, halluc_status text, halluc_note text, status text)")
    return conn


def test_is_non_asr_skipped_single_source():
    assert NON_ASR_SKIP_MARK == "跳过幻觉检测"
    assert is_non_asr_skipped("字幕文本，非 ASR 文本；相关性已过门禁，跳过幻觉检测")
    assert is_non_asr_skipped(None, "公众号公开正文补抓，跳过幻觉检测")
    assert not is_non_asr_skipped("复核通过（转录质量）：用户确认保留")
    assert not is_non_asr_skipped(None)


def test_rescan_clean_skips_non_asr_but_upgrades_plain():
    conn = _db()
    conn.executemany("insert into items values (?, ?)", [
        ("bilibili:non-asr", "bilibili"),
        ("bilibili:plain", "bilibili"),
    ])
    conn.executemany("insert into transcripts values (?, ?, ?, 'clean', ?, 'ok')", [
        ("bilibili:non-asr", SUSPECT_TEXT, len(SUSPECT_TEXT),
         "字幕文本，非 ASR 文本；相关性已过门禁，跳过幻觉检测"),
        ("bilibili:plain", SUSPECT_TEXT, len(SUSPECT_TEXT), "{}"),
    ])
    conn.commit()

    res = rescan_clean(conn)
    assert res["checked"] == 2
    assert res["skipped_non_asr"] == 1
    assert res["upgraded"] == 1  # 负向：去掉跳过备注后同一文本确实触发升级

    got = dict(conn.execute("select uid, halluc_status from transcripts").fetchall())
    assert got["bilibili:non-asr"] == "clean"
    assert got["bilibili:plain"] == "suspect"
    conn.close()


def test_rescan_clean_keeps_human_approval():
    """R260 人工终审保护不得被 B19 门禁破坏。"""
    conn = _db()
    conn.execute("insert into items values ('douyin:human', 'douyin')")
    conn.execute("insert into transcripts values (?, ?, ?, 'clean', ?, 'ok')",
                 ("douyin:human", SUSPECT_TEXT, len(SUSPECT_TEXT),
                  "复核通过（转录质量）：用户确认保留"))
    conn.commit()
    res = rescan_clean(conn)
    assert res["upgraded"] == 0
    assert res["skipped_human"] == 1
    assert res["skipped_non_asr"] == 0
    conn.close()
