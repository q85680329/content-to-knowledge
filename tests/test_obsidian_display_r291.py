"""R291：Obsidian 笔记显示层修复的回归测试。

背景（2026-12-21 用户反馈「md 排版不好看、显示的信息不合理」）：
实测 vault 3775 篇笔记发现 5 类显示问题，本文件逐条钉住修法与**负向**
（防止把正常内容误判成问题而改坏）。

修法：
  1. clean_title 不再把「正文里带 # 的整段」当标签剥掉（R291 真 bug，
     此前 80 条标题被砍成「这个」「超好玩的」这类残句）；
  2. short_heading —— H1 从整条原始标题（最长 506 字）收敛为一句；
  3. 正文首屏给出可点的原链（Obsidian 不渲染 frontmatter 里的 URL）；
  4. clean_ocr —— 画面文字区去连续重复行、删空尾段；
  5. frontmatter：domain 与目录名同口径；collected 空值不写字段；
  6. 相关条目 label 是指代词残句时回退。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402


# ── 1. clean_title 真 bug：正文不被当标签剥掉 ────────────────────────────

def test_r291_clean_title_keeps_body_with_hash():
    """正文里带 # 的整段不再被剥掉（此前被砍成「这个」）。"""
    raw = ("这个#酱煎鲅鱼的做法简单好吃还没刺，喜欢吃鱼的朋友一定要试试"
           "#抖音美食创作人 #抖音美食国潮味儿#跟我学做菜")
    out = bo.clean_title(raw)
    assert "酱煎鲅鱼的做法简单好吃还没刺" in out
    assert "喜欢吃鱼的朋友一定要试试" in out
    # 真正的尾部话题标签仍要剥掉
    assert "抖音美食创作人" not in out
    assert "跟我学做菜" not in out


def test_r291_clean_title_keeps_body_with_hash_no_space_variant():
    raw = ("超好玩的#触控屏，#DIY一点都不难，只做#机箱副屏就太可惜了，"
           "聊一聊你的大胆想法吧！#桌面改造")
    out = bo.clean_title(raw)
    assert "触控屏" in out
    assert "大胆想法" in out
    assert "桌面改造" not in out


def test_r291_clean_title_still_strips_real_tags():
    """负向：真标签必须继续剥掉，不能因为修了 bug 就把标签全留下。"""
    assert bo.clean_title("五声音阶教学，快速学会#吉他 #吉他教学 #五声音阶") == \
        "五声音阶教学，快速学会"
    assert bo.clean_title("这个做法简单好吃#抖音美食创作人#跟我学做菜") == \
        "这个做法简单好吃"
    assert bo.clean_title("教大家折叠牛仔裤妙招#古着 @抖音小助手") == \
        "教大家折叠牛仔裤妙招"
    # 英文长标签（实测 12~16 字）仍算标签
    assert bo.clean_title("桌面美化教程#wallpaperengine#桌面改造") == "桌面美化教程"


def test_r291_is_tag_like_rejects_long_and_punctuated():
    """负向：超长段与含中文句读标点的段判为正文，不当标签。"""
    assert bo._is_tag_like("吉他") is True
    assert bo._is_tag_like("wallpaperengine") is True
    assert bo._is_tag_like("酱煎鲅鱼的做法简单好吃还没刺，喜欢吃鱼的朋友") is False
    assert bo._is_tag_like("x" * 30) is False


# ── 2. short_heading：H1 收敛 ───────────────────────────────────────────

def test_r291_short_heading_truncates_long_caption():
    """抖音长文案标题压成第一句，完整原标题不丢（在 frontmatter title）。"""
    raw = ("【342期】高性价比人生指南，开源的人生说明书 高性价比人生指南是啥？"
           "GitHub上的开源项目HowToLiveBetter，两个月从2万星冲到6万星，"
           "34个章节、677条人生建议，健康、省钱、识骗局、失业求助、租房买房、"
           "恋爱结婚、养娃、创业全都整理好了。")
    out = bo.short_heading(raw)
    assert len(out) <= 80
    assert out.startswith("【342期】")
    # 关键：截到句号处，不是一堆碎字
    assert "。" not in out


