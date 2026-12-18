"""R241（2026-12-18）：三个判据口径 bug + 指纹盲区的回归测试。

背景：人工复核队列里 15 条，诊断后发现其中 8 条是**判据 bug** 造成的误伤，
不是内容真有问题：

  ① 关键帧**单行多段**格式漏分段：「1)「画面」：… 2)「文字」：…」里第 2 段
     标记不在行首 → 真实画面文字整段被归进描述侧丢弃 → 证据字数判 0
     → 「正文无可核验内容」→ 全库 87 条受影响（74 条从 0 字变 >0）。
  ② 机械回溯的**版本号匹配过严**：iOS14.4-14.5（连字符两侧是两个版本号）、
     beta25.0（摘要写 5.0）、v26100.1742（摘要写 0.1742）三种合法写法
     被判「编造版本号」。
  ③ **纯英文标签**被 ``_EN_FUNCTION_WORD`` 过滤整段杀掉：吉他指法表
     「Amaj9 / C#m7 / Aadd9」这类真实画面文字算成 0 字。

外加指纹盲区：①②③ 改的都是「同一份 OCR 原文怎么解析」，原文没变 →
``decision_fingerprint`` 不变 → ``redecide_stale`` 不知道要重判 →
库里判定与现码漂移（Q139 红灯）。所以**解析结果必须进指纹**。
"""
from __future__ import annotations


def _pack(**kw):
    from core.evidence import EvidencePack
    base = dict(uid="", title="", asr_polished="", asr_raw="", ocr_text="")
    base.update(kw)
    return EvidencePack(**base)


# ── ① 关键帧单行多段 ─────────────────────────────────────────
def test_keyframe_inline_numbered_marker_splits_text_segment():
    """单行「1)「画面」：… 2)「文字」：…」必须把「文字」段切出来。"""
    from core.keyframe_text import split, onscreen_only
    ocr = ("[关键帧] 1) 「画面」：一个男人弹着吉他，展示不同和弦的指法。"
           "2) 「文字」：Amaj9\n11fr\nC#m7")
    desc, on = split(ocr)
    assert "Amaj9" in on, f"「文字」段没被切出来：onscreen={on!r}"
    assert "C#m7" in on
    assert "展示不同和弦" not in on, "画面描述段不该混进画面文字"
    assert "展示不同和弦" in desc


def test_keyframe_line_start_markers_still_split():
    """多行格式（每段一行）不能被回归——那是最常见写法。"""
    from core.keyframe_text import split
    ocr = ("[关键帧] 1)「画面」：一位歌手在录音棚演唱。\n"
           "2)「文字」：混音前\n最后来个delay让混响尾巴甩起来")
    desc, on = split(ocr)
    assert "混音前" in on
    assert "delay" in on
    assert "歌手" in desc


def test_inline_number_marker_needs_numbered_context():
    """没有编号标记时，行内的「文字」两个字不能被当分段点。

    这条守的是原设计的本意：正文里出现「文字」二字不能触发切段。
    """
    from core.keyframe_text import split
    ocr = "[关键帧] 画面：这是一段描述，里面提到文字两个字，但没有编号标记。"
    desc, on = split(ocr)
    assert on == "", f"不该切出画面文字段：{on!r}"
    assert "提到文字" in desc


def test_ocr_evidence_chars_counts_inline_text_segment():
    """修好后，「海边的曼彻斯特」那条的画面文字有效字应 ≥20。"""
    from core.evidence import ocr_evidence_chars
    ocr = ("[关键帧] 1) 「画面」：这是电影《海边的曼彻斯特》的剧照展示，"
           "呈现了雪景街道和人物行走的场景。"
           "2) 「文字」：2016奥斯卡电影 落寞氛围；这部影片部分清冷影调 "
           "季节的落寞 影迷能找到一种静谧的观影氛围")
    assert ocr_evidence_chars(ocr) >= 20


# ── ② 版本号匹配 ─────────────────────────────────────────────
def test_fabricated_tokens_accepts_hyphen_separated_versions():
    """iOS14.4-14.5：连字符两侧是两个独立版本号，删掉连字符会粘成一个。"""
    from scripts.faithfulness_check import fabricated_tokens
    pack = _pack(title="『免费·更新』坐等iOS14.4-14.5越狱丨iOS8时代最爱的字体")
    assert fabricated_tokens(pack, "介绍 iOS 14.5 越狱及 iOS 8 时代字体资源") == []
    assert fabricated_tokens(pack, "介绍 iOS 14.4 越狱及 iOS 8 时代字体资源") == []


