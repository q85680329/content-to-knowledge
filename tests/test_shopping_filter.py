"""R266：购物过滤器的行为测试（两份副本都要跑）。

背景（为什么现在补）：
- ``core/shopping_filter.py``（宿主）与
  ``douyin_favorites_knowledge/shopping_filter.py``（子项目）
  逐字节相同，但**各有独立消费方**：宿主 ``core/decision_policy.py`` 用它做
  四态判定，子项目 ``workflow.py`` 用它在采集侧跳过推销条目。
- 子项目是**独立 git 仓库**（宿主不跟踪其 src）→ 两份会各自漂移，
  漂移后宿主判 core/keep 的条目可能被采集侧直接跳过（或反之）。
- Q267 守卫已钉住两份的**源码一致性**；本文件钉住**行为**——
  「信号表改了会不会改坏判定」，且两份必须给出**相同答案**。

⚠️ 本文件第一版按模块头注释猜语义，**猜错了三处**（硬信号优先级、
软信号是否单独定罪、「分享」是否在知识信号表内）。教训：
**判据必须来自代码实际行为，不能来自注释的措辞**。
现码真实语义（下方 test_real_* 逐条钉死）：
  1. HARD_SIGNALS 命中即定罪，**优先于**知识信号；
  2. KNOWLEDGE_SIGNALS 命中 → 保留（前提是没命中硬信号）；
  3. 软信号（SOFT + LEAD）无知识信号 → 推销；
  4. 标签里的活动名（种草计划等）先被清洗，不作信号。
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 子项目源码路径（宿主仓库不跟踪它，但文件在磁盘上）
SUBPROJECT_SF = (
    ROOT / "douyin-favorites-to-knowledge" / "src"
    / "douyin_favorites_knowledge" / "shopping_filter.py"
)


def _load_modules():
    """宿主版 + 子项目版，两份都 import 进来对比行为。"""
    import importlib.util

    from core import shopping_filter as host

    sub = None
    if SUBPROJECT_SF.is_file():
        spec = importlib.util.spec_from_file_location(
            "_sub_shopping_filter", SUBPROJECT_SF)
        sub = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sub)
    return host, sub


HOST, SUB = _load_modules()


# ---------- ① 知识信号不得被误杀（误杀不可逆） ----------

@pytest.mark.parametrize("title", [
    "性价比主板推荐",
    "studio one 轨道讲解，私信我",
    "某教程",
    "安装配置避坑指南",
])
def test_knowledge_signal_is_kept(title):
    """带知识信号的标题必须保留（原则 3 的「无知识信号」限定）。"""
    assert HOST.classify_reason(title, "", []) == ""
    if SUB is not None:
        assert SUB.classify_reason(title, "", []) == ""


@pytest.mark.parametrize("title", [
    "下单领券，仅此一次",
    "点击购买小黄车链接在这",
    "扫码购 立刻购买 同款链接",
])
def test_hard_transaction_signal_is_dropped(title):
    """明确交易信号 → 跳过（原则 2）。"""
    assert HOST.classify_reason(title, "", []) != ""
    if SUB is not None:
        assert SUB.classify_reason(title, "", []) != ""


# ---------- ② 现码真实语义（锁死，防"照注释改代码"） ----------

def test_hard_signal_wins_over_knowledge_signal():
    """真实语义：**硬交易信号优先于知识信号**。

    代码里 HARD_SIGNALS 的循环在最前，命中即返回，根本不看知识信号。
    所以「下单链接 + 详细教程讲解原理」判推销而不是保留。

    ⚠️ 模块头注释写的是「交易信号 + 无知识信号才跳过」，那只适用于**软信号**；
    硬信号是「出现即定罪」。这条钉死真实语义，避免后人照注释改代码。
    """
    assert HOST.classify_reason("下单链接 + 详细教程讲解原理", "", []) != ""
    if SUB is not None:
        assert SUB.classify_reason(
            "下单链接 + 详细教程讲解原理", "", []) != ""


def test_soft_signal_without_knowledge_word_is_dropped():
    """真实语义：软信号（入手/种草/好物分享…）无知识信号时**判推销**。

    模块头注释说「泛词不能单独定罪」——那指的是**不含软信号词的泛词**
    （如"推荐""性价比"）；一旦命中 SOFT_SIGNALS 里的词且无知识信号词，
    实际判推销。
    """
    assert HOST.classify_reason("今天入手了一个新键盘", "", []) != ""
    if SUB is not None:
        assert SUB.classify_reason("今天入手了一个新键盘", "", []) != ""


def test_generic_word_without_soft_signal_is_kept():
    """对照上一条：泛词（推荐/性价比）本身不定罪。"""
    assert HOST.classify_reason("性价比主板推荐", "", []) == ""
    if SUB is not None:
        assert SUB.classify_reason("性价比主板推荐", "", []) == ""


def test_lead_signal_with_knowledge_signal_is_kept():
    """「私信我」常出现在教程结尾，不能一刀切（引流通报降级的由来）。

    真实语义：LEAD_SIGNALS 归在软信号里，需配合「无知识信号」才定罪；
    「讲解」在知识信号表内 → 保留。
    """
    assert HOST.classify_reason("studio one 轨道讲解，私信我", "", []) == ""
    if SUB is not None:
        assert SUB.classify_reason("studio one 轨道讲解，私信我", "", []) == ""


def test_activity_tag_is_cleaned_before_matching():
    """真实语义：平台活动名先被清洗，不作信号。

    「种草计划」在 ACTIVITY_TAGS 里 → 清洗后剩下「种草」（无「计划」字样）。
    注意：清洗**不会**让整条变成保留——「种草」本身仍是 SOFT_SIGNALS，
    无知识信号时仍判推销。要保留得另有知识信号词。
    """
    # 清洗确实生效：活动名本身不被当信号
    assert "种草计划" not in HOST._clean("种草 种草计划")
    # 对照：带知识信号词时保留
    assert HOST.classify_reason("种草教学", "", ["种草计划"]) == ""
    if SUB is not None:
        assert SUB.classify_reason("种草教学", "", ["种草计划"]) == ""
    # 只有活动标签、无任何软信号词 → 保留
    assert HOST.classify_reason("某某某", "", ["种草计划"]) == ""
    if SUB is not None:
        assert SUB.classify_reason("某某某", "", ["种草计划"]) == ""


# ---------- ③ 宿主与子项目两份必须给相同答案 ----------

@pytest.mark.parametrize("title,desc,tags", [
    ("下单领券", "", []),
    ("性价比主板推荐", "", []),
    ("今天入手了一个新键盘", "", []),
    ("某教程", "私信我进群", []),
    ("普通知识内容", "", ["教学"]),
    ("种草", "", ["种草计划"]),
])
def test_two_copies_agree(title, desc, tags):
    """两份副本必须给出**完全相同**的判定（漂移会静默改变归卷层级）。"""
    if SUB is None:
        pytest.skip("子项目源码不在磁盘上（独立 git 仓库）")
    assert HOST.classify_reason(title, desc, tags) == \
        SUB.classify_reason(title, desc, tags)
    assert HOST.is_promotional(title, desc, tags) == \
        SUB.is_promotional(title, desc, tags)


def test_signal_tables_are_identical():
    """五张信号表逐项一致（Q267 守卫的测试侧镜像）。"""
    if SUB is None:
        pytest.skip("子项目源码不在磁盘上（独立 git 仓库）")
    for name in ("HARD_SIGNALS", "LEAD_SIGNALS", "SOFT_SIGNALS",
                 "KNOWLEDGE_SIGNALS", "ACTIVITY_TAGS"):
        assert getattr(HOST, name) == getattr(SUB, name), \
            f"{name} 两份不一致"


# ---------- ④ is_promotional 与 classify_reason 同源 ----------

def test_is_promotional_is_thin_wrapper():
    """is_promotional 必须等价于 classify_reason 非空（别各写一套判据）。"""
    for title in ("下单领券", "好物分享", "某教程"):
        assert HOST.is_promotional(title) == bool(
            HOST.classify_reason(title, "", []))
