# -*- coding: utf-8 -*-
"""R244（2026-12-18）：gone 机制接上采集侧 —— 「加回收藏自动恢复」变成真的。

背景（R243 十七项拍板第 2 项的 ②+③ 组合）：

- ② 承认抖音侧不做自动失效判定：抖音笔记的 md 是**档案**，取消收藏不删 md，
  所以「md 不在目录里 → 判失效」在抖音侧永远不成立（core/catalog.py 有完整
  说明）。离库存档区降级为**手动归档区**，文档/UI 明确标注。
- ③ 把 `unmark_gone` 接上采集侧：用户把收藏**加回来**时自动清 gone_at。

③ 之前是**假的承诺**：控制台写着「加回收藏自动恢复」，但 `unmark_gone`
零调用点。本文件锁住这条链路以后不许再退化。

可靠信号只有一个：采集侧这一轮在收藏夹里又看到了这条条目（seen 快照）。
本文件因此同时锁三件事：
  ① 宿主侧的恢复入口认这个快照（行为测试）；
  ② 两个 sync 入口都真的调用了它（防「改了一个漏一个」）；
  ③ 子项目采集器真的把快照吐出来（防「契约还在、产出没了」）。

另有一条防误杀守卫：`sync_gone`（全量比对判失效）在生产代码里必须零调用——
接上它就会重演 B站 411 条误杀（见 tests/test_catalog_platform_guard.py）。
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core import gone, store  # noqa: E402


# --------------------------------------------------------------------------
# 测试夹具
# --------------------------------------------------------------------------

def _seed(db: Path, uid: str, *, platform: str = "douyin") -> None:
    with store.connect(db) as conn:
        store.upsert_item(conn, {
            "uid": uid,
            "platform": platform,
            "native_id": uid.split(":", 1)[1],
            "title": "测试条目",
            "author": "a",
            "observed_at": "",
            "source_url": "",
            "bucket": "",
            "transcript_status": "ok",
            "transcript_len": 10,
            "note_path": "",
            "source": "collection",
            "media_kind": "",
            "image_urls": "",
            "ocr_text": "",
        })


def _mark_gone(db: Path, uid: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute("update items set gone_at='2026-12-10T10:58:09+00:00' where uid=?", (uid,))
    conn.commit()
    conn.close()


def _state(db: Path, uid: str) -> tuple[str, str, str, str]:
    """返回 (gone_at, decision_layer, decision_status, seq)。"""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "select gone_at, coalesce(decision_layer,'') l, coalesce(decision_status,'') s,"
            " coalesce(seq,0) q from items where uid=?", (uid,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return ("missing", "", "", "")
    return ((row[0] or ""), row[1], row[2], str(row[3]))


# --------------------------------------------------------------------------
# ① 快照解析（宿主侧唯一入口）
# --------------------------------------------------------------------------

def test_seen_uids_from_payload_builds_douyin_uids():
    payload = {"seen_aweme_ids": ["111", "douyin:222", "  ", None, 333,
                                  {"aweme_id": "444"}, ["nested"]]}
    assert gone.seen_uids_from_sync_payload(payload) == {
        "douyin:111", "douyin:222", "douyin:444",
    }


def test_seen_uids_from_payload_tolerates_missing_or_broken_payload():
    """子项目旧版本（没这个字段）或输出损坏时必须安静返回空集，不能抛。"""
    for payload in ({}, {"seen_aweme_ids": None}, {"seen_aweme_ids": "not-a-list"},
                    {"seen_aweme_ids": []}, None, "garbage"):
        assert gone.seen_uids_from_sync_payload(payload) == set()


# --------------------------------------------------------------------------
# ② 恢复行为（真库、真 SQL）
# --------------------------------------------------------------------------

def test_restore_clears_gone_for_recollected_item(tmp_path: Path):
    """用户把收藏加回来 → gone_at 被清掉，条目回到卷面。"""
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:111")
    _mark_gone(db, "douyin:111")
    assert _state(db, "douyin:111")[0] != ""

    with store.connect(db) as conn:
        restored = gone.restore_from_sync_payload(
            conn, {"seen_aweme_ids": ["111", "222"]})

    assert restored == ["douyin:111"]
    assert _state(db, "douyin:111")[0] == ""


def test_restore_does_not_touch_unseen_items(tmp_path: Path):
    """本轮没看到的失效条目**保持失效**——增量恢复，绝不做全量判失效。"""
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:111")
    _seed(db, "douyin:222")
    _mark_gone(db, "douyin:111")
    _mark_gone(db, "douyin:222")

    with store.connect(db) as conn:
        restored = gone.restore_from_sync_payload(conn, {"seen_aweme_ids": ["111"]})

    assert restored == ["douyin:111"]
    assert _state(db, "douyin:111")[0] == ""
    assert _state(db, "douyin:222")[0] != "", "没被采集侧看到的条目不许被恢复"


def test_restore_leaves_four_state_untouched(tmp_path: Path):
    """恢复只清 gone_at，不顺手改四态/归卷/摘要（避免顺手改了不该改的判定）。"""
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:111")
    _mark_gone(db, "douyin:111")
    conn = sqlite3.connect(db)
    conn.execute("update items set decision_layer='asset', decision_status='keep' where uid='douyin:111'")
    conn.commit()
    conn.close()
    before = _state(db, "douyin:111")

    with store.connect(db) as conn:
        gone.restore_from_sync_payload(conn, {"seen_aweme_ids": ["111"]})

    after = _state(db, "douyin:111")
    assert after[0] == "", "gone_at 应被清空"
    assert after[1:] == before[1:], "四态/seq 不该被恢复动作改动"


def test_restore_is_noop_without_seen_field(tmp_path: Path):
    """子项目没升级（无 seen 快照）时不得报错、不得动任何东西。"""
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:111")
    _mark_gone(db, "douyin:111")

    with store.connect(db) as conn:
        restored = gone.restore_from_sync_payload(conn, {"promoted_count": 3})

    assert restored == []
    assert _state(db, "douyin:111")[0] != ""


def test_restore_ignores_non_douyin_uid_prefix_duplication(tmp_path: Path):
    """快照里已带 douyin: 前缀的 id 不许被拼成 douyin:douyin:xxx。"""
    db = tmp_path / "catalog.sqlite3"
    _seed(db, "douyin:111")
    _mark_gone(db, "douyin:111")

    with store.connect(db) as conn:
        restored = gone.restore_from_sync_payload(conn, {"seen_aweme_ids": ["douyin:111"]})

    assert restored == ["douyin:111"]
    assert _state(db, "douyin:111")[0] == ""


# --------------------------------------------------------------------------
# ③ 链路在位：两个 sync 入口 + 采集器产出
# --------------------------------------------------------------------------

def test_both_sync_entrypoints_call_restore():
    """core/cli.py（knowledge.cmd sync）与 scripts/refresh_new_favorites.py
    （12:30/21:30 定时刷新）**都**必须接上恢复——只改一个就是漏。"""
    cli_src = (ROOT / "core" / "cli.py").read_text(encoding="utf-8")
    refresh_src = (ROOT / "scripts" / "refresh_new_favorites.py").read_text(encoding="utf-8")
    assert "gone.restore_from_sync_payload" in cli_src, "cmd_sync 未接 gone 恢复"
    assert "gone.restore_from_sync_payload" in refresh_src, "定时刷新未接 gone 恢复"


def test_collector_emits_seen_snapshot():
    """子项目采集器必须把「本轮看到的收藏 id」吐进 sync 摘要。

    这是宿主恢复链路的**唯一**数据来源：抖音 md 是档案（取消收藏不删 md），
    采集侧还会因账本命中跳过重新收藏的条目——宿主从文件系统拿不到收藏夹现状。
    """
    src = (ROOT / "douyin-favorites-to-knowledge" / "src" /
           "douyin_favorites_knowledge" / "cli.py").read_text(encoding="utf-8")
    assert "seen_aweme_ids" in src, "子项目 sync 摘要未暴露 seen_aweme_ids"
    # 四条输出路径都要带（list_drift / 无候选 / dry-run / 正式提交）
    assert src.count('**seen_field') >= 3, "seen 快照没进所有 summary 输出路径"


def test_collector_seen_snapshot_behaviour():
    """纯函数行为测试：去重、剔空、保持顺序。"""
    from douyin_favorites_knowledge.cli import _seen_aweme_ids
    assert _seen_aweme_ids([
        {"aweme_id": "1"}, {"aweme_id": "1"}, {"aweme_id": "2"},
        {"x": 1}, {"aweme_id": " 3 "}, {"aweme_id": ""},
    ]) == ["1", "2", "3"]
    assert _seen_aweme_ids([]) == []


def test_sync_gone_has_no_production_call_site():
    """`sync_gone` 是「拿 seen 全量比对判失效」——生产代码里必须零调用。

    接上它就会重演 B站 411 条误杀事故：抖音采集是增量滚动，只拿到前 N 条，
    把没抓到的老收藏全判成失效。见 tests/test_catalog_platform_guard.py。
    """
    hits = []
    for path in (ROOT / "core").rglob("*.py"):
        hits += [(path, "core")]
    for path in (ROOT / "scripts").rglob("*.py"):
        hits += [(path, "scripts")]
    offenders = []
    for path, _kind in hits:
        if path.name in {"backup_guard.py"}:
            continue
        text = path.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in text.splitlines()
                         if not ln.strip().startswith("#"))
        if "sync_gone(" in code and "def sync_gone" not in code:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"sync_gone 出现生产调用点（全量误杀风险）：{offenders}"


# --------------------------------------------------------------------------
# ④ ② 手动归档区：文档/UI 标注到位，且不再用「失效收藏」这个旧词
# --------------------------------------------------------------------------

def test_archive_is_labeled_manual_zone():
    """离库存档区必须标成「手动归档区」，并说清恢复路径（在抖音加回收藏）。"""
    vault_src = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    assert "手动归档区" in vault_src, "vault 侧未标注「手动归档区」"

    console_src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert "手动归档区" in console_src, "控制台侧未标注「手动归档区」"

    html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "手动归档区" in html, "控制台页面未标注「手动归档区」"


def test_old_term_failure_favorites_retired():
    """「失效收藏」是 R210 作废的旧词，与 vault 的「离库存档」同名不同义。

    同一事实只许一处表述——控制台里必须统一成「离库存档 / 已离库」。
    """
    html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "失效收藏" not in html, "控制台仍用旧词「失效收藏」，应统一为「离库存档」"