def test_fabricated_tokens_accepts_truncated_version():
    """beta25.0 / v26100.1742：摘要写省略前导位或前缀的版本号不算编造。"""
    from scripts.faithfulness_check import fabricated_tokens
    pack_a = _pack(title="PS beta25.0更新 mac+win（含安装包、教程）")
    assert fabricated_tokens(pack_a, "PS beta25.0 版已对中国区开放，Mac 和 Windows 均可使用") == []
    pack_b = _pack(title="【Z-OS】更加稳定流畅的纯净版系统：Windows 11 24H2 v26100.1742 精简版")
    assert fabricated_tokens(pack_b, "展示 Z-OS 制作的 Windows 11 24H2 v26100.1742 精简版系统") == []


def test_fabricated_tokens_still_catches_real_fabricated_version():
    """放宽不能变成放水：证据里完全没有的版本号仍要抓出来。"""
    from scripts.faithfulness_check import fabricated_tokens
    pack = _pack(title="某软件 3.0 正式发布，功能更新")
    toks = fabricated_tokens(pack, "介绍某软件 9.9 版本新增的批量导出功能")
    assert toks, "证据里没有的版本号必须仍被判编造"
    assert any("9.9" in t["claim"] for t in toks)


# ── ③ 英文/数字标签 ──────────────────────────────────────────
def test_english_tag_items_recognise_chord_table():
    from core.evidence import ocr_tag_items, has_verifiable_body
    ocr = ("[关键帧] 1)「画面」：一个男人弹着吉他，展示不同和弦的指法。"
           "2)「文字」：Amaj9\n11fr\nC#m7\n8fr\nAadd9\n5fr")
    assert ocr_tag_items(ocr) == ["Amaj9", "C#m7", "Aadd9"]
    assert has_verifiable_body(0, ocr) is True


def test_english_tag_items_exclude_plain_words_and_watermarks():
    """普通英文单词与全大写水印不能算标签，否则等于放水。"""
    from core.evidence import ocr_tag_items
    ocr = ("[关键帧] 1)「画面」：一件衣服的细节展示。"
           "2)「文字」：About\nChrome\nPRIVATE\nCUSTOM\nMATEUS DANIEL CAETANO")
    assert ocr_tag_items(ocr) == []


def test_has_verifiable_body_accepts_english_tag_table():
    from core.evidence import has_verifiable_body
    ocr = ("[关键帧] 1)「画面」：一个男人弹着吉他。2)「文字」：Amaj9\nC#m7\nAadd9")
    # 口播 0 字、OCR 散文有效字 0，但标签清单 ≥3 → 有可核验正文
    assert has_verifiable_body(0, ocr) is True
    # 只有一个标签不够
    assert has_verifiable_body(0, ocr.replace("C#m7\n", "").replace("Aadd9\n", "")) is False


# ── ④ 指纹必须覆盖「解析结果」 ─────────────────────────────────
def test_decision_fingerprint_tracks_evidence_sufficiency(monkeypatch):
    """同一份 OCR 原文、**不同解析口径** → 指纹必须变。

    这是 R241 的核心补丁：①②③ 改的都是解析逻辑，原文没变 → 指纹不变 →
    redecide_stale 不重判 → 库里判定与现码漂移（Q139 红灯）。
    """
    import core.forms as forms
    from core.forms import decision_fingerprint as df
    base = {
        "title": "吉他教学", "ocr_text": "[关键帧] 1)「画面」：x。2)「文字」：无",
        "transcript_text": "x" * 60, "polished": "", "keyframe_status": "done",
        "summary": "讲了指法", "keep_status": "drop", "keep_score": 3,
        "keep_reason": "规则:推销", "media_kind": "video",
        "image_urls": "", "cover_url": "",
    }
    f0 = df(base)
    assert f0.count("|") == 2          # 指纹 12 + kf + 8 位尾哈希（格式不变）
    monkeypatch.setattr(forms, "ocr_tag_items", lambda ocr: ["A", "B", "C"])
    assert df(base) != f0, "解析结果变了，指纹必须变"
