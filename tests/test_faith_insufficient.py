#!/usr/bin/env python
"""faith_status 第三值「证据不足」（R262，2026-12-18 用户拍板）的回归测试。

背景：人工复核队列里混着两种性质完全不同的事——
  suspect      = 摘要写了原文没有的话（内容层出错，值得人判断）
  insufficient = 根本没有可核验的正文（证据层缺失，人看了也判不了）
实测全库 suspect 205 条里 203 条属后者，进卷的 6 条**全部**属后者
→ 队列 6 条里 6 条都是假待办。

锁六件事：
1. 写入端：证据不足分支返回 'insufficient'（不是 'suspect'、更不是 'ok'）
2. 队列口径：人工队列只认 'suspect'，新值自动出队
3. 证据新鲜度：faith_freshness 必须覆盖新值
   （漏了 → 证据后来到货不会重判，R240 机制静默失效）
4. 人工终审入口：apply_review_decisions 的 keep 支持新值
   （漏了 → 用户点「通过」静默无反应）
5. 证据不足**不是放行**：状态词是 insufficient 而非 ok
6. 迁移判据：用现码重算，不用 note 字面量
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pytest
import faithfulness_check as fc  # noqa: E402
from core import faith_freshness  # noqa: E402
from core import store  # noqa: E402
from core.evidence import EvidencePack, has_verifiable_body  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """整个文件都不得真调 LLM（单元测试不该依赖外部服务）。"""
    def _boom(*a, **kw):
        raise AssertionError("测试不得真调 LLM")
    monkeypatch.setattr(fc.schema_llm, "chat_json", _boom)


def _pack(title: str = "今日穿搭分享 #好物推荐", *, speech: str = "好看",
          ocr: str = "穿搭") -> EvidencePack:
    return EvidencePack(uid="probe", title=title, asr_polished=speech,
                        ocr_text=ocr, media_kind="video")


# ---------------------------------------------------------------- 1 写入端


def test_insufficient_branch_returns_new_status():
    """证据不足 → 'insufficient'，且绝不是 'ok'（不是放行）。"""
    status, note = fc.check_pack(_pack(), "博主推荐了三套春季穿搭。")
    assert status == "insufficient"
    assert status != "ok"
    assert status != "suspect"
    assert note.startswith("正文无可核验内容")
    # 判定文字与证据指纹必须保留——它们是证据新鲜度机制的输入
    assert "fp=" in note


def test_insufficient_not_confused_with_fabrication(monkeypatch):
    """证据够时仍判 suspect——防编造守卫不能被削弱。

    ⚠ R269 修正：本用例原先**真调 LLM**（core.schema_llm.chat_json），
    于是测试结果取决于本机 ollama 是否在跑、模型是否恰好输出违规：
      · ollama 不在 / 模型无有效输出 → check_pack 按 fail-closed 返回
        'unknown'（R26 起的设计：LLM 挂了不放行），断言失败；
      · 模型输出里那条违规恰好能在原文里回溯到 → 降级成 'ok'，也失败。
    实测（2026-12-19）该用例在有 ollama 的机器上就是**红的**，
    与被测逻辑无关 —— 单元测试依赖外部服务是设计缺陷。
    修法：monkeypatch 打桩 LLM，让判定链完全确定：
      模型报一条**原文里没有**的违规（凭空捏造的协议破解），
      期望判定为 suspect（规则回溯救不回）。
    断言同时收紧为「必须 suspect」，不再接受 'ok' ——
    'ok' 意味着编造被放过，正是本用例要防的。"""

    def _fake_chat_json(host, model, prompt, schema, **kw):
        # 字段名必须与 core.schema_llm.FAITHFULNESS_SCHEMA 一致：
        #   claim（不是 quote）+ type；type 取**硬违规**类型
        #   （fabricated_entity / distortion / title_conflict）才会判 suspect，
        #   软类型（fabricated_number / unsupported_detail）只记提示不隔离。
        return {"violations": [{"claim": "博主凭空提到了某品牌的私有协议破解",
                                 "type": "fabricated_entity"}],
                "omissions": []}

    monkeypatch.setattr(fc.schema_llm, "chat_json", _fake_chat_json)

    speech = ("今天教大家部署这个工具箱，非常方便，三分钟就能搞定，"
              "大家可以试试看效果还不错，挺有意思的。")
    pack = _pack("小米工具箱V2 一键部署", speech=speech, ocr="")
    assert has_verifiable_body(len(speech), pack.ocr_text or "")
    status, _note = fc.check_pack(pack, "博主凭空提到了某品牌的私有协议破解。")
    # 证据足够 + 模型报了回溯不到的违规 → 必须 suspect（绝不能 ok）
    assert status == "suspect"


def test_insufficient_branch_does_not_need_llm(monkeypatch):
    """证据不足 → 'insufficient'，且**不调用 LLM**。

    R269 补：证据不足是「规则就能判」的分支，不该走到 LLM。
    若真走到 LLM 并拿到有效输出，会被误判成 suspect/ok ——
    那正是 R262 要消灭的「假待办」。打桩一个「LLM 若被调用就报错」的桩，
    验证这条路径确实不依赖模型。"""

    def _boom(*a, **kw):
        raise AssertionError("证据不足分支不应调用 LLM")

    monkeypatch.setattr(fc.schema_llm, "chat_json", _boom)
    status, note = fc.check_pack(_pack(), "博主推荐了三套春季穿搭。")
    assert status == "insufficient"
    assert note.startswith("正文无可核验内容")


# ---------------------------------------------------------------- 2 队列口径


def test_review_queue_excludes_insufficient():
    """人工队列只认 suspect；insufficient 有独立口径，不混进去。"""
    assert "faith_status = 'suspect'" in store.REVIEW_PENDING_JOINED_WHERE
    assert "insufficient" not in store.REVIEW_PENDING_JOINED_WHERE
    assert "insufficient" in store.INSUFFICIENT_JOINED_WHERE


def test_status_vocabulary_is_single_source():
    """状态词只有 core/store.py 一份定义。"""
    assert store.FAITH_STATUS_INSUFFICIENT == "insufficient"
    assert store.FAITH_STATUS_SUSPECT == "suspect"
    assert store.FAITH_STATUS_OK == "ok"
    assert "insufficient" in store.FAITH_STATUSES


# ---------------------------------------------------------------- 3 证据新鲜度


def test_faith_freshness_covers_insufficient():
    """faith_freshness 的 SQL 必须覆盖 insufficient。

    这是最容易漏、后果最静默的一处：漏了它，证据后来到货时不会重判，
    条目永远停在 insufficient，R240 的整套机制对新状态完全失效。
    """
    src = (ROOT / "core" / "faith_freshness.py").read_text(encoding="utf-8")
    m = re.search(r"faith_status in \(([^)]*)\)", src)
    assert m, "找不到 faith_status in (...) 的 SQL 条件"
    assert "insufficient" in m.group(1)
    # 分支判定也必须把新值算进 suspect 那一侧
    assert re.search(r'faith_status.*\)\s*in\s*\(\s*"suspect",\s*"insufficient"\s*\)', src)


def test_faith_freshness_no_fingerprint_fallback_still_works():
    """无指纹的旧条目走「证据量比对」兜底，判据仍是现码纯函数。"""
    assert faith_freshness._SPEECH_RE.search("口播有效字 29 < 40").group(1) == "29"
    assert faith_freshness._SPEECH_RE.search("没有这个说法") is None


# ---------------------------------------------------------------- 4 人工终审入口


def test_human_approve_entry_supports_insufficient():
    """apply_review_decisions 的 keep 必须同时支持 suspect 与 insufficient。

    漏了 insufficient → 用户在控制台点「通过」时静默无反应
    （以为通过了，状态却没变，机器下轮照样按证据不足处理）。
    """
    src = (ROOT / "scripts" / "apply_review_decisions.py").read_text(encoding="utf-8")
    assert re.search(r"faith_status in \('suspect', 'insufficient'\)", src)


def test_consoles_exposes_insufficient_category():
    """控制台质检页要有独立的「证据不足」分类（留痕可见，但不计待办）。"""
    src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    assert "insufficient" in src
    html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    assert "insufficient" in html
    # 不能混进「需要人看」的角标计数
    assert "attention = (Q.counts.suspect || 0) + (Q.counts.rewrite || 0)" in html


# ---------------------------------------------------------------- 6 迁移判据


def test_migration_uses_recompute_not_note_literal():
    """迁移脚本按现码重算分类，不用 note 字面量。

    项目既有教训（write_verdict 注释）：note 是判定当时的快照，可能已过时；
    按字面量分类会漏掉「note 说证据不足但现码已够」的那批。
    """
    src = (ROOT / "scripts" / "mark_insufficient.py").read_text(encoding="utf-8")
    assert "has_verifiable_body" in src
    assert "build_pack" in src


def test_mark_insufficient_scan_is_readonly():
    """迁移脚本默认 dry-run，且有备份逻辑。"""
    src = (ROOT / "scripts" / "mark_insufficient.py").read_text(encoding="utf-8")
    assert "--apply" in src
    assert "backup_db" in src
    # 写库只改 faith_status 一个字段
    assert "set faith_status=? where uid=? and faith_status=?" in src


def test_db_schema_has_no_check_constraint_on_faith_status():
    """summaries.faith_status 不得有 CHECK 约束挡住新值。"""
    conn = sqlite3.connect(
        f"file:{(ROOT / 'config' / 'state' / 'catalog.sqlite3').as_posix()}?mode=ro",
        uri=True)
    ddl = conn.execute(
        "select sql from sqlite_master where type='table' and name='summaries'"
    ).fetchone()[0]
    conn.close()
    faith_col = re.search(r"faith_status[^,)]*", ddl)
    assert faith_col, "找不到 faith_status 列定义"
    assert "CHECK" not in faith_col.group(0).upper()
