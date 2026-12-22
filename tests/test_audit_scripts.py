#!/usr/bin/env python
"""scripts/audit/ 下 15 个只读审计脚本的回归测试（R270，2026-12-19）。

背景：
  scripts/audit/ 的脚本都是**顶层直接执行 SQL 的一次性审计工具**，
  import 就会跑 —— 所以不能直接 `import` 测试（会连带执行审计）。
  R270 的做法：**只把可测的纯函数抽出来测**，不测「跑起来没报错」
  （那是实跑验证的职责，见 output/ 里的审计报告）。

  本文件覆盖三个真正有判定逻辑的纯函数：
    ① scan_lyric_evidence.suspicious_reasons —— 歌词/复读形态判据
    ② audit_summary_grounding.pieces —— 摘要接地度比对用的切词
    ③ fix_fab_tokens_q74._apply_repl —— 事实性 token 替换

  断言全部按**代码实际行为**写（先跑一遍取值再写断言），
  不按注释猜 —— 这是禁错清单 §7.6 的要求。
"""
from __future__ import annotations

import importlib.util
import io
import contextlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "scripts" / "audit"
for p in (str(ROOT), str(ROOT / "scripts"), str(AUDIT)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load(rel: str, alias: str):
    """导入脚本但**不执行 main**。

    这些脚本的 main() 在 `if __name__ == "__main__"` 之外还是之内不统一，
    所以导入时把 stdout 吞掉，并对 SystemExit 一律放行 ——
    目的只有一个：拿到模块里的纯函数。

    ⚠ R270 踩到的坑：不能用 contextlib.redirect_stdout 吞输出 ——
    有些被 import 的模块在导入期就调 `sys.stdout.reconfigure(...)`
    （如 scripts/faithfulness_check.py:57），而 redirect_stdout 换上的
    StringIO 没有 reconfigure 方法 → 导入直接 AttributeError。
    改法：换成「临时把 stdout 指向一个带 reconfigure 的包装类」。
    """
    spec = importlib.util.spec_from_file_location(alias, AUDIT / rel)
    assert spec and spec.loader, f"无法加载 {rel}"
    mod = importlib.util.module_from_spec(spec)
    real_stdout = sys.stdout

    class _Quiet:
        """带 reconfigure 的哑 stdout（某些模块导入期会调它）。"""

        def write(self, *a, **kw):
            return 0

        def flush(self):
            return None

        def reconfigure(self, *a, **kw):
            return None

        def isatty(self):
            return False

    sys.stdout = _Quiet()
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    finally:
        sys.stdout = real_stdout
    return mod


# ---------------------------------------------------------------- ① 歌词判据


def test_lyric_music_note_is_flagged():
    """音乐符号 → 报「音乐符号」。"""
    sle = _load("scan_lyric_evidence.py", "sle_lyric")
    assert sle.suspicious_reasons("♪♫ 这是一首歌") == ["音乐符号"]


def test_lyric_clean_text_has_no_reason():
    """干净口播 → 空清单（空清单 = 未见歌词形态）。"""
    sle = _load("scan_lyric_evidence.py", "sle_lyric")
    assert sle.suspicious_reasons("干净的口播内容没有任何问题") == []


def test_lyric_short_text_skips_repeat_check():
    """短文本不判重复。

    实测行为：重复覆盖率检查有 `total >= 20` 的前置条件，
    短文本即使字面重复也不报 —— 避免「字幕短句重复」被误判成复读。
    """
    sle = _load("scan_lyric_evidence.py", "sle_lyric")
    assert sle.suspicious_reasons("短") == []
    # 20 字以内、含重复短语，也不报
    assert sle.suspicious_reasons("好好好好好好好好好好好好") == []


def test_lyric_repeat_coverage_is_reported():
    """长文本里的短语复读 → 报覆盖率 + 命中的短语。

    实测：'这是重复重复重复重复重复重复重复的内容测试测试测试测试'
    → ['短语重复覆盖81%（重复、测试）']
    """
    sle = _load("scan_lyric_evidence.py", "sle_lyric")
    reasons = sle.suspicious_reasons(
        "这是重复重复重复重复重复重复重复的内容测试测试测试测试")
    assert len(reasons) == 1
    assert reasons[0].startswith("短语重复覆盖")
    assert "重复" in reasons[0] and "测试" in reasons[0]


def test_lyric_repeat_below_threshold_not_flagged():
    """覆盖率不足 40% → 不报（门槛是 0.4）。

    实测：'测试测试测试' + 大量不重复内容 → 覆盖率低于门槛 → 空清单。
    """
    sle = _load("scan_lyric_evidence.py", "sle_lyric")
    text = "测试测试测试" + "这是一段完全不同的正常内容用来稀释重复比例" * 2
    assert sle.suspicious_reasons(text) == []


# ---------------------------------------------------------------- ② 接地度切词


def test_pieces_splits_cjk_into_ngrams():
    """中文按 2/3 字滑窗切分（无空格分词器）。

    实测：'部署工具箱' → 2字窗: 部署/署工/工具/具箱；3字窗: 部署工/署工具/工具箱
    """
    g = _load("audit_summary_grounding.py", "g_ground")
    out = g.pieces("部署工具箱")
    assert out == ["部署", "署工", "工具", "具箱", "部署工", "署工具", "工具箱"]


def test_pieces_skips_stopwords():
    """停用词不参与切词（'的 了 是' 全是 STOP → 空输出）。"""
    g = _load("audit_summary_grounding.py", "g_ground")
    assert g.pieces("的 了 是") == []


def test_pieces_keeps_non_stop_cjk_run():
    """非停用词的中文串保留。

    实测：'我的AI工具' → CJK 匹配到 ['我的','工具']（AI 把中文段断开，
    ASCII_WORD 要求 3+ 字符故 'AI' 不算）→ '我的' 不在 STOP 里 → 保留。
    """
    g = _load("audit_summary_grounding.py", "g_ground")
    assert g.pieces("我的AI工具") == ["我的", "工具"]


def test_pieces_lowercases_ascii_words():
    """ASCII 词转小写（'hello world' → ['hello','world']）。

    实测：ASCII_WORD 要求首字母 a-z 且总长 ≥3，
    故 'AI'（2 字符）不匹配、'hello' 匹配。
    """
    g = _load("audit_summary_grounding.py", "g_ground")
    assert g.pieces("hello world") == ["hello", "world"]


def test_pieces_handles_empty_input():
    """空输入 → 空列表，不抛异常。"""
    g = _load("audit_summary_grounding.py", "g_ground")
    assert g.pieces("") == []
    assert g.pieces(None) == []


# ---------------------------------------------------------------- ③ token 替换


def test_apply_repl_replaces_pair():
    """单对替换生效。"""
    f = _load("fix_fab_tokens_q74.py", "f_fab")
    assert f._apply_repl("Ops 5.5 很好", [("Ops 5.5", "Opus 5.5")]) == "Opus 5.5 很好"


def test_apply_repl_is_order_sensitive():
    """按顺序替换，先长后短。

    实测：FIX 里 'VideoFX 3.1' 与 'VideoFX' 同时存在，
    顺序决定结果 —— 'VideoFX 3.1' 在前 → 'Veo3.1'；
    若只有 'VideoFX' 则 'Veo3.1.1'（把 3.1 留在原处）。
    """
    f = _load("fix_fab_tokens_q74.py", "f_fab")
    assert f._apply_repl("VideoFX 3.1",
                         [("VideoFX 3.1", "Veo3.1"), ("VideoFX", "Veo3.1")]) == "Veo3.1"
    assert f._apply_repl("VideoFX 3.1",
                         [("VideoFX", "Veo3.1")]) == "Veo3.1 3.1"


def test_apply_repl_empty_repl_returns_input():
    """空替换表 → 原样返回。"""
    f = _load("fix_fab_tokens_q74.py", "f_fab")
    assert f._apply_repl("原样", []) == "原样"


def test_apply_repl_applies_all_pairs_in_sequence():
    """多对替换按序全部生效（FIX 里 7630846270319496484 有三对）。"""
    f = _load("fix_fab_tokens_q74.py", "f_fab")
    repl = [("LOVEWARS", "Love Art"), ("CDPUB", "City Pop"), ("海豹", "海报")]
    assert f._apply_repl("LOVEWARS 与 CDPUB 还有海豹", repl) == \
        "Love Art 与 City Pop 还有海报"


def test_fab_fix_table_shape_is_valid():
    """FIX 表结构自检：每项都有 repl 列表与 why 说明。

    这是「数据即判据」的守卫 —— 修 Q74 那批 token 的依据全在这张表里，
    表结构坏了（缺 repl / 缺 why / repl 不是列表）会让修复静默跳过。
    """
    f = _load("fix_fab_tokens_q74.py", "f_fab")
    assert isinstance(f.FIX, dict) and f.FIX, "FIX 不得为空"
    for uid, spec in f.FIX.items():
        assert uid.isdigit(), f"FIX 的键应是数字 native_id：{uid}"
        assert isinstance(spec.get("repl"), list), f"{uid}: repl 必须是列表"
        assert spec.get("why"), f"{uid}: 缺 why（改动依据必须留档）"
        for pair in spec["repl"]:
            assert isinstance(pair, tuple) and len(pair) == 2, \
                f"{uid}: repl 每项应是 (旧, 新) 二元组"


# ------------------------------------------- ④ 人工裁决表（判定依据即数据）


def test_human_review_rulings_have_reason_and_date():
    """人工复核结论表：每条都要有「理由 + 日期」。

    OK_RULINGS 是人工裁决的**依据**（为什么这条判 ok）。没有理由的裁决
    等于没有裁决 —— 后人无法复核，也无法判断结论是否还成立。
    """
    hr = _load("human_review_6suspects.py", "hr_review")
    assert isinstance(hr.OK_RULINGS, dict) and hr.OK_RULINGS
    for uid, reason in hr.OK_RULINGS.items():
        assert uid.isdigit(), f"OK_RULINGS 的键应是数字 native_id：{uid}"
        assert reason and len(reason.strip()) > 10, f"{uid}: 裁决理由过短"
        assert "2026-" in reason, f"{uid}: 裁决理由缺日期（人工裁决必须留时间）"


def test_human_review_rewrite_has_all_fields():
    """重写表：每条都要有 summary + points。

    REWRITE 是「这条该怎么改」的完整方案，缺字段会让落库时产出半成品
    （有摘要没要点、或反之）。
    """
    hr = _load("human_review_6suspects.py", "hr_review")
    assert isinstance(hr.REWRITE, dict) and hr.REWRITE
    for uid, spec in hr.REWRITE.items():
        assert uid.isdigit(), f"REWRITE 的键应是数字 native_id：{uid}"
        assert spec.get("summary"), f"{uid}: 缺 summary"
        pts = spec.get("points")
        assert isinstance(pts, list) and pts, f"{uid}: points 必须是非空列表"
        assert all(isinstance(p, str) and p.strip() for p in pts), \
            f"{uid}: points 每项都要是非空字符串"


def test_export_defect_id_tables_have_reason():
    """缺陷清单的两张 ID 表：每项都要有 (id, 说明) 且说明非空。

    NOISE_IDS / FAKE_NUM_IDS 是「为什么把这些排除/单列」的依据。
    只留 ID 不留理由 = 无法复核，也无法在判据变化时重新评估。
    """
    ex = _load("export_summary_defect_list.py", "ex_defect")
    for name in ("NOISE_IDS", "FAKE_NUM_IDS"):
        table = getattr(ex, name)
        assert isinstance(table, list) and table, f"{name} 不得为空"
        for item in table:
            assert isinstance(item, tuple) and len(item) == 2, \
                f"{name}: 每项应是 (native_id, 说明) 二元组"
            nid, why = item
            assert nid.isdigit(), f"{name}: id 应是数字：{nid}"
            assert why and len(why.strip()) > 5, f"{name}: {nid} 缺说明"


def test_defect_patterns_tables_are_non_empty():
    """共享词表模块：各词表非空且元素非空串。

    R267 把判据词表收敛到 _defect_patterns.py 后，这里锁住它的形状 ——
    词表被清空 = 审计脚本静默失效（跑完不报任何东西）。
    """
    dp = _load("_defect_patterns.py", "dp_patterns")
    for name in ("IMG_SELF", "NOINFO_SELF", "PATS", "IMG_HINT",
                 "LYRIC_HINT", "GARBLE_HINT", "BGM_MARKS"):
        table = getattr(dp, name, None)
        assert isinstance(table, list) and table, f"{name} 不得为空"
        assert all(isinstance(x, str) and x.strip() for x in table), \
            f"{name}: 每项都要是非空字符串"


# ------------------------------------------- ⑤ 正则判据的行为


def test_fake_versions_regex_requires_dotted_number():
    """版本号正则：必须是小数形式（x.y），纯整数不算。

    实测口径：'(?<![\\d.])\\d+(?:\\.\\d+)+(?![\\d.])'
    —— 前面不能紧邻数字/小数点，后面同理。
    实测行为（按代码实际取值，不按猜测）：
      'WorkBuddy 8.0'  → ['8.0']
      'Veo3.1 与 Opus 5.5' → ['3.1', '5.5']（单字母前缀的版本号也能取到）
      '第 3 章'        → []（纯整数不是版本号）
      '1.2.3'          → ['1.2.3']（多段式整体匹配，不截子串）
    """
    fv = _load("audit_fake_versions.py", "fv_versions")
    assert fv.VER.findall("WorkBuddy 8.0") == ["8.0"]
    assert fv.VER.findall("Veo3.1 与 Opus 5.5") == ["3.1", "5.5"]
    # 纯整数不算版本号
    assert fv.VER.findall("第 3 章") == []
    # 多段式整体匹配（不截出 '1.2'）
    assert fv.VER.findall("1.2.3") == ["1.2.3"]
    # 负向断言的前置必须是数字或小数点，字母前缀不算
    # （实测 'v1.2.3' 仍匹配出 '1.2.3'，所以不能拿它当反例）
    assert fv.VER.findall("2.3") == ["2.3"]


def test_bgm_number_regex_extracts_integers_and_decimals():
    """数字正则：整数与小数都能提取。

    实测口径：'\\d+(?:\\.\\d+)?'
    """
    bg = _load("audit_bgm_and_fake_numbers.py", "bg_bgm")
    assert bg.NUM.findall("共 3 项 12.5 个") == ["3", "12.5"]
    assert bg.NUM.findall("无数字") == []
    # 拉丁字母比例判据
    assert bg.LATIN_RATIO.search("abc") is not None
    assert bg.LATIN_RATIO.search("中文") is None


# ------------------------------------------- ⑥ 历史批次脚本的判据表
#
# 下面这几个脚本是**针对具体历史轮次**的一次性核对工具，它们的判据
# 是模块级的 ID/检查项清单。这些清单定义了「那一批要核对什么」——
# 清单被改坏（少一条、ID 格式错、SQL 写错）不会报错，只会让核对
# 悄悄漏项。所以钉住它们的形状。
#
# ⚠ 用 AST 静态读取而**不导入**：这几个脚本是顶层执行型
#   （import 就会连库跑 SQL 并打印），导入它们会拖慢测试并依赖生产库状态。

def _module_assignments(rel: str) -> dict:
    """静态读出模块级常量赋值（不执行模块）。"""
    import ast
    src = (AUDIT / rel).read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            name = getattr(node.targets[0], "id", "")
            if name:
                try:
                    out[name] = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    pass
    return out


def test_final_check_dirty_table_is_wellformed():
    """final_check_2115 的 DIRTY：每项是 (描述, SQL)，且描述非空。"""
    d = _module_assignments("final_check_2115.py")
    assert "DIRTY" in d and d["DIRTY"], "final_check_2115 缺 DIRTY 检查项表"
    for item in d["DIRTY"]:
        assert isinstance(item, tuple) and len(item) == 2, \
            f"DIRTY 每项应是 (描述, SQL) 二元组：{item}"
        desc, sql = item
        assert desc and desc.strip(), "DIRTY 描述不得为空"
        assert "select" in sql.lower(), f"DIRTY 的第二项应是 SQL：{sql[:40]}"
    # UIDS：人工核对清单，每条要带问题描述
    assert "UIDS" in d and d["UIDS"], "final_check_2115 缺 UIDS 核对清单"
    for uid, question in d["UIDS"].items():
        assert uid.isdigit(), f"UIDS 的键应是数字 native_id：{uid}"
        assert question and question.strip(), f"{uid}: 缺核对问题描述"


def test_probe_mismatch_ids_are_valid_native_ids():
    """probe_mismatch 的 IDS：每项是数字 native_id 且不重复。"""
    d = _module_assignments("probe_mismatch.py")
    assert "IDS" in d and d["IDS"], "probe_mismatch 缺 IDS 清单"
    for nid in d["IDS"]:
        assert isinstance(nid, str) and nid.isdigit(), f"ID 应是数字串：{nid!r}"
    assert len(d["IDS"]) == len(set(d["IDS"])), "IDS 有重复项"


def test_reconcile_checks_table_is_wellformed():
    """reconcile_after_fix 的 checks：每项是 (描述, SQL)，描述非空。"""
    d = _module_assignments("reconcile_after_fix.py")
    assert "checks" in d and d["checks"], "reconcile_after_fix 缺 checks 表"
    for desc, sql in d["checks"].items():
        assert desc and desc.strip(), "checks 描述不得为空"
        assert "select" in sql.lower(), f"checks 的值应是 SQL：{sql[:40]}"


def test_backup_summary_defect_id_lists_are_valid():
    """backup_summary_defects 的 F6/EXTRA：都是数字 native_id 列表且不重复。"""
    d = _module_assignments("backup_summary_defects.py")
    for name in ("F6", "EXTRA"):
        assert name in d and d[name], f"backup_summary_defects 缺 {name} 清单"
        for nid in d[name]:
            assert isinstance(nid, str) and nid.isdigit(), \
                f"{name} 的 ID 应是数字串：{nid!r}"
        assert len(d[name]) == len(set(d[name])), f"{name} 有重复项"
    # 两个清单之间也不该重叠（同一批要么是 F6 组要么是 EXTRA 组）
    assert not (set(d["F6"]) & set(d["EXTRA"])), "F6 与 EXTRA 有重叠条目"


def test_audit_scripts_are_readonly_or_gated_by_apply():
    """审计脚本：要么纯只读，要么**默认 dry-run + --apply 闸门**。

    R270 实测发现 scripts/audit/ 下有两个脚本会写生产库：
      · fix_fab_tokens_q74.py —— 修正事实性 token 错写
      · human_review_6suspects.py —— 人工复核结论落库
    两者都**默认 dry-run**（写库路径在 `if apply:` 之后），这是正确的设计。
    但它们混在「只读审计」目录里，容易让人以为整目录都只读。

    守卫的意图不是「禁止写库」，而是**「写库必须有两道闸门」**：
      ① 默认不写（dry-run）—— 不加 --apply 时不碰生产库；
      ② 写库路径必须在 `if apply:` 之后 —— 不能出现「无条件写」。
    这样既守住真安全底线，又不误伤「默认 dry-run 的修正工具」。
    """
    import re
    import ast

    write_re = re.compile(
        r"\b(insert\s+into|update\s+\w+\s+set|delete\s+from|drop\s+table|"
        r"replace\s+into|alter\s+table)\b", re.I)

    for path in sorted(AUDIT.glob("*.py")):
        if path.name.startswith("_"):
            continue
        src = path.read_text(encoding="utf-8")
        # 去掉注释行（注释里提到这些词不算）
        code_lines = [ln for ln in src.splitlines()
                      if not ln.lstrip().startswith("#")]
        code = "\n".join(code_lines)
        if not write_re.search(code):
            continue    # 纯只读脚本，放行

        # 有写库 → 必须默认 dry-run 且写库在 apply 闸门之后
        name = path.name
        assert "apply" in code, \
            f"{name} 含写库语句却没有 apply 闸门（必须默认 dry-run）"
        assert '--apply' in code, \
            f"{name} 含写库语句但没有 --apply 参数（必须有显式闸门）"

        # 静态确认：写库语句出现在 apply 判断之后
        # （用 AST 找写库语句的最小行号，与 apply 判断的最小行号比较）
        tree = ast.parse(src)
        apply_line = None
        write_line = None
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                # 形如 `if apply:` / `if not apply:` 的判断。
                # ⚠ 判断节点不是 Compare —— `apply` 是 Name、
                #   `not apply` 是 UnaryOp(Not, Name)，两者都要认。
                _t = node.test
                _txt = ast.unparse(_t).strip()
                if _txt in ("apply", "not apply"):
                    if apply_line is None or node.lineno < apply_line:
                        apply_line = node.lineno
        # 找写库调用的行号（用源码行匹配）
        for i, ln in enumerate(code_lines, 1):
            if write_re.search(ln) and "if apply" not in ln:
                if write_line is None or i < write_line:
                    write_line = i
        assert apply_line is not None, \
            f"{name} 有写库语句但找不到 apply 判断"
        assert write_line is None or write_line > apply_line, \
            (f"{name} 的写库语句在第 {write_line} 行，"
             f"早于 apply 判断（第 {apply_line} 行）—— "
             "那意味着默认路径也会写库")



# ── P10 信号侧预筛探针（R278，2026-12-20）─────────────────────────────
# 判据必须保守：只抓「全片静音」，正常音量（含 BGM 幻觉组）一律不标记。
# 实测依据：37 条样本 empty 组 13/14 音量 -6.9~-21.4dB 与正常口播重叠，
# 放宽阈值到该区间必误杀真口播（见 output/asr-ab-20261211.json）。
def test_signal_prefilter_probe_is_conservative():
    spf = _load("signal_prefilter_probe.py", "spf_probe")

    # 阈值本身必须保守（防有人放宽）
    assert spf.THRESHOLDS["silence_ratio_min"] >= 0.9
    assert spf.THRESHOLDS["mean_volume_max_db"] <= -60

    # 正常音量（含 BGM/empty 组实测区间）一律不标记为无口播
    for mv in (-6.9, -12.2, -21.4, -25.2):
        hit, _ = spf.is_no_speech({
            "duration_sec": 60.0, "silence_ratio": 0.0,
            "mean_volume_db": mv,
        })
        assert hit is False, f"正常音量 {mv}dB 被误判为无口播"

    # 全片静音（实测那 1 条 mean=-91dB / sil=0.99）命中
    hit, reason = spf.is_no_speech({
        "duration_sec": 4.0, "silence_ratio": 0.991,
        "mean_volume_db": -91.0,
    })
    assert hit is True and "静音" in reason

    # 只有平均音量极低（无静音段标记）也命中
    hit, reason = spf.is_no_speech({
        "duration_sec": 30.0, "silence_ratio": 0.0,
        "mean_volume_db": -75.0,
    })
    assert hit is True and "音量" in reason

    # 短于下限的片段命中（无口播价值）
    hit, _ = spf.is_no_speech({
        "duration_sec": 0.5, "silence_ratio": 0.0,
        "mean_volume_db": -12.0,
    })
    assert hit is True
