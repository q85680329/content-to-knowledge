# -*- coding: utf-8 -*-
"""导入即分类（R32/Q190）回归测试。

验收点：
- 办公/商业两类可见分类按规则命中：PPT→办公，饮料/零售→商业；
- design 非办公信号仍归「设计与影像」，不把所有设计都打成办公；
- 判不出返回 None，不硬塞主题；
- tag_one 只写 intent_source + topic_entries，on conflict 幂等，不碰四态；
- dry_run 全程不写库。
"""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


tt = _load("tag_topics")


# ---------------- topic_for 纯函数 ----------------

def test_office_ppt_maps_to_office_topic():
    topic, cls = tt.topic_for("20套PPT模板（每套40页），免费下载", "顶尖PPT模板分享")
    assert topic == "办公与演示"


def test_office_design_area_not_hijacked():
    # 纯摄影/修图属 design 但无办公信号，应留「设计与影像」
    topic, cls = tt.topic_for("人像摄影构图与修图技巧", "光影与机位")
    assert topic == "设计与影像"


def test_business_beverage_maps_to_business_topic():
    topic, cls = tt.topic_for("Q3饮料大盘复盘｜无糖即饮茶逆势增长", "元气森林 东鹏饮料")
    assert topic == "商业与零售"


def test_business_retail_maps_to_business_topic():
    topic, cls = tt.topic_for("沃尔玛CEO的演讲，戳中当下的零售", "商超 门店 渠道")
    assert topic == "商业与零售"


def test_unjudged_returns_none_without_forcing():
    topic, cls = tt.topic_for("随便一句话没有领域信号", "")
    assert topic is None


def test_ai_still_maps_to_ai_topic():
    topic, cls = tt.topic_for("Gemini 设置全局 Prompt 技巧", "提示词")
    assert topic == "AI 与效率"


# ---------------- tag_one 写库 / 幂等 / dry_run ----------------

def _mini_db(tmp_path: Path) -> sqlite3.Connection:
    """最小库：topics + items + topic_entries，够 tag_one 用。"""
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.row_factory = sqlite3.Row
    conn.execute("create table topics(id integer primary key, name text, aliases text, keywords text, desc text)")
    conn.execute("create table items(uid text primary key, title text, intent_source text default '')")
    conn.execute("""create table topic_entries(
        uid text primary key, topic_id integer, score real, reason text, assigned_at text)""")
    for i, n in enumerate(["AI 与效率", "设计与影像", "办公与演示", "商业与零售"], 1):
        conn.execute("insert into topics(id,name,aliases,keywords,desc) values(?,?,'','','')", (i, n))
    conn.execute("insert into items(uid,title) values('u1','PPT模板')")
    conn.commit()
    return conn


def test_tag_one_writes_intent_and_topic(tmp_path: Path):
    conn = _mini_db(tmp_path)
    res = tt.tag_one(conn, "u1", "20套PPT模板", "演示文稿版式", dry_run=False)
    assert res["topic"] == "办公与演示"
    row = conn.execute("select intent_source from items where uid='u1'").fetchone()
    assert row[0] in ("matched", "default")
    tid = conn.execute("select topic_id from topic_entries where uid='u1'").fetchone()[0]
    assert tid == 3  # 办公与演示
    conn.close()


def test_tag_one_idempotent_overwrite(tmp_path: Path):
    conn = _mini_db(tmp_path)
    tt.tag_one(conn, "u1", "20套PPT模板", "演示", dry_run=False)
    tt.tag_one(conn, "u1", "Q3饮料大盘复盘", "无糖即饮茶", dry_run=False)  # 改成商业
    assert conn.execute("select count(*) from topic_entries where uid='u1'").fetchone()[0] == 1
    assert conn.execute("select topic_id from topic_entries where uid='u1'").fetchone()[0] == 4
    conn.close()


def test_tag_one_dry_run_no_write(tmp_path: Path):
    conn = _mini_db(tmp_path)
    res = tt.tag_one(conn, "u1", "20套PPT模板", "演示", dry_run=True)
    assert res["topic"] == "办公与演示" and res["written"] is False
    assert conn.execute("select count(*) from topic_entries").fetchone()[0] == 0
    assert conn.execute("select intent_source from items where uid='u1'").fetchone()[0] == ""
    conn.close()


def test_missing_topic_raises_clear_error(tmp_path: Path):
    conn = _mini_db(tmp_path)
    conn.execute("delete from topics where name='办公与演示'")
    conn.commit()
    with pytest.raises(ValueError, match="办公与演示"):
        tt.tag_one(conn, "u1", "20套PPT模板", "演示", dry_run=False)
    conn.close()
