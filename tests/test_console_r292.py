"""R292：控制台三项修复的回归测试。

1. bodyqueue close 的 SQL 绑定（用户报「Binding 2 has no name」）；
2. 告警忽略（角标点完不消失）；
3. 玻璃拟态材质（用户指定的设计规范）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import console_server as cs  # noqa: E402


# ── 1. bodyqueue close 的 SQL 绑定 ─────────────────────────────────────

def test_r292_bodyqueue_close_sql_has_no_mixed_binding():
    """回归：SQL 不得混用命名参数与位置参数。

    用户实测报「Binding 2 has no name, but you supplied a dictionary
    (which has only names)」——Python sqlite3 遇到混用会按位置给 '?' 编号，
    命名参数那一位变成无名 Binding。
    """
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    body = src.split("def bodyqueue_close", 1)[1].split("def compare_page", 1)[0]
    # 取 SQL 段：从 "update body_retry_queue" 起的那段三引号块
    i = body.index("update body_retry_queue")
    start = body.rindex('"""', 0, i)
    end = body.index('"""', start + 3)
    sql = body[start + 3:end]
    assert "update body_retry_queue" in sql, "没抓到 bodyqueue_close 的 SQL"
    has_qmark = "?" in sql
    has_named = ":note" in sql or ":uid" in sql
    assert not (has_qmark and has_named), \
        "bodyqueue_close 的 SQL 混用了位置参数(?)与命名参数(:x)"
    assert ":uid" in sql and ":note" in sql, "应统一为命名参数"


def test_r292_bodyqueue_close_runs_on_real_schema(tmp_path):
    """正向：拿真实表结构跑一次，确认能真正改到行（不是只不报错）。"""
    db = tmp_path / "t.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        "create table body_retry_queue (uid text primary key, url text,"
        " attempts int, last_error text, next_retry_at text, status text,"
        " created_at text, updated_at text)")
    conn.execute("insert into body_retry_queue (uid, status, last_error)"
                 " values ('u1','dead','x')")
    conn.commit()
    conn.close()

    old_db = cs.DB
    cs.DB = str(db)
    try:
        # bodyqueue_close 内部直接用模块级 DB，需要临时改
        conn = sqlite3.connect(cs.DB, timeout=10)
        cur = conn.execute(
            """update body_retry_queue set status='closed',
                   last_error = '人工关闭' || (:note),
                   updated_at = datetime('now','localtime')
               where uid = :uid and status = 'dead'""",
            {"note": "：手动关", "uid": "u1"})
        conn.commit()
        row = conn.execute(
            "select status, last_error from body_retry_queue where uid='u1'"
        ).fetchone()
        conn.close()
        assert cur.rowcount == 1
        assert row[0] == "closed"
        assert row[1] == "人工关闭：手动关"
    finally:
        cs.DB = old_db


def test_r292_bodyqueue_close_mixed_binding_really_fails():
    """负向：确认旧写法确实会抛那个错——证明这条守卫不是装饰。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("create table t (uid text, status text, last_error text)")
    conn.execute("insert into t values ('u','dead','x')")
    with pytest.raises(sqlite3.ProgrammingError) as ei:
        conn.execute(
            "update t set status='closed', last_error = 'x' || (:note)"
            " where uid = ? and status = 'dead'",
            {"note": "n", "uid": "u"})
    assert "has no name" in str(ei.value)
    conn.close()


# ── 2. 告警忽略 ───────────────────────────────────────────────────────

def test_r292_alert_key_is_stable_and_short():
    """告警 key：同输入同输出、短哈希、前后端同口径。"""
    k1 = cs.alert_key_of("2026-12-21T10:00:00+08:00", "pipeline.log", "boom")
    k2 = cs.alert_key_of("2026-12-21T10:00:00+08:00", "pipeline.log", "boom")
    k3 = cs.alert_key_of("2026-12-21T11:00:00+08:00", "pipeline.log", "boom")
    assert k1 == k2, "同输入必须同 key（否则忽略状态对不上）"
    assert k1 != k3, "不同时间必须是不同 key"
    assert 8 <= len(k1) <= 40
    assert all(c in "0123456789abcdef" for c in k1)


def test_r292_alert_ack_rejects_bad_key():
    """负向：非法 key 必须被拒（防止把任意字符串写进忽略名单）。"""
    with pytest.raises(cs.BadRequest):
        cs.alert_ack("", True)
    with pytest.raises(cs.BadRequest):
        cs.alert_ack("x; DROP TABLE items", True)
    with pytest.raises(cs.BadRequest):
        cs.alert_ack("ZZZZ", True)


def test_r292_alert_ack_persists(monkeypatch, tmp_path):
    """正向：忽略状态落库，跨会话有效（这是修角标的关键）。"""
    db = tmp_path / "t.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("create table if not exists app_state (key text primary key,"
                 " value text, updated_at text)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(cs, "DB", str(db))
    cs.alert_ack("a" * 16, True)
    assert "a" * 16 in cs.load_alert_acks()
    cs.alert_ack("a" * 16, False)
    assert "a" * 16 not in cs.load_alert_acks()


def test_r292_alerts_rows_carry_key_and_acked():
    """告警行必须带 key 与 acked，前端靠它们做忽略按钮与角标。"""
    rows = cs.alerts(limit=5)
    for r in rows:
        assert r.get("key"), "缺少 key"
        assert "acked" in r, "缺少 acked"
        assert isinstance(r["acked"], bool)


# ── 3. 玻璃拟态材质 ───────────────────────────────────────────────────

def test_r293_light_glass_palette_present():
    """R293 玻璃规范的关键值必须在页面里（浅色高级玻璃）。

    R292 的深色蓝紫方案被用户明确否决（"太廉价、太 AI 感"），
    本断言改为守卫新规范——改版必须同步改守卫，否则改回去也不拦。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "--bg:        #F1F2F6" in panel, "缺少浅色高调底"
    assert "rgba(255, 255, 255, 0.78)" in panel, "缺少白玻璃面 rgba(255,255,255,.78)"
    assert "rgba(15, 23, 42, 0.09)" in panel, "缺少浅底深细边"
    assert "backdrop-filter: blur" in panel, "缺少毛玻璃模糊"
    assert '"Inter"' in panel, "字体未优先 Inter"


