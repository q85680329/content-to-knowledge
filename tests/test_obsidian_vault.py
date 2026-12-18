"""R37：Obsidian vault 生成器的回归护栏。

锁住本轮实际踩到的三个坑：
1. 文件名里的 # ^ [] 会让 Obsidian [[双链]] 断裂
2. points 的分隔符是 |（不是 ·），写错会把整段要点压成一个 bullet
3. 增量更新必须保留用户在 AUTO 区之外手写的内容
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_obsidian as bo  # noqa: E402


def test_safe_name_strips_wikilink_separators():
    name = bo.safe_name("11-1594 AI股神它来了 #AI #Github [实测] ^abc")
    assert "#" not in name and "[" not in name and "]" not in name
    assert "^" not in name
    assert name.startswith("11-1594")


def test_points_delimiter_is_pipe():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "第一点|第二点|第三点", "summary": "摘要",
             "text": "", "ocr": "", "images": [], "concepts": [],
             "tools": [], "questions": [], "value": ""}
    _fname, full, _imgs = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "- 第一点" in full and "- 第二点" in full and "- 第三点" in full
    assert "第一点|第二点" not in full


def test_user_notes_survive_incremental_update(tmp_path):
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "甲|乙", "summary": "旧摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": ""}
    _fname, initial, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率", {}, "ok")
    path = tmp_path / "note.md"
    path.write_text(initial, encoding="utf-8")

    # 模拟用户在 Obsidian 里写的东西
    text = path.read_text(encoding="utf-8")
    text = text.replace(bo.USER_DEFAULT, "\n\n## 我的笔记\n\n我的私有结论：A 方案更好。\n")
    path.write_text(text, encoding="utf-8")

    extra["summary"] = "新摘要"
    _fname, updated, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert bo.write_user_preserved(path, updated)
    final = path.read_text(encoding="utf-8")
    assert "我的私有结论：A 方案更好。" in final
    assert "新摘要" in final
    assert "旧摘要" not in final


def test_concepts_are_term_def_dicts():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [{"term": "六步引导法", "def": "增加回顾与生成"}],
             "tools": [], "questions": [], "value": ""}
    _fname, full, _imgs = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "- 六步引导法：增加回顾与生成" in full


def test_r203_vault_comes_from_config_and_mirror_is_under_10():
    cfg = __import__("json").loads(
        (ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    assert cfg["inputs"]["vault"] == r"F:\Obsidian仓库"
    assert bo.VAULT == __import__("pathlib").Path(r"F:\Obsidian仓库")
    assert bo.MIRROR == bo.VAULT / "10-知识库"
    assert bo.COLLECT.parent == bo.MIRROR
    assert bo.ATTACH == bo.VAULT / "99-附件"
    # 用户输入区与程序镜像区物理隔离
    assert bo.COLLECT != bo.VAULT / "00-收件箱"


def test_r203_wechat_uid_gets_own_platform_tag():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "article", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "wechatfav:abc123"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": ""}
    _fname, full, _imgs = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "收藏/微信" in full and "收藏/抖音" not in full


def test_r203_config_files_never_overwrite_user_themes(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    cfg_dir = vault / ".obsidian"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "appearance.json").write_text('{"theme": "Blue Topaz"}', encoding="utf-8")
    monkeypatch.setattr(bo, "VAULT", vault)
    bo.write_obsidian_config()
    assert (cfg_dir / "appearance.json").read_text(encoding="utf-8") == '{"theme": "Blue Topaz"}'
    assert (cfg_dir / "app.json").exists()  # 缺失的才补默认


def test_related_uses_wikilink():
    row = {"title": "测试", "seq": 1, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": "",
             "related": [{"no": "11-0002", "title": "另一条"}]}
    _fname, full, _imgs = bo.build_note(
        row, extra, "11-0001", "AI 与效率",
        {"11-0002": "11-0002"}, "ok")
    # R206：双链目标 = 编号（frontmatter aliases 解析），文件名不再带序号
    assert "[[11-0002|另一条]]" in full


def test_r206_filename_has_no_seq_and_aliases_keep_no():
    row = {"title": "测试标题", "seq": 7, "author": "", "source_url": "",
           "media_kind": "video", "decision_layer": "core",
           "decision_status": "keep", "tags": [], "uid": "x"}
    extra = {"points": "", "summary": "摘要", "text": "", "ocr": "",
             "images": [], "concepts": [], "tools": [], "questions": [], "value": ""}
    fname, full, _imgs = bo.build_note(row, extra, "11-0007", "AI 与效率", {}, "ok")
    assert fname == "测试标题.md"            # 文件名不带序号
    assert "aliases: [\"11-0007\"]" in full  # 编号锚点在 aliases
    assert "# 测试标题" in full              # 大标题干净


def test_r206_clean_title_strips_trailing_tags():
    assert bo.clean_title("五声音阶教学，快速学会#吉他 #吉他教学 #五声音阶") == "五声音阶教学，快速学会"
    assert bo.clean_title("教大家折叠牛仔裤妙招#古着 @抖音小助手") == "教大家折叠牛仔裤妙招"
    # 紧贴汉字的标签也能剥
    assert bo.clean_title("这个做法简单好吃#抖音美食创作人#跟我学做菜") == "这个做法简单好吃"
    # 开头 # 是正文，保留
    assert bo.clean_title("#这个杀手不太冷 稍有难度 加油～ #吉他") == "#这个杀手不太冷 稍有难度 加油～"
    # 整条都是标签 → 兜底原标题
    assert bo.clean_title("#fifa23") == "#fifa23"
    # R210d：中文话题带尾部 # 的连续标签串（「#A#B#C#」R206 正则剥不掉）
    assert bo.clean_title(
        "年会上，如何讲话显得你有领导力#企业管理#领导力#表达#") == \
        "年会上，如何讲话显得你有领导力"
    assert bo.clean_title("") == "无标题"


def test_r206_unique_filename_disambiguates_duplicates():
    used: set[str] = set()
    assert bo.unique_filename("图片收藏.md", "24-0001", used) == "图片收藏.md"
    assert bo.unique_filename("图片收藏.md", "24-0002", used) == "图片收藏 (24-0002).md"
    assert bo.unique_filename("图片收藏.md", "24-0003", used) == "图片收藏 (24-0003).md"
    assert len(used) == 3


def test_r208_display_title_pure_tag_run_becomes_readable():
    assert bo.display_title("#AI免费生成视频#免费视频素材分享 #AI自动剪辑 #AI科普") == \
        "AI免费生成视频 · 免费视频素材分享 · AI自动剪辑 · AI科普"


def test_r208_display_title_mixed_keeps_text():
    # 有非标签正文时不动；clean_title 的尾部剥除语义保持（R206 已锁）
    assert bo.display_title("#这个杀手不太冷 稍有难度 加油～ #吉他") == \
        "#这个杀手不太冷 稍有难度 加油～"
    assert bo.display_title("五声音阶教学，快速学会") == "五声音阶教学，快速学会"


def _mk_row(media_kind):
    return {"title": "测试标题", "seq": 1, "author": "", "source_url": "",
            "media_kind": media_kind, "decision_layer": "core",
            "decision_status": "keep", "tags": [], "uid": "x"}


def _mk_extra(images=None, cover=None):
    return {"points": "", "summary": "摘要", "text": "", "ocr": "",
            "images": images or [], "cover_url": cover or "",
            "concepts": [], "tools": [], "questions": [], "value": ""}


def _mk_gone_row(uid="douyin:x"):
    row = _mk_row("video")
    row["uid"] = uid
    return row


def test_r208_image_note_renders_gallery_uncollapsed():
    url = "https://example.com/a.jpg"
    extra = _mk_extra(images=[url], cover="https://example.com/c.jpg")
    extra["ocr"] = "画面文字样本"
    _fname, full, imgs = bo.build_note(
        _mk_row("image"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "## 图片" in full
    assert "> [!example]-" not in full          # 图文类不再折叠
    assert full.index("## 图片") < full.index("> [!note]- 画面文字")  # 图片在 OCR 文字墙之前
    assert imgs == ["https://example.com/c.jpg", url]  # 封面+正图都登记待下载


def test_r208_video_note_keeps_collapsed_examples_at_end():
    url = "https://example.com/a.jpg"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), _mk_extra(images=[url]),
        "11-0002", "AI 与效率", {}, "ok")
    assert "## 图片" not in full
    assert "> [!example]- 原图（1 张，点击展开）" in full


def test_r210_gone_note_has_archived_status_and_warning():
    extra = _mk_extra()
    extra["gone_at"] = "2026-12-10T10:58:09+00:00"
    fname, full, _imgs = bo.build_note(
        _mk_gone_row(), extra, "11-0064", "AI 与效率", {}, "ok")
    # 2026-12-16 改名收口：「已失效/原内容已失效」旧口径作废，统一「已离库（非链接失效）」
    assert 'status: "已离库"' in full
    assert '失效日期: "2026-12-10"' in full
    assert "> [!warning] 已离库（非链接失效）" in full


def test_r210_platform_field_written():
    for uid, expect in (("douyin:x", "douyin"),
                        ("bilibili:BV1", "bilibili"),
                        ("wechatfav:x", "wechatfav"),
                        ("wps:abc123", "wps")):  # G1：WPS 不再兜底成抖音
        _fname, full, _i = bo.build_note(
            _mk_gone_row(uid), _mk_extra(), "11-0001", "AI 与效率", {}, "ok")
        assert f"platform: {expect}" in full


def test_r227_wps_archive_fields_and_quicklook():
    """G1：WPS 走档案式 frontmatter + 档案速览首屏，不渲染知识卡四段。"""
    row = _mk_gone_row("wps:abc123")
    row["title"] = "(2024.5.14)大连办事处费用项目稽核表.xlsx"
    row["source_url"] = "file:///C:/WPS%20Cloud/WPSDrive/x/费用表.xlsx"
    extra = _mk_extra()
    extra["summary"] = "大连办事处费用稽核汇总"
    extra["chars"] = 5000
    _fname, full, _i = bo.build_note(row, extra, "21-0001", "待归类", {}, "ok")
    for field in ("platform: wps", "type: 工作资料", "档案类别:", "系列:",
                  "期间: \"2024-05\"", "部门:", "文件格式: \"xlsx\"", "档案状态: \"正常\""):
        assert field in full, field
    assert "## 档案速览" in full
    assert "## 讲了什么" not in full and "## 要点" not in full
    assert "收藏/工作资料" in full and "收藏/抖音" not in full


def test_r227_non_wps_unchanged():
    """G1：非 WPS 条目渲染完全不变（知识卡四段仍在，不冒出档案字段）。"""
    row = _mk_gone_row("douyin:x")
    extra = _mk_extra()
    extra["summary"] = "摘要"
    _fname, full, _i = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert "## 讲了什么" in full  # 要点需 points 非空，此处只验四段入口未被 WPS 分支吞掉
    assert "档案类别:" not in full and "type: 收藏" in full


def test_r227_workdoc_meta_pure_functions():
    """G1：元数据纯函数——提取不到留空、不猜；系列归一去版本/期号。"""
    sys.path.insert(0, str(ROOT / "core"))
    from core import workdoc_meta as wm
    assert wm.normalize_series("(大连)竞赛活动明细表(111.xlsx") == "(大连)竞赛活动明细表"
    assert wm.normalize_series("营销工作会议纪要(十三).docx") == "营销工作会议纪要"
    assert wm.extract_period("(2021.5.14）大连办事处费用项目稽核表") == "2021-05"
    assert wm.extract_period("无日期报表") == ""
    assert wm.extract_dept("大连办事处费用申请") == "大连办事处"
    assert wm.extract_dept("费用申请") == ""
    assert wm.classify_doc("中秋采购协议") == "合同协议"
    assert wm.doc_status(50) == "空壳"
    assert wm.doc_status(5000, dup_hint=True) == "疑似重复"
    assert wm.doc_status(5000, parse_failed=True) == "解析失败"


def test_r227_work_base_generated():
    """G1：工作资料.base 三视图 + platform==wps 过滤。"""
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        old_nav = bo.NAV
        try:
            bo.NAV = _P(td)
            bo.write_bases({})
            txt = (bo.NAV / "工作资料.base").read_text(encoding="utf-8")
            assert 'platform == "wps"' in txt
            assert "按系列" in txt and "按期间" in txt and "待定与空壳" in txt
            assert '档案状态 == "空壳"' in txt
            home = (bo.NAV / "首页.md").read_text(encoding="utf-8")
            assert "工作资料.base" in home
        finally:
            bo.NAV = old_nav


def test_r210_rules_files_defined():
    assert len(bo.RULE_FILES) == 5
    assert set(bo.RULE_FILES) == {
        "收录标准.md", "领域定义.md", "命名与编号.md",
        "排版规范.md", "AI协作入口.md"}


def test_r210_gone_view_and_bases_migration_filters():
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        old_nav = bo.NAV
        try:
            bo.NAV = _P(td)
            bo.write_bases({})
            text = (bo.NAV / "离库存档.base").read_text(encoding="utf-8")
            assert 'status == "已离库"' in text
            dy = (bo.NAV / "抖音收藏.base").read_text(encoding="utf-8")
            # 迁移期双口径：platform 字段 + tag 兜底并存
            assert 'platform == "douyin"' in dy
            assert 'file.hasTag("收藏/抖音")' in dy
        finally:
            bo.NAV = old_nav


# ---- R210c 排版定版（开源惯例收敛 callout：删速览/斜体免责/删尾部标签行） ----


def test_r210c_no_overview_and_inline_disclaimer():
    extra = _mk_extra()
    extra["value"] = "适合想省钱的人"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    # 速览块删除：元数据唯一出处是 frontmatter 属性面板
    assert "[!info] 速览" not in full
    assert "编号 11-0001" not in full
    # 模型归纳从 callout 改斜体一行
    assert "> [!note] 模型归纳" not in full
    assert "*以上为模型归纳，原文未必直说*" in full
    # 尾部标签行删除：tags 已在 frontmatter
    assert "标签：#收藏" not in full
    # 作者只在 frontmatter，不再在正文重复
    row = _mk_row("video")
    row["author"] = "某博主"
    _f2, full2, _i2 = bo.build_note(row, extra, "11-0001", "AI 与效率", {}, "ok")
    assert full2.count("某博主") == 1  # 仅 frontmatter author 一处


def test_r210c_conclusion_first_section_order():
    extra = _mk_extra()
    extra["points"] = "甲|乙"
    extra["questions"] = ["问题一"]
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert full.index("## 讲了什么") < full.index("## 要点")
    assert full.index("## 要点") < full.index("## 可能问到")


def test_r210c_gone_warning_first_screen():
    extra = _mk_extra()
    extra["gone_at"] = "2026-12-10T10:58:09+00:00"
    _fname, full, _imgs = bo.build_note(
        _mk_gone_row(), extra, "11-0064", "AI 与效率", {}, "ok")
    # 风险提示紧贴标题，先于第一屏内容
    assert full.index("> [!warning] 已离库（非链接失效）") < full.index("## 讲了什么")


def test_r210c_rule_doc_layout_v2():
    doc = bo.RULE_FILES["排版规范.md"]
    assert "元数据唯一出处" in doc
    assert "callout 收敛 4 种" in doc
    assert "> [!info]" not in doc           # 结构清单不再有速览
    assert "> [!abstract]" not in doc       # 结构清单不再有 abstract
    assert "已移除" in doc and "尾部标签行" in doc


def test_r210c_sweep_orphans(tmp_path, monkeypatch):
    # 孤儿 = no 不在本轮 planned 全集的 AUTO 笔记（分类迁移残留）
    collect = tmp_path / "collect"
    collect.mkdir()

    def note(no, user_content=bo.USER_DEFAULT):
        return (f'---\nno: "{no}"\n---\n{bo.AUTO_BEGIN}\n正文\n{bo.AUTO_END}\n'
                f'{bo.USER_BEGIN}{user_content}{bo.USER_END}\n')

    orphan = collect / "旧笔记.md"
    orphan.write_text(note("11-3619"), encoding="utf-8")
    # 手写孤儿：USER 区有内容 → 保留
    manual = collect / "手写孤儿.md"
    manual.write_text(
        note("11-0002", "\n\n## 我的笔记\n\n我的心得\n"), encoding="utf-8")
    # 规则区/无 AUTO 的文件不动
    rule = collect / "规则说明.md"
    rule.write_text('no: "11-9999"\n普通文档', encoding="utf-8")
    # 本轮有效笔记不动
    valid = collect / "有效.md"
    valid.write_text(note("11-0001"), encoding="utf-8")
    monkeypatch.setattr(bo, "COLLECT", collect)
    monkeypatch.setattr(bo, "PENDING", tmp_path / "pending")
    monkeypatch.setattr(bo, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(bo, "MOVE_LOG", tmp_path / "moves.jsonl")
    (tmp_path / "pending").mkdir()
    (tmp_path / "archive").mkdir()
    deleted, kept = bo.sweep_orphans(
        {"no:11-0001", "no:11-0003"}, {"no:12-0005"})
    assert deleted == 1 and not orphan.exists()
    # E7：清理改成「移动到归档区」，不是 unlink——可回滚且留审计日志
    assert (tmp_path / "archive" / "自动清理孤儿" / "旧笔记.md").exists()
    assert (tmp_path / "moves.jsonl").exists()
    assert kept == [str(manual)] and manual.exists()   # 手写孤儿保留
    assert rule.exists() and valid.exists()

    # 离库迁移：条目已离库（no 沿用原槽位），主卷旧位置的文件是孤儿，
    # 离库存档区里同 no 的新文件是正主不能删
    stale = collect / "已离库旧主卷.md"
    stale.write_text(note("12-0005"), encoding="utf-8")
    gone_keep = tmp_path / "archive" / "离库存档"
    gone_keep.mkdir()
    gone_valid = gone_keep / "离库区正主.md"
    gone_valid.write_text(note("12-0005"), encoding="utf-8")
    deleted2, _kept2 = bo.sweep_orphans(
        {"no:11-0001", "no:11-0003"}, {"no:12-0005"})
    assert deleted2 == 1 and not stale.exists() and gone_valid.exists()


# ---- R210d：无口播条目画面文字内联 + 相关条目 label 净化 ----


def test_r210d_weak_speech_ocr_inline():
    extra = _mk_extra()
    extra["ocr"] = "[关键帧] 1) 「画面」：发言稿模板"
    extra["weak_speech"] = True
    extra["summary"] = "摘要仅供参考"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    # 画面文字是这类条目的正文主体：内联展开，不再折叠
    assert "## 画面文字" in full
    assert "[关键帧] 1) 「画面」：发言稿模板" in full
    assert "> [!note]- 画面文字" not in full


def test_r210d_no_verifiable_ocr_inline_outside_show_derived():
    extra = _mk_extra()
    extra["ocr"] = "唯一的画面文字内容"
    extra["no_verifiable_body"] = True
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "## 画面文字" in full and "唯一的画面文字内容" in full
    assert "> [!note]- 画面文字" not in full


def test_r210d_normal_video_ocr_still_collapsed():
    extra = _mk_extra()
    extra["text"] = "有正常口播原文"
    extra["ocr"] = "字幕证据，补充性质"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "> [!note]- 画面文字（9 字，点击展开）" in full
    assert "## 画面文字" not in full          # 有口播的条目 OCR 不内联


def test_r210d_related_label_strips_tags():
    extra = _mk_extra()
    extra["related"] = [
        {"no": "11-0002", "title": "年会上如何讲话显得你有领导力#企业管理#领导力"},
        {"no": "11-0003", "title": "#AI免费生成视频#素材分享"},
    ]
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率",
        {"11-0002": "11-0002", "11-0003": "11-0003"}, "ok")
    assert "[[11-0002|年会上如何讲话显得你有领导力]]" in full
    # 纯标签串标题转可读形式
    assert "[[11-0003|AI免费生成视频 · 素材分享]]" in full


# ---- R210e：占位句防御剥离 + 无口播 OCR 内联扩展 ----


def test_r210e_placeholder_stripped_from_quote():
    extra = _mk_extra()
    extra["text"] = "真实正文内容第一段。\n\n> 未取得文章正文，已保留原链接。文章可能需要在微信验证，或已被删除。"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "真实正文内容第一段。" in full
    assert "未取得文章正文" not in full
    assert "口播原文（10 字" in full     # 字数按剥离后计


def test_r210e_pure_shell_no_quote_and_ocr_inline():
    extra = _mk_extra()
    extra["text"] = "> 未取得文章正文，已保留原链接。文章可能需要在微信验证，或已被删除。"
    extra["ocr"] = "画面里只有标题文字"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    # 纯壳：占位句剥光后不渲染 quote；OCR 内联为正文
    assert "[!quote]" not in full
    assert "## 画面文字" in full and "画面里只有标题文字" in full


def test_r210e_no_text_no_marker_ocr_inline():
    # 19-0009 类：faith=ok、无 weak 标记、无口播原文，OCR 短被折叠 → 空洞
    extra = _mk_extra()
    extra["ocr"] = "[关键帧] 画面：训练画面。文字：单欢欢"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "## 画面文字" in full
    assert "> [!note]- 画面文字" not in full


def test_r210e_normal_text_keeps_collapsed_ocr():
    extra = _mk_extra()
    extra["text"] = "有正常口播原文"
    extra["ocr"] = "字幕证据"
    _fname, full, _imgs = bo.build_note(
        _mk_row("video"), extra, "11-0001", "AI 与效率", {}, "ok")
    assert "> [!quote]- 口播原文" in full          # 正常条目 quote 保留
    assert "> [!note]- 画面文字" in full           # OCR 维持折叠
    assert "## 画面文字" not in full


# ---- R210 二次修正层（用户 16:35 拍板的三分规则 + 三轮误伤收紧） ----

import plan_structure as ps  # noqa: E402


def _base_cls(domain):
    return {"intent": "learn", "domains": [domain], "needs_review": False,
            "intent_inferred": True, "intent_source": "fallback",
            "d_score": 1, "i_score": 0}


def test_r210_ppt_rule_three_way_split():
    # 汇报场景 → business
    got = ps._r210_recorrect(
        "不会写PPT的我，如何用AI做出让老板惊艳的年终汇报", _base_cls("ai"))
    assert got["domains"][0] == "business"
    assert "_r210" in got
    # 模板设计 → design
    got = ps._r210_recorrect("AI一键美化ppt工具-PPTUP", _base_cls("ai"))
    assert got["domains"][0] == "design"
    # AI 工具/提示词 → ai
    got = ps._r210_recorrect("封神！这个AI做PPT绝了！", _base_cls("design"))
    assert got["domains"][0] == "ai"


def test_r210_tool_words_not_marketing_words():
    # 「神器」是带货万能词：擦窗器不能因它判成软件
    got = ps._r210_recorrect("轻巧简易的擦窗器，特好上手#擦窗神器", _base_cls("home"))
    assert got["domains"][0] == "home"
    # 真软件信号要命中
    got = ps._r210_recorrect("吊打某雷｜老司机私藏的磁力下载神器", _base_cls("home"))
    assert got["domains"][0] == "hardware"
    # 「系统学习」「Pol Star」「白嫖干货」不触发（三轮实测误伤样本）
    got = ps._r210_recorrect(
        "【财经公开课】股票投资入门30讲，系统学习股票投资", _base_cls("business"))
    assert got["domains"][0] == "business"
    got = ps._r210_recorrect("2000公里的BRZ就要清洁内饰？Pol Star使用体验", _base_cls("home"))
    assert got["domains"][0] == "home"
    got = ps._r210_recorrect("纯干货允许白嫖，KTV唱歌声乐教程", _base_cls("music"))
    assert got["domains"][0] == "music"


def test_r210_business_sports_and_music_piracy():
    got = ps._r210_recorrect("工资帽和阵容搭配推荐", _base_cls("business"))
    assert got["domains"][0] == "sports"
    got = ps._r210_recorrect("各大音乐平台VIP付费歌曲免费下载神器", _base_cls("music"))
    assert got["domains"][0] == "hardware"
    # 音频插件是正经音乐内容，不能被误迁
    got = ps._r210_recorrect("混响插件 iZotope Neoverb v1.2.0", _base_cls("music"))
    assert got["domains"][0] == "music"


def test_r210_personal_info_goes_unclassified():
    got = ps._r210_recorrect("大连各派出所联系方式.xls", _base_cls("ai"))
    assert got["domains"] == []
    got = ps._r210_recorrect("辽宁沈阳和平区皮皮收 18842645558", _base_cls("estate"))
    assert got["domains"] == []
    # 抖音长数字 ID 不是手机号（首轮实测误伤样本）
    got = ps._r210_recorrect("Douyin favorite 7149169992913800489", _base_cls("fashion"))
    assert got["domains"] == ["fashion"]


# ---- R211：wiki 概念层（目录先行） ----

def _hit(term, d, uid, no, domain, title):
    return {"term": term, "def": d, "uid": uid, "no": no,
            "domain": domain, "title": title}


def test_r211_aggregate_aliases_and_threshold():
    hits = [
        _hit("MCP", "模型上下文协议", "u1", "11-0001", "AI 与效率", "甲"),
        _hit("mcp", "另一种表述", "u2", "11-0002", "AI 与效率", "乙"),
        _hit("智能体", "自动执行任务的系统", "u1", "11-0001", "AI 与效率", "甲"),
        _hit("Agent", "同上", "u3", "11-0003", "商业与职场", "丙"),
        _hit("RAG", "检索增强", "u1", "11-0001", "AI 与效率", "甲"),
    ]
    agg = bo.aggregate_concepts(hits)
    # 大小写归并：MCP/mcp 同键，展示词取先见形态
    assert len(agg) == 3
    mcp = agg[bo.concept_key("MCP")]
    assert mcp["display"] == "MCP" and len(mcp["entries"]) == 2
    # 别名归并：智能体→Agent
    agent = agg[bo.concept_key("Agent")]
    assert agent["display"] == "Agent" and len(agent["entries"]) == 2
    # 相邻共现：u1 里 MCP/智能体(归并后 Agent)/RAG 两两共现
    assert mcp["neighbors"][bo.concept_key("Agent")] == 1
    assert mcp["neighbors"][bo.concept_key("RAG")] == 1


def test_r211_render_page_and_dangling_neighbor_filter():
    agg = bo.aggregate_concepts([
        _hit("MCP", "模型上下文协议", "u1", "11-0001", "AI 与效率", "标题甲"),
        _hit("MCP", "模型上下文协议", "u2", "11-0002", "数码与工具", "标题乙"),
        _hit("孤词", "只有一条笔记", "u1", "11-0001", "AI 与效率", "标题甲"),
    ])
    # 孤词只有 1 条 → 不立页，相邻双链必须过滤掉它（防悬空）
    linked = {a["display"] for a in agg.values()
              if len(a["entries"]) >= bo.CONCEPT_MIN}
    assert "孤词" not in linked
    fname, full = bo.render_concept_page(
        "MCP", agg[bo.concept_key("MCP")], linked)
    assert fname == "MCP.md"
    assert "type: concept" in full and "entries: 2" in full
    assert "- 模型上下文协议" in full
    assert "[[11-0001|标题甲]]" in full and "[[11-0002|标题乙]]" in full
    assert "[[孤词]]" not in full


# ---- R212：静默降级守卫 ----

def _import_summarize_batch():
    import summarize_batch
    return summarize_batch


def test_r212_degradation_check_thresholds():
    sb = _import_summarize_batch()
    rich = {"summary": "摘要" * 200, "points": ["要点" * 50] * 5,
            "value": "适合" * 50, "questions": ["问题" * 20] * 5}
    # 输出充足 → 不告警
    assert sb.degradation_check(4000, rich) == ""
    # 源太短 → 不判
    assert sb.degradation_check(500, {"summary": "短"}) == ""
    # 输出异常收缩 → 告警
    thin = {"summary": "一句话摘要", "points": [], "value": "",
            "questions": []}
    warn = sb.degradation_check(8000, thin)
    assert warn.startswith("R212") and "静默降级" in warn


# ---- R213：转写截断守卫 ----

def _import_coverage():
    import check_transcript_coverage as cv
    return cv


def test_r213_ts_coverage_pure_function():
    import json
    cv = _import_coverage()
    assert cv.ts_coverage(None, 100) is None
    assert cv.ts_coverage("[]", 100) is None
    assert cv.ts_coverage("不是json", 100) is None
    assert cv.ts_coverage(json.dumps([[0.0, 27.0, "前段"], [27.0, 1620.0, "后段"]]),
                          9240.0) == 1620.0 / 9240.0
    # 段末覆盖到 95% → 正常
    assert cv.ts_coverage(json.dumps([[0.0, 95.0, "x"]]), 100.0) == 0.95


def test_r213_music_exempt_and_hard_gate():
    import json
    cv = _import_coverage()
    # 音乐豁免词命中
    assert cv.is_music_like("人间天堂（和声伴奏）歌词版")
    assert cv.is_music_like("40分钟歌曲合集 睡觉散步")
    assert not cv.is_music_like("如何用Gemini反推出准确的提示词")
    # 截断嫌疑判定口径:覆盖低+chars≥100 才算;纯音乐稀疏人声(4字)不算
    segs = json.dumps([[0.0, 5.0, "人间天堂"]])
    cov = cv.ts_coverage(segs, 206.0)
    assert cov is not None and cov < cv.COVER_MIN
    # chars=4 < 100 → 不满足硬信号(soft/music 路径处理)
    assert cv.HARD_MIN_DURATION == 60.0 and cv.COVER_MIN == 0.70


# ---- R204:KDocs API 客户端与云盘拉取(12-15 拍板走 API 路线) ----

def _import_kdocs():
    import kdocs_client
    import pull_wps_cloud
    return kdocs_client, pull_wps_cloud


def test_r204_pull_norm_rel_and_mtime_defensive():
    """flat 接口字段名未实测,norm_rel/mtime 多候选防御解析。"""
    kc, pull = _import_kdocs()
    # path 字段优先
    assert pull.norm_rel({"path": "报表/销售.xlsx", "fname": "x.xlsx"}) == "报表/销售.xlsx"
    # 无 path 退 fname
    assert pull.norm_rel({"fname": "a.docx"}) == "a.docx"
    # 全空退 file_token
    assert pull.norm_rel({"file_token": "tok123"}) == "tok123"
    assert pull.file_mtime_size({"mtime": 1700, "fsize": 5}) == (1700, 5)
    assert pull.file_mtime_size({}) == (0, 0)


def test_r204_pull_state_daily_reset(tmp_path, monkeypatch):
    kc, pull = _import_kdocs()
    monkeypatch.setattr(pull, "STATE", tmp_path / "pull-state.json")
    st = pull.load_state()
    st["downloads_today"] = 300
    st["files"] = {"tok": {"name": "a.xlsx", "size": 1, "mtime": 1, "path": "x"}}
    st["online_docs"] = ["a.khi"]
    pull.save_state(st)
    st2 = pull.load_state()
    assert st2["downloads_today"] == 300          # 同日不重置
    assert "tok" in st2["files"] and st2["online_docs"] == ["a.khi"]
    # 跨天重置:改 state 里的 date 字段
    raw = json.loads((tmp_path / "pull-state.json").read_text(encoding="utf-8"))
    raw["date"] = "2000-01-01"
    (tmp_path / "pull-state.json").write_text(json.dumps(raw), encoding="utf-8")
    st3 = pull.load_state()
    assert st3["downloads_today"] == 0            # 新一天额度回满
    assert "tok" in st3["files"]                  # 但已拉清单保留(断点续传)


def test_r204_kdocs_credentials_missing_message():
    kc, _pull = _import_kdocs()
    with pytest.raises(kc.KdocsError, match="developer.kdocs.cn"):
        kc.load_credentials()          # 项目内未放凭证 → 报错带指引


# ---- R204b:公司报表桶隔离(解析期分流,报表类永不投 ima) ----

def _import_wps():
    import ingest_wps
    return ingest_wps


def test_r204b_is_report_keyword_policy():
    wps = _import_wps()
    # 命中:dry-run 实测的公司报表文件名(宁宽勿漏)
    for name in ("辽宁大区-促销费用申请明细.xlsx", "2026露露产品春节订货会政策.docx",
                 "1.辽宁大区-消化亦茶亦水产品活动申请签呈.pdf", "商超宣传统计（春节大促）.xlsx",
                 "营销工作会议纪要(十三).docx", "大连办李洪冰个人信息表.xlsx",
                 "各大区中秋期间主要商超销售额同期对比统计.xls", "销售进度表.xlsx"):
        assert wps.is_report(Path(name)), name
    # 不命中:知识/个人类
    for name in ("乘法口诀表 二年级人教.pdf", "重要：EA及EPIC端打补丁需修改代码教程.doc",
                 "镜头表.csv", "龙柱.png"):
        assert not wps.is_report(Path(name)), name


def test_r204b_report_manifest_rows_shape():
    """报表桶清单行形态:kind=wps + bucket=公司报表(ingest_sources 可直接吃)。"""
    wps = _import_wps()
    row = {"kind": "wps", "target": r"C:\x\销售统计.xlsx",
           "title": "销售统计", "bucket": "公司报表", "platform": "wps"}
    assert row["kind"] == "wps" and row["bucket"] == "公司报表"
    # 主循环口径:报表桶文件命中即 continue,不进 ima manifest —— 用函数单测验证
    assert wps.is_report(Path(row["target"]))


# ---- R214:概念矛盾检测(LLM 批,内容级 lint 第三件) ----

def _import_cc():
    import detect_concept_conflicts as cc
    return cc


def test_r214_group_hits_alias_and_threshold():
    cc = _import_cc()
    hits = [
        {"term": "智能体", "def": "自动执行的系统", "uid": "u1",
         "title": "甲", "first_seen": "2026-01-01T00:00:00"},
        {"term": "Agent", "def": "另一种说法", "uid": "u2",
         "title": "乙", "first_seen": "2026-02-01T00:00:00"},
        {"term": "RAG", "def": "检索增强", "uid": "u1",
         "title": "甲", "first_seen": "2026-01-01T00:00:00"},
        {"term": "MCP", "def": "协议", "uid": "u3",
         "title": "丙", "first_seen": "2026-03-01T00:00:00"},
    ]
    groups, display = cc.group_hits(hits)
    # 别名归并:智能体→Agent 同组;def/uid/时间关联保留
    assert len(groups[cc.concept_key("Agent")]) == 2
    assert groups[cc.concept_key("Agent")][0]["def"] == "自动执行的系统"
    assert display[cc.concept_key("Agent")] == "Agent"
    # 单次概念保留(不设门槛,门槛在 main 过滤 >=2)
    assert len(groups[cc.concept_key("RAG")]) == 1


def test_r214_self_retracted_detection():
    cc = _import_cc()
    # reason 含自我推翻措辞 → 弱信号
    assert cc._self_retracted(
        {"clean": False},
        {"reason": "…故不构成确凿的 contradiction 或 outdated。因此，clean: true。"})
    # 整组 clean=true 仍报条目 → 弱信号
    assert cc._self_retracted({"clean": True}, {"reason": "说法不同"})
    # 正常确凿问题 → 不降级
    assert not cc._self_retracted(
        {"clean": False}, {"reason": "两条定义对同一事实互斥。"})


# ---- E7：可回滚清单 / uid 稳定身份 / 目录自愈 ----


def _e7_row(uid="douyin:e7-1"):
    return {"title": "E7 测试", "seq": 7, "author": "", "source_url": "",
            "media_kind": "video", "decision_layer": "core",
            "decision_status": "keep", "tags": [], "uid": uid}


def _e7_extra():
    return {"points": "", "summary": "摘要", "text": "", "ocr": "",
            "images": [], "concepts": [], "tools": [], "questions": [],
            "value": ""}


def test_e7_uid_frontmatter_and_fingerprint():
    _f, full, _i = bo.build_note(
        _e7_row("douyin:e7-1"), _e7_extra(), "11-0001", "AI 与效率", {}, "ok")
    assert 'uid: "douyin:e7-1"' in full
    assert 'no: "11-0001"' in full and "seq: 7" in full
    # 只换 uid 也要换指纹，否则老笔记永远拿不到 uid
    assert bo.content_fingerprint("同一段正文", "douyin:a") != \
        bo.content_fingerprint("同一段正文", "douyin:b")


def test_e7_uid_only_change_rewrites_existing_note(tmp_path):
    path = tmp_path / "note.md"
    _f, before, _i = bo.build_note(
        _e7_row("douyin:old"), _e7_extra(), "11-0001", "AI 与效率", {}, "ok")
    path.write_text(before, encoding="utf-8")
    _f, after, _i = bo.build_note(
        _e7_row("douyin:new"), _e7_extra(), "11-0001", "AI 与效率", {}, "ok")
    assert bo.write_user_preserved(path, after)
    assert 'uid: "douyin:new"' in path.read_text(encoding="utf-8")


def test_e7_note_identity_uid_first_then_legacy():
    text = ('---\nuid: "douyin:abc"\nno: "21-5083"\nseq: 5083\n---\n'
            f'{bo.AUTO_BEGIN}\n正文\n{bo.AUTO_END}\n')
    assert bo.note_identity(text) == {
        "uid:douyin:abc", "no:21-5083", "seq:5083"}
    legacy = '---\nno: "21-5083"\nseq: 5083\n---\n'
    assert bo.note_identity(legacy) == {"no:21-5083", "seq:5083"}


def test_e7_plan_apply_moves_batched_and_idempotent(tmp_path, monkeypatch):
    collect = tmp_path / "collect"
    collect.mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (collect / name).write_text(
            f'---\nno: "99-9001"\n---\n{bo.AUTO_BEGIN}\n正文\n{bo.AUTO_END}\n',
            encoding="utf-8")
    monkeypatch.setattr(bo, "COLLECT", collect)
    monkeypatch.setattr(bo, "PENDING", tmp_path / "pending")
    monkeypatch.setattr(bo, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(bo, "MOVE_LOG", tmp_path / "moves.jsonl")
    (tmp_path / "pending").mkdir()
    (tmp_path / "archive").mkdir()

    moves, _kept = bo.plan_orphan_moves(set())
    assert len(moves) == 3
    moved, remaining = bo.apply_moves(moves, batch=2, log_kind="orphan")
    assert (moved, remaining) == (2, 1)
    moved2, remaining2 = bo.apply_moves(moves, batch=2, log_kind="orphan")
    assert (moved2, remaining2) == (1, 0)   # 源已消失＝幂等跳过
    trash = tmp_path / "archive" / "自动清理孤儿"
    assert len(list(trash.glob("*.md"))) == 3
    assert len((tmp_path / "moves.jsonl").read_text(
        encoding="utf-8").splitlines()) == 3
    # 已归档的孤儿不会被下一轮 plan 再搬一次
    again, _ = bo.plan_orphan_moves(set())
    assert again == []


def test_e7_ensure_vault_layout_creates_all_dirs(tmp_path, monkeypatch):
    target = tmp_path / "vault"
    dirs = tuple(target / d.relative_to(bo.VAULT) for d in bo.VAULT_DIRS)
    monkeypatch.setattr(bo, "VAULT_DIRS", dirs)
    bo.ensure_vault_layout()
    assert all(d.is_dir() for d in dirs)
    assert (target / "10-知识库" / "00-导航").is_dir()
    assert (target / "10-知识库" / "04-工作资料").is_dir()


# ---- P1（12-17 用户拍板 B）：大表外链根治 ----
# 2026-12-18 修订：源文件缺失时不再内联全文（改为「摘要+首段+缺失提示+外链位」），
# 实测旧规则把 vault 从 98MB 撑到 1.9GB（218 份大表全文内联，合计 1.84GB）。

def test_p1_external_link_rule_below_threshold_returns_none(tmp_path):
    f = tmp_path / "表.xlsx"
    f.write_text("x", encoding="utf-8")
    src = "file:///" + str(f).replace("\\", "/")
    assert bo.external_link_rule({"source_url": src}, "x" * 99999) is None


def test_p1_external_link_rule_missing_source_marks_degraded(tmp_path):
    """源文件缺失 → 返回降级标记（不再内联全文），且保留原路径外链位。"""
    src = "file:///" + str(tmp_path / "不存在.xlsx").replace("\\", "/")
    r = bo.external_link_rule({"source_url": src}, "x" * 200000)
    assert r is not None
    assert r["source_missing"] is True
    assert r["url"] == src
    assert r["label"] == "不存在"


def test_p1_external_link_rule_missing_source_no_paren1_fallback(tmp_path):
    """源文件与 (1) 重名副本都不在 → 仍是降级标记，不静默回退到全文内联。"""
    src = "file:///" + str(tmp_path / "报表(1).xlsx").replace("\\", "/")
    r = bo.external_link_rule({"source_url": src}, "x" * 200000)
    assert r is not None and r["source_missing"] is True


def test_p1_external_link_rule_non_file_scheme_returns_none():
    assert bo.external_link_rule({"source_url": "https://a.com/x"}, "x" * 200000) is None


def test_p1_external_link_rule_existing_source_returns_link(tmp_path):
    f = tmp_path / "报表.xlsx"
    f.write_text("x", encoding="utf-8")
    src = "file:///" + str(f).replace("\\", "/")
    r = bo.external_link_rule({"source_url": src}, "x" * 200000)
    assert r is not None
    assert "source_missing" not in r
    assert r["url"].startswith("file:///")
    assert r["label"] == "报表"


def test_p1_external_link_rule_recovers_paren1_duplicate(tmp_path):
    f = tmp_path / "报表.xlsx"
    f.write_text("x", encoding="utf-8")
    missing = "file:///" + str(tmp_path / "报表(1).xlsx").replace("\\", "/")
    r = bo.external_link_rule({"source_url": missing}, "x" * 200000)
    assert r is not None and r["label"] == "报表"
    assert "source_missing" not in r
    assert "%3A" not in r["url"]   # 盘符冒号不能被编码
    assert r["url"].startswith("file:///C:/")


def test_p1_excerpt_head_cuts_at_line_boundary():
    """首段截断必须落在换行处，别把表格行切成半行。"""
    text = "\n".join(f"| 行{i} | 值{i} |" for i in range(200))
    head = bo.excerpt_head(text, 120)
    assert head.endswith("…（后续内容略，完整表格见源文件）")
    body_lines = [ln for ln in head.splitlines() if ln.startswith("|")]
    assert all(ln.count("|") == 3 for ln in body_lines)
    assert len(head) < 200


def test_p1_excerpt_head_short_text_untouched():
    assert bo.excerpt_head("短文本", 2000) == "短文本"
