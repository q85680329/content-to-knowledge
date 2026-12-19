"""R267：`scripts/audit/_defect_patterns.py` 的收敛守卫 + 判据词表内容测试。

【背景】R267 审查发现 `scripts/audit/` 下同一批判据词表**各写一份**：

  · `IMG_SELF` / `NOINFO_SELF`
    —— audit_summary_defects.py 与 export_summary_defect_list.py
       两份**逐项相同**（6 项 / 12 项）
  · `IMG_HINT` / `LYRIC_HINT` / `GARBLE_HINT` / `PATS`
    —— audit_meta_descriptions.py 独有，但语义与上面两组高度重叠
  · `BGM_MARKS` —— audit_bgm_and_fake_numbers.py 独有

两份副本当前内容一致，但它们是**独立字面量**：改一处不会同步另一处 →
同一个库、两种判据、两份互不可比的报告。
（与禁错清单 §7.9-2「常量硬编码的真正风险是改一处漏 N 处」同族。）

【本文件的两类断言】
① **收敛守卫**：脚本里不得再有本地词表字面量，必须从单一来源导入。
② **内容锁定**：词表内容逐字锁定 —— 因为**改词表 = 改审计判据**，
   命中数会变、结论就不可比。所以这里用「首版原值」当基线锁死。
   （R267 首版凭印象扩写过 BGM_MARKS，已当场撤回——见 _defect_patterns.py 注释。）
"""
import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "audit"))

import _defect_patterns as P

AUDIT_DIR = ROOT / "scripts" / "audit"

# 收敛后的映射：脚本 → 它必须从单一来源导入的词表
EXPECTED_IMPORTS = {
    "audit_summary_defects.py": ["IMG_SELF", "NOINFO_SELF"],
    "export_summary_defect_list.py": ["IMG_SELF", "NOINFO_SELF"],
    "audit_meta_descriptions.py": ["IMG_HINT", "LYRIC_HINT", "GARBLE_HINT", "PATS"],
    "audit_bgm_and_fake_numbers.py": ["BGM_MARKS"],
}


def _local_list_literals(path: Path) -> dict:
    """取模块顶层的 list 字面量赋值（AST，不执行目标模块）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name) and isinstance(node.value, ast.List):
                vals = []
                for el in node.value.elts:
                    vals.append(el.value if isinstance(el, ast.Constant) else "<non-const>")
                out[tgt.id] = vals
    return out


# ---------- ① 收敛守卫：脚本里不得再有本地词表 ----------

@pytest.mark.parametrize("script,words", sorted(EXPECTED_IMPORTS.items()))
def test_no_local_word_list_left(script, words):
    """脚本里不得再定义本地词表字面量（必须从 _defect_patterns 导入）。"""
    path = AUDIT_DIR / script
    assert path.is_file(), f"脚本不存在：{script}"
    literals = _local_list_literals(path)
    for w in words:
        assert w not in literals, (
            f"{script} 里还有本地 {w} 字面量（{len(literals[w])} 项）——"
            f"副本会与单一来源漂移")


@pytest.mark.parametrize("script,words", sorted(EXPECTED_IMPORTS.items()))
def test_imports_from_single_source(script, words):
    """脚本必须真的从 _defect_patterns 导入这些词表。"""
    src = (AUDIT_DIR / script).read_text(encoding="utf-8")
    assert "from _defect_patterns import" in src, (
        f"{script} 没有从 _defect_patterns 导入")
    # 取 import 语句里的名字
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "_defect_patterns":
            for a in node.names:
                imported.add(a.name)
    for w in words:
        assert w in imported, f"{script} 没导入 {w}"


def test_module_has_no_side_effects():
    """单一来源模块必须**不含顶层可执行语句**。

    审计脚本是「顶层直接执行」型（import 就会跑），所以词表模块被 import 时
    不能产生任何副作用——只放常量。
    """
    tree = ast.parse((AUDIT_DIR / "_defect_patterns.py").read_text(encoding="utf-8"))
    for node in tree.body:
        assert isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign,
                                 ast.AnnAssign, ast.Expr, ast.FunctionDef,
                                 ast.AsyncFunctionDef, ast.ClassDef)), (
            f"_defect_patterns.py 顶层有可执行语句：{type(node).__name__}")


# ---------- ② 内容锁定：改词表 = 改判据，必须显式改基线 ----------

def test_img_self_content_locked():
    """IMG_SELF 首版原值 6 项（逐字锁定）。"""
    assert P.IMG_SELF == [
        "图文", "画面文字仅", "核心信息在原图", "画面展示", "本条内容为图文", "图文笔记"]


def test_noinfo_self_content_locked():
    """NOINFO_SELF 首版原值 12 项（逐字锁定）。"""
    assert P.NOINFO_SELF == [
        "未提及", "未包含", "未提供", "无有效", "无实际", "仅包含", "无法提取",
        "未涉及", "未讲解", "内容混乱", "无意义", "乱码"]


def test_img_hint_content_locked():
    assert P.IMG_HINT == [
        "核心信息在原图", "图文内容", "图文笔记", "图文形式", "画面文字仅",
        "这是一条图文", "本条内容为图文", "这是一份"]


def test_lyric_hint_content_locked():
    assert P.LYRIC_HINT == [
        "歌词", "仅包含品牌", "仅包含无关", "仅包含一段", "仅包含字符",
        "仅包含‘", '仅包含"', "仅包含 e", "旁白", "朗读", "抒情诗"]


def test_garble_hint_content_locked():
    assert P.GARBLE_HINT == [
        "乱码", "识别错误", "无意义", "无逻辑", "错别字", "语音识别", "无法提取"]


def test_pats_content_locked():
    """PATS 首版原值 23 项（逐字锁定，含 % 的 LIKE 模式）。"""
    assert len(P.PATS) == 23
    assert P.PATS[0] == "%仅包含%"
    assert P.PATS[-1] == "%未包含%"


def test_bgm_marks_content_locked():
    """BGM_MARKS 首版原值 12 项。

    ⚠️ R267 首版**凭印象扩写**过这个词表（原 12 项 → 自造 16 项），
    已当场撤回并改回逐字原值。改词表 = 改审计判据 = 命中数变、结论不可比，
    所以这里锁死。
    """
    assert P.BGM_MARKS == [
        "本歌曲来自", "云上工作室", "作词", "作曲", "编曲：", "未经许可",
        "请不吝点赞", "打赏支持", "明镜与点点", "字幕由", "翻唱", "纯音乐"]


# ---------- ③ 词表之间不应有意外重复（语义重叠需人工确认） ----------

def test_noinfo_self_and_pats_are_distinct_criteria():
    """PATS 是 LIKE 模式（带 %），NOINFO_SELF 是裸词——用途不同，不要混。

    两组**故意**不合并（合并会改变 SQL 粗筛的匹配面）。
    """
    assert not any("%" in w for w in P.NOINFO_SELF), \
        "NOINFO_SELF 是裸词表，不应含 %"
    assert all("%" in p for p in P.PATS), "PATS 全是 LIKE 模式串"