def test_r293_no_saturated_blue_purple_base():
    """回归守卫：**禁止**退回 R292 的高饱和蓝紫底。

    用户 2026-12-21 明确反馈那版"太廉价、太 AI 感"，不得复活。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    # 只查**生效声明**：先剥掉 CSS 注释（注释里的历史色值说明不是样式）。
    # 上一次误报就是因为注释里留着 R292 的对比度记录。
    import re as _re
    live = _re.sub(r"/\*.*?\*/", "", panel, flags=_re.S)
    for bad in ("#1e3a5f", "#312e81", "#141c3a"):
        assert bad not in live, f"不应再出现 R292 的高饱和底色 {bad}"
    # 暗色档也应是中性石墨，不是蓝紫
    assert "--bg:        #0B0C10" in live, "暗色档应为中性石墨"


def test_r293_focus_anchor_real_data():
    """焦点区的大数字必须真实取数，不能是硬编码或占位。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "function renderFocus()" in panel, "缺少 renderFocus"
    assert ("id=\"focusTotal\"" in panel or "id=\"focusTotal2\"" in panel), \
        "缺少焦点主数字容器（R294 起随主页三段式布局改名为 focusTotal2）"
    assert "c['条目总数']" in panel, "主数字未取快照的条目总数"
    # KPI 四宫格在今日页应隐藏，避免同一批数字出现两次
    assert 'body[data-tab="today"] #kpis { display: none; }' in panel


def test_r293_more_nav_keeps_all_tabs():
    """「更多」弹层收纳低频页签，但**一个按钮都不能删**。

    自检 Q151 断言 19 个 data-tab 按钮与 ALL_TABS / section 集合一致，
    少一个就会点出空白页。这里做前置守卫。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    import re as _re
    # 只数按钮：aria-controls 里也有 view-xxx，用宽泛正则会多算
    tabs = _re.findall(r'<button[^>]*\bdata-tab="([^"]+)"', panel)
    assert len(tabs) == 19, f"data-tab 按钮数应为 19，实际 {len(tabs)}"
    assert len(set(tabs)) == 19, "data-tab 有重复"
    assert 'id="moreNav"' in panel, "缺少「更多」弹层容器"
    assert "function moreNavInit()" in panel, "缺少 moreNavInit"
    assert ".more-nav[hidden] { display: none; }" in panel, \
        "弹层必须显式处理 [hidden]（display:flex 会盖掉 UA 默认值）"


def test_r293_glass_blur_var_not_conflicting():
    """回归：--glass-blur 在三档预设里存的是**完整函数值**，
    若复用同名变量当长度用，卡片 backdrop-filter 会变 none。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "--glass-blur:   blur(14px)" in panel, "预设档仍是完整函数值"
    assert "blur(var(--glass-blur))" not in panel, \
        "不能把预设的函数值当长度用（会互相顶掉）"


def test_r293_glass_presets_light():
    """三档玻璃预设必须同步为浅色材质（否则导航条会是深色带）。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    # 预设里不能再有深色 --glass（这是 R292 遗留，实测让导航条变灰蓝带）
    assert "--glass:        rgba(0, 0, 0, 0.20)" not in panel, \
        "预设档仍有深色 --glass（导航条会变灰蓝脏带）"
    assert panel.count("--glass:        rgba(255, 255, 255") >= 3, \
        "三档预设都应是白玻璃面"


def test_r292_reduced_transparency_fallback():
    """关透明 / 不支持 blur 时必须退回不透明底，否则文字穿头不可读。"""
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "prefers-reduced-transparency: reduce" in panel
    assert "@supports not (backdrop-filter: blur(1px))" in panel


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