def test_r291_short_heading_keeps_short_title_unchanged():
    """负向：正常短标题原样保留，不被无谓截断。"""
    assert bo.short_heading("10/13的GitHub日榜TOP5，全是让AI替你干活的") == \
        "10/13的GitHub日榜TOP5，全是让AI替你干活的"
    assert bo.short_heading("数据分析") == "数据分析"


def test_r291_short_heading_merges_tiny_first_sentence():
    """首句太短（< 8 字）时并到下一句，避免 H1 变成单字。"""
    out = bo.short_heading("好。马上开始。#标签")
    assert len(out) >= 8 or out == "好。马上开始。"


# ── 3. 正文原链：Obsidian 不渲染 frontmatter 里的 URL ───────────────────

def _row(**over):
    base = {"title": "测试", "author": "作者", "media_kind": "video",
            "decision_layer": "core", "decision_status": "keep",
            "tags": [], "uid": "douyin:test",
            "source_url": "https://www.douyin.com/video/123"}
    base.update(over)
    return base


def _extra(**over):
    base = {"points": "", "summary": "摘要", "text": "口播正文", "ocr": "",
            "images": [], "concepts": [], "tools": [], "questions": [],
            "value": "", "related": []}
    base.update(over)
    return base


def test_r291_body_contains_clickable_source_link():
    """正文首屏必须有可点原链——Obsidian 不渲染 frontmatter 里的 URL。"""
    _f, full, _i = bo.build_note(_row(), _extra(), "11-0001", "AI与效率",
                                 {}, "ok")
    assert "[打开原视频](https://www.douyin.com/video/123)" in full


def test_r291_body_source_link_absent_for_local_file():
    """负向：本地 file:// 路径不生成链接（点不动）。"""
    _f, full, _i = bo.build_note(
        _row(source_url="file:///C:/Users/x/a.docx"), _extra(),
        "11-0001", "AI与效率", {}, "ok")
    assert "打开原视频](" not in full


# ── 4. clean_ocr：去重复行 + 删空尾段 ──────────────────────────────────

def test_r291_clean_ocr_removes_consecutive_duplicate_lines():
    raw = ("第一行\n重复行\n重复行\n最后一行")
    out = bo.clean_ocr(raw)
    assert out.count("重复行") == 1
    assert "第一行" in out and "最后一行" in out


def test_r291_clean_ocr_removes_empty_text_tail():
    """「N) 「文字」：」后面没有内容 → 这行是空壳，删掉。"""
    raw = ("1) 「画面」：展示了一个文件下载管理器。\n2) 「文字」：")
    out = bo.clean_ocr(raw)
    assert "「文字」" not in out
    assert "文件下载管理器" in out


def test_r291_clean_ocr_keeps_nonconsecutive_same_lines():
    """负向：不相邻的同文行是不同画面的内容，必须保留。"""
    raw = "第一段\nA\nB\nA"
    assert bo.clean_ocr(raw).count("A") == 2


def test_r291_clean_ocr_keeps_content_under_text_label():
    """负向：「文字」标签下有内容时不能删。"""
    raw = "1) 「画面」：x\n2) 「文字」：\n- 真的内容"
    out = bo.clean_ocr(raw)
    assert "真的内容" in out


# ── 5. frontmatter：domain 口径 + 空字段 ──────────────────────────────

def test_r291_frontmatter_domain_matches_folder_name():
    """domain 字段与所在目录名同口径（去空格）。"""
    _f, full, _i = bo.build_note(_row(), _extra(), "11-0001", "AI与效率",
                                 {}, "ok")
    assert 'domain: "AI与效率"' in full


def test_r291_frontmatter_collected_omitted_when_empty():
    """collected 恒空（3775/3775）→ 不写这个字段，属性面板少一行空值。"""
    _f, full, _i = bo.build_note(_row(), _extra(), "11-0001", "AI与效率",
                                 {}, "ok")
    assert "collected:" not in full


