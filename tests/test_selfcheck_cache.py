"""F5 阶段 1：全量自检签名缓存的回归测试（R224，2026-12-17）。

覆盖：命中条件、非全绿不写、签名变化失效、--force 绕过读、原子写、--fast 不缓存。
纯单测：自造临时缓存与假 results，不碰生产库、不跑全量自检。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import selfcheck as sc  # noqa: E402

PASS, FAIL, WARN = sc.PASS, sc.FAIL, sc.WARN


@pytest.fixture
def cache_path(tmp_path, monkeypatch):
    p = tmp_path / ".selfcheck_last.json"
    monkeypatch.setattr(sc, "CACHE_FILE", p)
    return p


def _rows(*triples):
    return list(triples)


def test_cache_write_only_all_green(cache_path):
    assert sc._cache_write("c1", "d1", _rows((PASS, "A", ""), (PASS, "B", ""))) is True
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved["all_green"] is True and saved["n"] == 2

    # 含 WARN 或 FAIL 一律不写缓存
    cache_path.unlink()
    assert sc._cache_write("c1", "d1", _rows((PASS, "A", ""), (WARN, "B", "w"))) is False
    assert not cache_path.exists()
    assert sc._cache_write("c1", "d1", _rows((PASS, "A", ""), (FAIL, "B", "f"))) is False
    assert not cache_path.exists()


def test_cache_hit_requires_both_signatures_and_all_green(cache_path):
    sc._cache_write("code-A", "db-A", _rows((PASS, "Q1", "ok"), (PASS, "Q2", "")))
    assert sc._cache_read("code-A", "db-A") == [("PASS", "Q1", "ok"), ("PASS", "Q2", "")]
    assert sc._cache_read("code-B", "db-A") is None   # 源码变了
    assert sc._cache_read("code-A", "db-B") is None   # 数据变了

    # 手工塞一条非全绿缓存：即使签名一致也不认（fail-safe）
    bad = json.loads(cache_path.read_text(encoding="utf-8"))
    bad["all_green"] = False
    cache_path.write_text(json.dumps(bad), encoding="utf-8")
    assert sc._cache_read("code-A", "db-A") is None


def test_cache_read_corrupt_file_fail_safe(cache_path):
    cache_path.write_text("not json{", encoding="utf-8")
    assert sc._cache_read("code-A", "db-A") is None


def test_cache_read_missing_file(cache_path):
    assert sc._cache_read("code-A", "db-A") is None


def test_cache_write_atomic_replace(cache_path):
    sc._cache_write("c1", "d1", _rows((PASS, "A", "")))
    assert not cache_path.with_suffix(".tmp").exists()  # tmp 已被 replace 消费
    assert json.loads(cache_path.read_text(encoding="utf-8"))["code_sig"] == "c1"


def test_code_signature_changes_with_source(tmp_path, monkeypatch):
    """源码目录内容变化 → 签名变化（白名单整目录进键）。"""
    # 用隔离的临时 ROOT 验证 glob 逻辑，不动生产源码
    fake_root = tmp_path / "root"
    (fake_root / "scripts").mkdir(parents=True)
    (fake_root / "core").mkdir()
    (fake_root / "tests").mkdir()
    (fake_root / "scripts" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(sc, "ROOT", fake_root)
    monkeypatch.setattr(sc, "_CACHE_SOURCE_DIRS", ("scripts", "core", "tests"))
    sig1 = sc._code_signature()
    assert sig1 == sc._code_signature()  # 稳定
    (fake_root / "scripts" / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert sc._code_signature() != sig1  # 改一行即失效


def test_data_signature_ignores_summary_churn():
    """守护每轮新增 summaries 行不该让缓存失效（R225 修的初版缺陷）。"""
    # 用真实库只读比对：summaries 行数此刻在变，但 data_sig 不含它。
    src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    seg = src[src.index("def _data_signature("):src.index("def _cache_read(")]
    assert '"select count(*) from items"' in seg
    assert "group by 1, 2" in seg           # 四态分布进签名
    assert "from summaries" not in seg      # 摘要消化行数不进签名
    assert "from transcripts" not in seg    # 转录进度不进签名


def test_guard_source_assertions_hold():
    """Q-F5 守卫里的源码字符串断言必须与现码一致（防守卫自身腐烂）。"""
    src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    for needle in (
        'c.get("all_green") is True',
        "if any(r[0] != PASS for r in rows):",
        '"--force", action="store_true"',
        "if not args.fast and cached_rows is None:",
        "tmp.replace(CACHE_FILE)",
    ):
        assert needle in src, f"守卫断言的源码特征消失：{needle}"


def test_main_force_bypasses_cache_read(monkeypatch):
    """--force：算签名用于刷新缓存，但绝不读缓存（否则点名重跑失效）。"""
    src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    seg = src[src.index("cached_rows: list"):src.index("conn = ro()", src.index("cached_rows: list"))]
    assert "if not args.force:" in seg
    assert "cached_rows = _cache_read(code_sig, data_sig)" in seg


# ---- R224 阶段 2：--only 显式分组选择 ----

def test_parse_only_empty_means_all():
    assert sc._parse_only("") == set()
    assert sc._parse_only("   ") == set()
    assert sc._parse_only(None) == set()


def test_parse_only_normalizes_case_and_commas():
    assert sc._parse_only("a,w,f5") == {"A", "W", "F5"}
    assert sc._parse_only(" A, B ,V ") == {"A", "B", "V"}
    assert sc._parse_only("f5") == {"F5"}


def test_parse_only_rejects_unknown_groups():
    import pytest as _pytest
    with _pytest.raises(ValueError) as ei:
        sc._parse_only("A,ZZZ")
    assert "ZZZ" in str(ei.value)
    assert "可用" in str(ei.value)


def test_parse_only_accepts_every_registered_group():
    # 注册表中的每个键都必须可解析（防止组表与解析器失配）
    assert sc._parse_only(",".join(sc.SELFCHECK_GROUPS)) == set(sc.SELFCHECK_GROUPS)


def test_only_guard_source_assertions_hold():
    """Q-F5-ONLY 守卫断言的源码特征必须与现码一致。"""
    src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    for needle in (
        "SELFCHECK_GROUPS: dict[str, str]",
        "def _parse_only(",
        '"--only", default=""',
        "only_set = _parse_only(args.only)",
        "ap.error(str(exc))",
        "return not only_set or group in only_set",
        'if want("A"):',
        "if not args.fast and not only_set:",
        "if not only_set and _cache_write(",
    ):
        assert needle in src, f"守卫断言的源码特征消失：{needle}"


def test_only_never_pollutes_cache():
    """--only 不读写缓存：探查条件含 not only_set、写条件含 not only_set。"""
    src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    seg = src[src.index("cached_rows: list"):src.index("conn = ro()", src.index("cached_rows: list"))]
    assert "if not args.fast and not only_set:" in seg  # 不探缓存
    wseg = src[src.index("# F5：只有「真跑"):]
    wseg = wseg[:wseg.index("if args.report") if "if args.report" in wseg else 400]
    assert "if not only_set and _cache_write(" in wseg  # 不写缓存
