"""R295：主页功能补齐的回归测试。

三件事各自独立可测：
① ``/api/home`` 的口径 —— 最近入库用 ``first_seen``（唯一真源），
   排除首次批量导入日；``total`` 不受 limit 截断。
② 「待归类条数」只有一处口径 —— 待归类页与主页磁贴必须同源同值。
③ 前端接线 —— 最近入库容器、档位构成区、模块裁剪开关都在 DOM 里，
   且模块键清单与 DOM 的 ``data-home-mod`` 一一对应。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import console_server as cs  # noqa: E402


# ── ① /api/home 的口径 ────────────────────────────────────────────────

def _mk_db(tmp_path: Path, rows: list[tuple]) -> Path:
    """造一个最小 items 表（first_seen / uid / platform / seq）。"""
    import sqlite3
    db = tmp_path / "cat.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("create table items (uid text primary key, platform text,"
                 " native_id text, title text, author text, observed_at text,"
                 " source_url text, bucket text, transcript_status text,"
                 " transcript_len integer default 0, note_path text, source text,"
                 " first_seen text, last_seen text, media_kind text,"
                 " image_urls text, ocr_text text, seq integer)")
    conn.execute("create table summaries (uid text primary key, status text,"
                 " summary text, value text)")
    for uid, first_seen, seq in rows:
        conn.execute("insert into items (uid, platform, native_id, title,"
                     " first_seen, last_seen, seq) values (?,?,?,?,?,?,?)",
                     (uid, "douyin", uid, "标题 " + uid, first_seen, first_seen, seq))
    conn.commit()
    conn.close()
    return db


def _ro_conn_for(db: Path):
    """造一个与 console_server._ro_conn 同形的只读连接（含 Row 工厂）。"""
    import sqlite3

    def _conn():
        c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        return c
    return _conn


def test_home_page_excludes_first_import_day(tmp_path, monkeypatch):
    """首次批量导入日不算"最近入库"——否则最近入库会变成一份导入清单。"""
    db = _mk_db(tmp_path, [
        ("a", "2026-12-03T06:00:00+00:00", 1),   # 导入日（基线）
        ("b", "2026-12-10T06:00:00+00:00", 2),
        ("c", "2026-12-12T06:00:00+00:00", 3),
    ])
    monkeypatch.setattr(cs, "_ro_conn", _ro_conn_for(db))
    out = cs.home_page(limit=10)
    uids = [r["uid"] for r in out["recent"]]
    assert "a" not in uids, "导入日的条目不该出现在最近入库里"
    assert uids[:2] == ["c", "b"], "应按 first_seen 倒序"


def test_home_page_total_is_not_truncated_by_limit(tmp_path, monkeypatch):
    """total 是真实总数，不受 limit 截断（否则显示条数比实际少）。"""
    rows = [("base", "2026-12-01T06:00:00+00:00", 0)]          # 导入日（基线）
    rows += [(f"u{i}", f"2026-12-{i + 2:02d}T06:00:00+00:00", i + 1)
             for i in range(12)]                                  # 之后 12 天各一条
    db = _mk_db(tmp_path, rows)
    monkeypatch.setattr(cs, "_ro_conn", _ro_conn_for(db))
    out = cs.home_page(limit=3)
    assert len(out["recent"]) == 3
    assert out["new_total"] == 12, "new_total 必须是不受 limit 影响的真实总数"


def test_home_page_uses_first_seen_not_last_seen(tmp_path, monkeypatch):
    """判据必须是 first_seen：last_seen 每次采集都刷新，用它排序会天天
    刷出同一批老条目。"""
    db = _mk_db(tmp_path, [
        ("old", "2026-12-10T06:00:00+00:00", 1),
        ("new", "2026-12-12T06:00:00+00:00", 2),
    ])
    monkeypatch.setattr(cs, "_ro_conn", _ro_conn_for(db))
    out = cs.home_page(limit=10)
    assert out["recent"][0]["uid"] == "new"
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    body = src.split("def home_page(")[1].split("\ndef ")[0]
    sql = body.split('"""')[0] + body.split('"""')[-1]
    assert "last_seen" not in sql, "home_page 的 SQL 不得用 last_seen 判据"


def test_home_page_does_not_write_db(tmp_path, monkeypatch):
    """只读接口：不得对生产库执行任何写操作。"""
    db = _mk_db(tmp_path, [("a", "2026-12-10T06:00:00+00:00", 1)])
    monkeypatch.setattr(cs, "_ro_conn", _ro_conn_for(db))
    cs.home_page(limit=5)
    import sqlite3
    conn = sqlite3.connect(db)
    assert conn.execute("select count(*) from items").fetchone()[0] == 1
    conn.close()


# ── ② 待归类条数只有一处口径 ──────────────────────────────────────────

def test_unclassified_total_is_file_count_not_limit_capped(tmp_path, monkeypatch):
    """待归类页的 total 必须是**文件总数**，不能被 limit 截断。

    R295 前 total 用的是 ``len(rows)``，rows 受 limit 截断 →
    limit=1 时报 1，实际目录里有 33 个文件 → 主页磁贴与待归类页会显示
    两个不同的数（禁错清单 §二：重复计数）。
    """
    d = tmp_path / "10-知识库" / "02-待判断" / "待归类"
    d.mkdir(parents=True)
    for i in range(3):
        (d / f"n{i}.md").write_text(
            f'---\nuid: "u{i}"\ntitle: "t{i}"\n---\n正文', encoding="utf-8")
    monkeypatch.setattr(cs, "_vault_root", lambda: tmp_path)
    out = cs.unclassified_page(limit=1)
    assert out["total"] == 3, "total 必须是文件总数，不能被 limit 截断"
    assert len(out["rows"]) == 1, "rows 仍受 limit 约束（分页语义）"


def test_home_page_and_unclassified_page_share_same_count(tmp_path, monkeypatch):
    """主页磁贴与待归类页必须报同一个数。"""
    d = tmp_path / "10-知识库" / "02-待判断" / "待归类"
    d.mkdir(parents=True)
    for i in range(4):
        (d / f"n{i}.md").write_text(
            f'---\nuid: "u{i}"\ntitle: "t{i}"\n---\n正文', encoding="utf-8")
    monkeypatch.setattr(cs, "_vault_root", lambda: tmp_path)
    unc = cs.unclassified_page(limit=200)["total"]
    assert cs.home_page(limit=1)["unclassified"] == unc


# ── ③ 前端接线 ────────────────────────────────────────────────────────

def _panel() -> str:
    return (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")


def test_homepage_has_recent_list_and_tier_bar():
    panel = _panel()
    for pat in ('id="recentList"', 'id="recentMeta"', 'id="heroTiers"',
                'id="heroTodoNum"', "async function loadHome()"):
        assert pat in panel, f"主页缺少 {pat}"


def test_homepage_module_keys_match_dom():
    """外观面板的模块键必须与 DOM 里的 data-home-mod 一一对应。

    对不上就会出现"勾了没反应"或"隐藏了却没开关"的空转设置。
    """
    panel = _panel()
    keys = set(re.findall(r'data-home-mod="([a-z]+)"', panel))
    m = re.search(r"const HOME_MOD_KEYS = \[([^\]]+)\]", panel)
    assert m, "缺少 HOME_MOD_KEYS 清单"
    listed = set(re.findall(r"'([a-z]+)'", m.group(1)))
    assert keys == listed, (
        f"DOM 的 data-home-mod {sorted(keys)} 与 HOME_MOD_KEYS {sorted(listed)} 不一致")


def test_homepage_module_off_style_and_apply_exist():
    panel = _panel()
    assert ".home-mod.off { display: none !important; }" in panel
    assert "function apHomeModsApply()" in panel
    assert "apHomeModsApply();" in panel, "改外观后必须重新应用模块可见性"


def test_qtile_navigation_is_wired():
    """命令条磁贴必须真的能跳页签（否则点了没反应）。"""
    panel = _panel()
    assert ".qtile[data-goto]" in panel
    assert "switchTab(t.dataset.goto)" in panel


def test_hero_tier_bar_has_no_duplicate_numbers():
    """档位构成条只表达比例，不重复下方卡片里的条数（同一事实两处表述）。"""
    panel = _panel()
    i = panel.index("id=\"heroTiers\"")
    js = panel[panel.index("const tierBox = $('#heroTiers')"):]
    js = js[:js.index("\n  renderCoverage();")]
    assert "t.v" in js and "width:" in js, "构成条应按比例渲染"
    assert "num(t.v)" not in js, "构成条不得再写一遍条数"


# ── ④ H5：vault 索引缓存并发只扫一次（R297） ─────────────────────────

def test_vault_index_cache_has_lock(monkeypatch):
    """守卫：读—扫—写必须同锁。故意去掉锁时本测试应报红。"""
    import inspect
    src = inspect.getsource(cs._vault_index)
    assert "_vault_index_lock" in src and "with _vault_index_lock" in src
    # 双检不能少：等锁期间可能已被别的线程填好
    assert src.count("if cached and now - cached[0] < _VAULT_INDEX_TTL") == 2


def test_vault_index_concurrent_cold_start_scans_once(tmp_path, monkeypatch):
    """并发首访：8 个线程同时冷启动，只应扫一次 vault。"""
    import threading
    import time

    calls: list[int] = []
    barrier = threading.Barrier(8)

    def fake_root():
        calls.append(1)
        time.sleep(0.05)          # 放大扫描窗口，让竞态稳定暴露
        d = tmp_path / "vault"
        d.mkdir(exist_ok=True)
        (d / "a.md").write_text('uid: "u1"\n', encoding="utf-8")
        return d

    monkeypatch.setattr(cs, "_vault_root", fake_root)
    monkeypatch.setattr(cs, "_VAULT_INDEX_CACHE", None)
    monkeypatch.setattr(cs, "_VAULT_INDEX_TTL", 600.0)

    results: list[dict] = []

    def worker():
        barrier.wait()
        results.append(cs._vault_index())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(results) == 8
    assert len(calls) == 1, f"并发冷启动扫了 {len(calls)} 次，应为 1"
    assert all(r.get("u1") == "a.md" for r in results)


def test_vault_index_failure_caches_empty(monkeypatch):
    """vault 不可用要缓存空结果，避免每个请求都重试全量扫描。"""
    calls: list[int] = []

    def boom():
        calls.append(1)
        raise RuntimeError("vault missing")

    monkeypatch.setattr(cs, "_vault_root", boom)
    monkeypatch.setattr(cs, "_VAULT_INDEX_CACHE", None)
    assert cs._vault_index() == {}
    assert cs._vault_index() == {}
    assert len(calls) == 1