def test_r291_frontmatter_collected_written_when_present():
    """负向：有值时必须写。"""
    _f, full, _i = bo.build_note(
        _row(collected="2026-11"), _extra(), "11-0001", "AI与效率", {}, "ok")
    assert 'collected: "2026-11"' in full


# ── 6. 相关条目 label 残句回退 ─────────────────────────────────────────

def test_r291_related_label_falls_back_when_fragment():
    """label 是指代词残句时回退到短标题。"""
    _f, full, _i = bo.build_note(
        _row(), _extra(related=[{"no": "11-0002", "title": "这个"}]),
        "11-0001", "AI与效率", {"11-0002": "11-0002"}, "ok")
    assert "[[11-0002|这个]]" not in full


def test_r291_related_label_keeps_normal_short_title():
    """负向：正常短标题必须原样保留（旧测试钉住「另一条」）。"""
    _f, full, _i = bo.build_note(
        _row(), _extra(related=[{"no": "11-0002", "title": "另一条"}]),
        "11-0001", "AI与效率", {"11-0002": "11-0002"}, "ok")
    assert "[[11-0002|另一条]]" in full


def test_r291_looks_like_fragment_only_flags_pronouns():
    """负向：只有指代词算残句，短标题不算。"""
    assert bo._looks_like_fragment("这个") is True
    assert bo._looks_like_fragment("那个") is True
    assert bo._looks_like_fragment("") is True
    assert bo._looks_like_fragment("另一条") is False
    assert bo._looks_like_fragment("数据分析") is False
    assert bo._looks_like_fragment("量化程序") is False


# ── 7. H1 走 short_heading（自检 Q208 也断言了这行）────────────────────

def test_r291_h1_uses_short_heading():
    """H1 必须走 short_heading，而不是整条原始标题。"""
    raw = "【342期】" + "很长的文案内容。" * 40
    _f, full, _i = bo.build_note(_row(title=raw), _extra(), "11-0001",
                                 "AI与效率", {}, "ok")
    h1 = next(ln for ln in full.splitlines() if ln.startswith("# "))
    assert len(h1) <= 90
    # frontmatter title 保留原文（搜索语义不变）
    assert f'title: "{raw}"' in full


# ── 8. 归档副本剥 alias：避免与正主争抢双链解析 ───────────────────────

def test_r291_archive_copy_strips_alias(tmp_path):
    """归档副本必须剥掉 aliases——否则同编号有两个候选目标。"""
    p = tmp_path / "old.md"
    p.write_text(
        '---\ntitle: "旧"\naliases: ["13-3801"]\nuid: "douyin:x"\n'
        'no: "13-3801"\n---\n\n<!-- AUTO: BEGIN -->\n正文\n',
        encoding="utf-8")
    assert bo._strip_alias_on_archive(p) is True
    t = p.read_text(encoding="utf-8")
    assert 'aliases: []' in t
    # 身份字段与正文不动——归档是回滚备份
    assert 'uid: "douyin:x"' in t
    assert "正文" in t


def test_r291_archive_copy_keeps_uid_and_body(tmp_path):
    """负向：不能把归档副本改成空文件或丢内容。"""
    p = tmp_path / "old2.md"
    body = '---\ntitle: "旧"\naliases: ["13-0001"]\n---\n\n<!-- AUTO: BEGIN -->\n' \
           '重要的正文\n<!-- AUTO: END -->\n'
    p.write_text(body, encoding="utf-8")
    bo._strip_alias_on_archive(p)
    t = p.read_text(encoding="utf-8")
    assert "重要的正文" in t
    assert "AUTO: BEGIN" in t


def test_r291_archive_copy_noop_when_no_alias(tmp_path):
    """负向：无 aliases 的文件不动它。"""
    p = tmp_path / "old3.md"
    p.write_text("---\ntitle: \"x\"\n---\n\n正文\n", encoding="utf-8")
    assert bo._strip_alias_on_archive(p) is False
    assert p.read_text(encoding="utf-8").endswith("正文\n")


def test_r291_archive_copy_handles_missing_file(tmp_path):
    """负向：文件不存在时返回 False，不抛异常。"""
    assert bo._strip_alias_on_archive(tmp_path / "nope.md") is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))