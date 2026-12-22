"""审查禁错清单的回归测试（R243，2026-12-18）。

为什么需要这个文件：
R242 审计里我自查出**两条误判**（双链悬空、附件孤儿），根因都是
「没按本项目真实口径检查」。修法不是"以后小心"，而是把正确口径写成
机器检查（scripts/audit_guardrails.py）+ 本测试锁住这些检查的行为。

测试目标：
  1. guardrails 的每个 G 检查项都能真实执行，不抛异常。
  2. 关键不变量在当前生产库上成立（防回归）。
  3. 三类链接目标分别可判定（笔记 alias / 概念页 / 附件）——这是 R242 误判的根因。
  4. 标题截断用卷文件口径（8.5%），不是原标题省略号口径，也不是
     "库内 title 直接调 short_title" 的错误口径（75.7%）。
"""

from __future__ import annotations

import importlib.util
import io
import contextlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_guardrails():
    """加载 scripts/audit_guardrails.py（用 importlib，避免脚本名冲突）。"""
    path = ROOT / "scripts" / "audit_guardrails.py"
    assert path.exists(), f"缺文件 {path}"
    spec = importlib.util.spec_from_file_location("_ag_under_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ag():
    return _load_guardrails()


@pytest.fixture(scope="module")
def results(ag):
    """跑一次 guardrails，返回 RESULTS 列表。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ag.main()
    return ag.RESULTS


# ---------------------------------------------------------------- 1. 基本健壮性


def test_guardrails_executes_without_exception(results):
    assert results, "guardrails 没有产出任何检查结果"
    assert all(len(r) == 3 for r in results), "RESULTS 每项必须是 (name, status, detail) 三元组"


def test_no_fail_in_current_baseline(results):
    """当前生产库上不应有 FAIL（口径不变量被破坏会在这里报红）。"""
    fails = [r for r in results if r[1] == "FAIL"]
    assert not fails, f"存在 FAIL：{fails}"


def test_expected_checks_present(results):
    """核心不变量必须都在，防止误删检查项。"""
    names = " ".join(r[0] for r in results)
    for key in (
        "uid 唯一", "四态零未分流", "进卷口径单一来源",
        "复核队列/转录质量双队列独立", "vault 真身路径正确",
        "vault 笔记 uid 全对齐", "概念页双链零悬空",
        "附件 wiki 引用全命中", "标题截断",
    ):
        assert key in names, f"检查项缺失：{key}"


# ---------------------------------------------------------------- 2. 关键不变量


def test_four_states_cover_all_items(ag):
    """四态合计必须等于 items 总数（零未分流）。"""
    import sqlite3

    conn = sqlite3.connect(f"file:{ag.DB}?mode=ro", uri=True)
    try:
        tot = conn.execute("select count(*) from items").fetchone()[0]
        acc = conn.execute(
            """select count(*) from items
               where decision_layer is not null and decision_status is not null"""
        ).fetchone()[0]
    finally:
        conn.close()
    assert tot == acc, f"未分流 {tot - acc} 条"


def test_items_uid_unique(ag):
    import sqlite3

    conn = sqlite3.connect(f"file:{ag.DB}?mode=ro", uri=True)
    try:
        n = conn.execute("select count(*) from items").fetchone()[0]
        d = conn.execute("select count(distinct uid) from items").fetchone()[0]
    finally:
        conn.close()
    assert n == d, f"items uid 不唯一：{n} 行 / {d} distinct"


def test_in_volume_where_is_single_source(ag):
    """进卷口径必须走 store.in_volume_where，不得出现第二套算法。"""
    import sqlite3

    from core import store

    conn = sqlite3.connect(f"file:{ag.DB}?mode=ro", uri=True)
    try:
        iv = conn.execute(
            f"select count(*) from items i "
            f"where {store.in_volume_where('i', include_asset=True)}"
        ).fetchone()[0]
    finally:
        conn.close()
    assert iv > 0, "进卷数不应为 0"


# ---------------------------------------------------------------- 3. 三类链接目标


def test_three_link_target_kinds_are_distinguishable(ag):
    """R242 误判根因：三类链接目标混在一起判。

    正确做法：笔记 alias / 概念页标题 / 附件实物，三类分别解析后
    概念页双链未解析数应为 0。
    """
    import sqlite3

    conn = sqlite3.connect(f"file:{ag.DB}?mode=ro", uri=True)
    try:
        vault = ag.vault_path()
        notes = list((vault / "10-知识库" / "01-收藏").rglob("*.md"))
        assert notes, "vault 01-收藏 下没有笔记"

        alias_map, no_map = set(), set()
        # R280：与 scripts/audit_guardrails.py 的 G7 判据同源——概念页条目
        # 双链也指向 02-待判断（弃权区，no 形如 30-5241），只扫 01-收藏会
        # 把合法链接误判为悬空。两处必须同步，否则 selfcheck 与 pytest 分裂。
        entry_notes = list(notes)
        abstain_dir = vault / "10-知识库" / "02-待判断"
        if abstain_dir.exists():
            entry_notes.extend(abstain_dir.rglob("*.md"))
        for p in entry_notes:
            h = ag.read_head(p, 1500)
            m = re.search(r"^aliases:\s*\[(.*?)\]", h, re.M)
            if m:
                alias_map.update(re.findall(r'"([^"]+)"', m.group(1)))
            m2 = re.search(r'^no:\s*"?([^"\n]+)"?', h, re.M)
            if m2:
                no_map.add(m2.group(1).strip())

        concept_titles = set()
        concept_files = list((vault / "10-知识库" / "04-概念").rglob("*.md"))
        for cf in concept_files:
            h = ag.read_head(cf, 1500)
            m = re.search(r'^title:\s*"?([^"\n]+)"?', h, re.M)
            if m:
                concept_titles.add(m.group(1).strip())
            concept_titles.add(cf.stem)

        link_re = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
        unresolved = []
        for cf in concept_files:
            for m in link_re.finditer(cf.read_text(encoding="utf-8", errors="ignore")):
                tgt = m.group(1).strip()
                if tgt in alias_map or tgt in no_map:
                    continue
                if tgt in concept_titles:
                    continue
                unresolved.append((cf.name, tgt))
    finally:
        conn.close()

    assert not unresolved, (
        f"概念页双链未解析 {len(unresolved)} 条：{unresolved[:5]}；"
        f"先确认目标是否属第三类（笔记 alias / 概念页标题 / 其他）"
    )


def test_attachment_wiki_refs_hit_physical_files(ag):
    """附件用 wiki 语法 ![[...]] 引用，必须命中 vault 根级 99-附件 实物。"""
    vault = ag.vault_path()
    att_root = vault / "99-附件"
    assert att_root.exists(), f"附件目录不存在：{att_root}（注意在 vault 根级，不在 10-知识库 下）"

    files_rel = {
        str(p.relative_to(att_root)).replace("\\", "/") for p in att_root.rglob("*") if p.is_file()
    }
    files_base = {Path(f).name for f in files_rel}

    notes = list((vault / "10-知识库" / "01-收藏").rglob("*.md"))
    emb = re.compile(r"!\[\[([^\]|#]+)")
    targets = set()
    for p in notes:
        for m in emb.finditer(p.read_text(encoding="utf-8", errors="ignore")):
            targets.add(m.group(1).strip())

    assert targets, "没有解析出任何附件 wiki 引用"
    miss = [t for t in targets if t not in files_rel and t.split("/")[-1] not in files_base]
    assert not miss, f"附件引用未命中 {len(miss)} 个：{miss[:5]}"


# ---------------------------------------------------------------- 4. 截断口径


def test_title_truncation_uses_volume_file_caliber(ag):
    """截断率必须用卷文件口径（`### 编号｜标题` 行）。

    R245 批次 6（2026-12-18）：short_title 上限 80→150，实测 **1.3%**（53/4093）；
    R242 旧基线 8.5%（347/4093）是 80 字上限下的数字，**已作废**。
    断言跟随事实改区间，不是把新数字塞回旧口径。

    两个错误口径（都曾出现）：
      · items.title 含省略号 → 0.4%（原始数据特征，不是截断）
      · 库内 title 直接调 short_title → 75.7%（未剥话题标签，量级错一个数量级）
    """
    vol_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted((ROOT / "ima-export").glob("*.md"))
    )
    heads = re.findall(r"^### \d+-\d+｜(.+)$", vol_text, re.M)
    assert heads, "没解析到卷内标题行（卷格式变了？）"
    trunc = [h for h in heads if h.rstrip().endswith("…") or h.rstrip().endswith("...")]
    pct = len(trunc) / len(heads) * 100
    # R245：80→150 字后实测 1.3%；保留 0.3%~5% 区间，过大说明上限又被改回去了
    assert 0.3 < pct < 5, f"截断率 {pct:.1f}% 偏离 R245 基线 1.3%（上限 150），口径可能变了"
