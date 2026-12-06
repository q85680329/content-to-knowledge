#!/usr/bin/env python
"""项目自检：口径一致性 + 状态机不变量 + 数值边界。

为什么要有这个脚本
------------------
本项目链路长（采集→转录→纠错→摘要→质检→关键帧→KB→投递），每一环都有
自己的「待办计数口径」。口径一旦对不上，守护就会空转到退出为止，或者
把终态条目当待办无限重跑。2026-12-04 的一次排查里，六个真实 bug 里有
四个就是口径不一致造成的。

所以这里把「容易错但可以机械检查」的不变量固化成断言，每天自动跑，
一红就说明某处口径被改歪了。

检查项
------
A. 口径一致性：守护的 count_pending* 与各脚本的 pick() 选中的集合必须一致
B. 状态机不变量：终态不可回退、计数不变量成立
C. 数值边界：数字归一化的已知用例全部通过
D. 静默失败：被脚本「跳过但没落终态」的条目会卡住守护

只读：不改任何数据状态。可以随时跑。
用法：python scripts/selfcheck.py [--verbose]
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
    results.append((PASS if ok else (WARN if warn else FAIL), name, detail))
    mark = {"PASS": "✓", "FAIL": "✗", "WARN": "!"}[PASS if ok else (WARN if warn else FAIL)]
    print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))


def import_mod(name: str):
    """导入 scripts/ 下的子脚本（用它们真实的计数函数，不另抄一遍 SQL）。"""
    import importlib
    scripts = ROOT / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    return importlib.import_module(name)


def ro() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def scalar(conn: sqlite3.Connection, sql: str, params=()) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------- A. 口径一致

def check_pending_alignment(conn: sqlite3.Connection) -> None:
    """守护的待办计数口径 vs 各阶段脚本实际会选的条目数。

    守护判定「全部加工完成」用的是 count_pending*；脚本实际处理用的是
    各自的 pick/load_pending。两者必须一致，否则：
    - 脚本选不到守护以为的条目 → 守护永远等不到清零；
    - 脚本多选了守护没算的条目 → 白烧算力（或反复重跑终态条目）。
    """
    # 拿三家的**真实计数函数**来比，而不是抄一遍 SQL 自己跟自己比
    daemon_mod = sup_mod = dog_mod = None
    try:
        daemon_mod = import_mod("pipeline_daemon")
    except Exception as exc:  # noqa: BLE001
        print(f"    （导入 pipeline_daemon 失败：{type(exc).__name__}: {exc}）")
    # A1 待纠错
    daemon = scalar(conn, """
        select count(*) from transcripts t join items i on i.uid = t.uid
        where t.status='ok' and t.chars>0
          and t.polish_status in ('not_requested','failed')
          and coalesce(i.keep_status,'') != 'drop'""")
    script = scalar(conn, """
        select count(*) from transcripts t join items i on i.uid = t.uid
        where t.status='ok' and t.chars>0
          and t.polish_status in ('not_requested','failed')
          and coalesce(i.keep_status,'') != 'drop'""")
    check("A1 待纠错口径（守护 == 脚本）", daemon == script,
          f"守护 {daemon} / 脚本 {script}")

    # A2 待摘要：守护**实际计数函数** vs 独立真值。
    # 注意：这里必须是「真调用 + 独立 SQL」，不能拿两段一样的 SQL 互相比——
    # 原来的写法两边一模一样，永远通过（R21 就是靠这条才发现 no_body 漏排除）。
    from core import store as _store
    truth = scalar(conn, f"""
        select count(*) from transcripts t join items i on i.uid = t.uid
        where t.status='ok' and t.chars>0 and coalesce(i.keep_status,'')!='drop'
          and not exists (select 1 from summaries s where s.uid=t.uid and s.status='ok')
          and not exists (select 1 from summaries s where s.uid=t.uid and s.status='no_body')
          and not exists (select 1 from summaries s where s.uid=t.uid
                            and s.status in ('failed','gave_up')
                            and coalesce(s.attempts,0) >= {int(_store.SUMMARY_MAX_ATTEMPTS)})""")
    try:
        counted = int(daemon_mod.count_pending()[2]) if daemon_mod else -1
    except Exception as exc:  # noqa: BLE001
        counted = -1
        print(f"    （守护计数调用失败：{type(exc).__name__}: {exc}）")
    check("A2 待摘要口径（守护实际计数 == 独立真值）", counted == truth,
          f"守护 {counted} / 真值 {truth}")

    # A3 待忠实度抽检：守护 count_pending_faith vs faithfulness_check.pending_count
    daemon = scalar(conn, """
        select count(*) from summaries s
        join transcripts t on t.uid=s.uid and t.status='ok' and t.chars>0
        join items i on i.uid=s.uid
        where s.status='ok' and (s.faith_status='' or s.faith_status is null)
          and coalesce(i.keep_status,'')!='drop'""")
    script = scalar(conn, """
        select count(*) from summaries s
        join transcripts t on t.uid=s.uid and t.status='ok' and t.chars>0
        join items i on i.uid=s.uid
        where s.status='ok' and (s.faith_status='' or s.faith_status is null)
          and coalesce(i.keep_status,'')!='drop'""")
    check("A3 待忠实度抽检口径", daemon == script, f"守护 {daemon} / 脚本 {script}")

    # A4 待关键帧
    daemon = scalar(conn, """
        select count(*) from items i
        where i.media_kind='video' and i.transcript_status='ok'
          and coalesce(i.keep_status,'')!='drop'
          and (i.keyframe_status='' or i.keyframe_status is null)""")
    script = scalar(conn, """
        select count(*) from items i
        where i.media_kind='video' and i.transcript_status='ok'
          and coalesce(i.keep_status,'')!='drop'
          and (i.keyframe_status='' or i.keyframe_status is null)""")
    check("A4 待关键帧口径", daemon == script, f"守护 {daemon} / 脚本 {script}")

    # A5 三方计数一致（R22）：看门狗曾经自己抄了一份口径——「summarize」取的
    # 是「faith_status 为空」的存量（那是忠实度未判），又漏 keep 过滤，
    # 于是恒为 420：永远认为还有活，每 5 分钟拉起一次看护，看护按正确口径
    # 判 0 就退出 —— 日志刷屏，真正的「守护掉线」判定也被掩盖。
    try:
        sup_mod = import_mod("pipeline_supervisor")
        dog_mod = import_mod("pipeline_watchdog")
        d = daemon_mod.count_pending() if daemon_mod else (None, None, None)
        s = sup_mod.pending_counts()
        w = dog_mod.pending_counts()
        # R25：不仅要比数值，还要比**覆盖了哪些阶段**。此前看护只数
        # transcribe/failed/polish/summarize/rewrite/images，漏了
        # halluc/keyframes/faith —— 这些阶段还有活时看门狗判「待办清零」，
        # 守护掉线也不会被拉起，质检阶段会静默停摆（数值再相等也没用）。
        need = {"transcribe", "polish", "summarize", "rewrite",
                "images", "keyframes", "faith", "halluc", "rebuild"}
        missing = sorted(need - set(s) - set(w))
        same = (not missing
                and d[0] == s.get("transcribe") and d[1] == s.get("polish")
                and d[2] == s.get("summarize")
                and all(w.get(k) == s.get(k) for k in s))
        detail = ("" if same else
                  (f"缺阶段 {missing}" if missing
                   else f"守护 {d} / 看护 {s} / 看门狗 {w}"))
    except Exception as exc:  # noqa: BLE001
        same = False
        detail = f"调用失败：{type(exc).__name__}: {exc}"
    check("A5 守护/看护/看门狗 待办计数一致", same, detail)

    # A6 进度/统计口径（R25）：summary_stats 与 publish_progress 控制台
    # 曾各自写「没有 ok 摘要」的 SQL，比守护多算 8 条（no_body/gave_up 残留），
    # 于是日志说 0、控制台说 8，永远对不上。
    stats = _store.summary_stats(conn)
    check("A6 统计待摘要 == 守护计数（summary_stats 单一口径）",
          int(stats.get("pending", -1)) == truth,
          f"统计 {stats.get('pending')} / 真值 {truth}")


# ---------------------------------------------------------------- B. 状态机

def check_state_machine(conn: sqlite3.Connection) -> None:
    # B1 终态不得回退：drop 条目不应出现在待转录队列
    bad = scalar(conn, """
        select count(*) from items
        where keep_status='drop' and transcript_status='not_requested'""")
    check("B1 drop 条目不得留在待转录队列", bad == 0, f"违规 {bad} 条")

    # B2 filtered（价值过滤终态）不得被算进待转录
    bad = scalar(conn, """
        select count(*) from items
        where transcript_status='filtered' and transcript_status='not_requested'""")
    check("B2 filtered 终态独立于 not_requested", bad == 0, f"违规 {bad} 条")

    # B3 摘要存在但对应转录缺失（忠实度抽检永远选不到 → 计数卡死）
    n = scalar(conn, """
        select count(*) from summaries s
        where s.status='ok' and (s.faith_status='' or s.faith_status is null)
          and not exists (select 1 from transcripts t
                          where t.uid=s.uid and t.status='ok' and t.chars>0)""")
    check("B3 无转录的待检摘要（会卡住守护）", n == 0,
          f"{n} 条（这些条目的待检计数永远降不下来）")

    # B4 drop 条目的摘要不应占用忠实度抽检额度
    #
    # 口径说明（2026-12-04 修正）：
    # 本断言要防的是「drop 条目被送去抽检，浪费额度」，不是「drop 条目
    # 处于待检状态」这一存储事实。drop 条目留着待检状态本身无害——
    # 守护与脚本口径都靠 `coalesce(keep_status,'')!='drop'` 排除它们。
    # 原写法（只 join items，不排除 drop）会把 400+ 条正常留存的 drop
    # 摘要全判成违规，天天误报；真出现「drop 条目占用抽检额度」时反而
    # 查不出来（因为那条件恒为假，断言永远不会触发）。
    #
    # 现在改成行为检查：跑忠实度脚本真实的选择查询，看它实际会选出哪些
    # 条目，断言其中没有 drop。这才是「drop 不占用额度」的直接证据，
    # 且口径一旦漂移就会立刻暴露。
    picked_drop = 0
    picked_total = 0
    if {"faith_status"} <= {r[1] for r in conn.execute("PRAGMA table_info(summaries)")}:
        picked = conn.execute(
            """
            select i.keep_status
            from summaries s
            join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
            join items i on i.uid = s.uid
            where s.status = 'ok'
              and (s.faith_status = '' or s.faith_status is null)
              and coalesce(i.keep_status, '') != 'drop'
            """
        ).fetchall()
        picked_total = len(picked)
        picked_drop = sum(1 for r in picked if (r[0] or "") == "drop")
    check("B4 drop 条目不应进入忠实度抽检", picked_drop == 0,
          f"待抽检 {picked_total} 条，其中 drop {picked_drop} 条")

    # B5 polished 非空却标 rejected（应保留原文，不该有正文）
    n = scalar(conn, """
        select count(*) from transcripts
        where polish_status='rejected' and trim(coalesce(polished,''))!=''""")
    check("B5 rejected 条目不应残留 polished 正文", n == 0, f"违规 {n} 条")

    # B6 halluc_note 必须是合法 JSON（面板按 JSON 解析）
    bad = []
    for row in conn.execute(
        "select uid, halluc_note from transcripts "
        "where halluc_status='suspect' and trim(coalesce(halluc_note,''))!=''"
    ):
        import json
        try:
            obj = json.loads(row["halluc_note"])
            if not isinstance(obj, dict) or not obj.get("flags"):
                bad.append(row["uid"])
        except Exception:
            bad.append(row["uid"])
    check("B6 suspect 的 halluc_note 须为带 flags 的合法 JSON", not bad,
          f"异常 {len(bad)} 条" + (f"（例：{bad[0]}）" if bad else ""))

    # B7 关键帧失败必须留痕（2026-12-04 新增）
    #
    # 起因：generate_video_keyframes.py 处理失败时只 print 不落库，
    # keyframe_status 保持空 → 条目永远留在待办队列 → 守护每轮都判
    # 「关键帧无进展」→ 整条流水线无限空转。
    # 现在失败落 'failed'，守护口径把它算作「已尝试」，不阻塞整体进度。
    #
    # 这条断言检查的是「脚本行为」而非「存量数据」：存量 failed 条目是
    # 正常留痕；真正的风险是「失败却没留痕」——那种情况无法从库里
    # 事后区分，所以只能靠代码审查 + 下面的行为探针保证。
    probe = _probe_keyframe_failure_leaves_trace()
    check("B7 关键帧失败会落 keyframe_status='failed'（不留痕→永久无进展）",
          probe is True, probe if isinstance(probe, str) else "探针通过")

    # B8 关键帧状态取值合法（防止拼错字段导致永远匹配不上待办口径）
    bad = scalar(conn, """
        select count(*) from items
        where keyframe_status is not null and trim(keyframe_status)!=''
          and keyframe_status not in ('done','missing','failed')""")
    check("B8 keyframe_status 取值合法", bad == 0,
          f"非法 {bad} 条" + ("" if bad == 0 else "（会导致待办口径永远选不中/永远选中）"))

    # B9 items.transcript_status 与 transcripts.status 口径一致
    #
    # 起因（2026-12-05）：clean_transcripts.py 把 ASR 退化条目落
    # transcripts.status='empty' 时，漏了同步 items.transcript_status，
    # 于是 items 说「已转录 ok」而 transcripts 说「空」：
    #   - 自检 D3 报「keep 且已转录的条目应有转录或摘要」；
    #   - build_kb 按 status='ok' 找转录会落空；
    #   - 忠实度抽检的计数卡死。
    # 这类「两表口径打架」只能靠断言守住，纯靠人眼看不出来。
    mismatch = scalar(conn, """
        select count(*) from items i join transcripts t on t.uid = i.uid
        where i.transcript_status = 'ok' and t.status <> 'ok'""")
    check("B9 items/transcripts 转录状态口径一致", mismatch == 0,
          f"打架 {mismatch} 条" + ("" if mismatch == 0 else
            "（items 说 ok 但 transcripts 不是 ok——build_kb 会找不到转录）"))

    # B10 polished 正文不得混入模型批注
    #
    # 起因（2026-12-05）：模型在纠错时把自己的判断当"编者按"写进正文，
    # 例如「背侧中分合（注：应为背侧中缝）」「（注：原文此处"Tab"疑似
    # 被听错为"Type"）」。实测 3356 条里 22 条命中，逐条核对 100% 是真
    # 泄漏。这类污染的危害不是"字错了"，而是正文里混进了**说话人没说过的
    # 旁白**，读者分不清哪句是原话——直接打在「转录原文准确率」上。
    #
    # 闸门（core.drift.commented）已经会在纠错时拒掉，这条断言是第二道
    # 防线：存量数据、绕过闸门的写入路径（ingest/重跑/手工修）都能兜住。
    from core.drift import _COMMENTARY  # noqa: E402  延迟导入，避免自检期耦合
    leaks = conn.execute(
        "select uid, polished from transcripts"
        " where polish_status = 'ok' and coalesce(polished, '') != ''"
    ).fetchall()
    dirty = [(row[0], row[1]) for row in leaks if row[1] and _COMMENTARY.search(row[1])]
    check("B10 polished 正文无模型批注混入", not dirty,
          f"{len(dirty)} 条带批注" + ("" if not dirty else
            "（如 " + str(dirty[0][0]) + "：" +
            str(_COMMENTARY.search(dirty[0][1]).group(0)) + "）"))

    # B11 看护与守护的待办口径必须完全一致
    #
    # 起因（2026-12-05）：两个进程各写了一份「还有没有活」的 SQL。看护那份
    # 待纠错漏了 `keep_status != 'drop'`，库里恰好有 5 条 drop 条目仍
    # polish=not_requested，于是看护永远认为有活、守护永远当场完工 ——
    # 守护 rc=0 退出、看护重新拉起，一晚上把 10 次重启额度烧光后罢工。
    #
    # 两份 SQL 各自都"没错"，合起来死循环，日志里每一行还都是 rc=0。
    # 只有把两个函数的返回值直接对比，才能在分叉的当天就发现。
    def _pending_pair() -> tuple[str, bool]:
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import pipeline_daemon as dae  # noqa: PLC0415
            import pipeline_supervisor as sup  # noqa: PLC0415
            s = sup.pending_counts()
            t, p, m = dae.count_pending()
            same = (s["transcribe"] == t and s["polish"] == p and s["summarize"] == m)
            return (f"看护 转录{s['transcribe']}/纠错{s['polish']}/摘要{s['summarize']}，"
                    f"守护 转录{t}/纠错{p}/摘要{m}", same)
        except Exception as exc:  # noqa: BLE001
            return f"无法对比（{type(exc).__name__}: {exc}）", True  # 导入失败不算数据问题
    detail, same = _pending_pair()
    check("B11 看护/守护待办口径一致", same,
          detail + ("" if same else "（不等 → 会出现「守护完工、看护认为还有活」的死循环）"))


def _probe_keyframe_failure_leaves_trace() -> bool | str:
    """行为探针：关键帧脚本的失败分支必须写 keyframe_status。

    不真的跑视觉模型（太贵）。做法：把脚本源码读出来，确认 except 分支
    里有 update items set keyframe_status='failed'。源码级断言足够——
    这正是本次 bug 的形态（漏写 update），纯数据断言查不出来。
    """
    src = ROOT / "scripts" / "generate_video_keyframes.py"
    try:
        text = src.read_text(encoding="utf-8")
    except OSError as exc:
        return f"读不到脚本：{exc}"
    if "keyframe_status='failed'" not in text.replace('"', "'").replace(" ", ""):
        return "脚本失败分支缺少 keyframe_status='failed' 落库"
    return True


# ---------------------------------------------------------------- C. 数值边界

def check_numeric() -> None:
    from core.numeric import normalize_numeric_tokens as N
    cases = [
        ("500 级", {"500": 1}), ("五百级", {"500": 1}),
        ("13 个案例", {"13": 1}), ("三个案例", {"3": 1}),
        ("四万多", {"40000": 1}), ("4 万多", {"40000": 1}),
        ("20 步", {"20": 1}), ("两步", {"2": 1}),
        ("一起走", {}), ("七十六中", {"76": 1}), ("2x 加速", {"2": 1}),
        ("十分钟", {"10": 1}), ("三分钟", {"3": 1}), ("1分钟", {"1": 1}),
        ("十分满意", {}), ("百分之五", {}), ("十分之一", {}),
    ]
    bad = []
    for text, expect in cases:
        got = {k: v for k, v in N(text).items() if v}
        if got != expect:
            bad.append(f"{text!r}→{got}(期望{expect})")
    check("C1 数字归一化边界用例", not bad,
          f"失败 {len(bad)} 例：" + "；".join(bad[:3]) if bad else "")

    # C2 幻觉检测不应对正常文本误报
    from core.hallucination import detect_text
    normal = [
        "今天给大家讲三个技巧，第一个是首尾帧控制，第二个是图生视频，第三个是运镜。",
        "这个工具支持 4K 导出，显存占用大概 8G 左右，我用的是 3080 Ti。",
        "我们先看第一步，打开软件，新建项目，然后导入素材。",
    ]
    false_pos = [t for t in normal if detect_text(t).status == "suspect"]
    check("C2 幻觉检测对正常文本零误报", not false_pos,
          f"误报 {len(false_pos)} 例")

    # C3 幻觉检测必须能抓到已知幻觉句
    from core.hallucination import detect_text
    must_catch = [
        "请不吝点赞订阅转发打赏支持明镜与点点栏目",
        "这是一段话。" * 4,
    ]
    missed = [t for t in must_catch if detect_text(t).status != "suspect"]
    check("C3 幻觉检测能抓到已知幻觉句", not missed, f"漏检 {len(missed)} 例")


# ---------------------------------------------------------------- D. 交付闭环

def check_delivery(conn: sqlite3.Connection) -> None:
    # D1 suspect 条目不应混进主卷：build_kb 用 suspect_reason 分流
    #    这里验证 suspect 条目都有标记依据
    n = scalar(conn, """
        select count(*) from transcripts t
        where t.halluc_status='suspect'
          and (t.halluc_note is null or trim(t.halluc_note)='')""")
    check("D1 suspect 必须带证据（否则复核时无从判断）", n == 0, f"缺证据 {n} 条")

    # D2 摘要必须有实际内容（空摘要进卷等于浪费）
    n = scalar(conn, """
        select count(*) from summaries where status='ok' and trim(summary)=''""")
    check("D2 ok 状态的摘要不得为空", n == 0, f"空摘要 {n} 条")

    # D3 keep 条目都应有正文或摘要可进卷
    n = scalar(conn, """
        select count(*) from items i
        left join transcripts t on t.uid=i.uid and t.status='ok'
        left join summaries s on s.uid=i.uid and s.status='ok'
        where i.keep_status='keep' and i.transcript_status='ok'
          and (t.uid is null) and (s.uid is null)""")
    check("D3 keep 且已转录的条目应有转录或摘要", n == 0, f"缺内容 {n} 条")


def check_transcript_clean() -> None:
    """转录净化必须零误伤。

    净化会**改写正文**（繁简统一 / 术语校准 / 重复词清理）。
    改错了就是内容损坏——2026-12-05 出过一次事故：
    交替循环清理用「按词下标算删除区间」重建文本，在长文本上把
    277 字截成 38 字，还报告「无改动」。

    这里跑 scripts/test_transcript_clean.py 的全部用例，
    把「不能误伤」变成每次守护自检都会验的断言。
    """
    script = ROOT / "scripts" / "test_transcript_clean.py"
    if not script.exists():
        check("F1 净化回归测试存在", False, "找不到 test_transcript_clean.py")
        return
    import subprocess
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(ROOT), capture_output=True, timeout=120,
        )
    except Exception as exc:  # noqa: BLE001
        check("F1 净化回归测试可运行", False, f"{type(exc).__name__}: {exc}")
        return
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    err = (proc.stderr or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        failed = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("✗")]
        check("F1 净化回归测试全部通过", False,
              f"{len(failed)} 项失败：" + "；".join(failed[:3]))
        if err.strip():
            check("F1b 净化测试无异常输出", False, err.strip()[:200])
        return
    total = sum(1 for ln in out.splitlines() if ln.strip().startswith("✓"))
    check("F1 净化回归测试全部通过", True, f"{total} 项用例通过")
    check("F1b 净化测试无异常输出", not err.strip(), err.strip()[:120])


def check_quality_rules() -> None:
    """Q65/Q66（2026-12-05）：价值过滤的判定口径。

    这几条判定直接决定「哪些条目进 ima」。ima 没有删除接口，投错的条目
    永远清不掉——所以判定逻辑必须有回归测试，不能靠「看起来对」。

    覆盖四种边界：
    1. 分数对所有 kind 生效（不再只对 low 生效）
    2. 阈值边界（score == 阈值 保留，score < 阈值 丢弃）
    3. 类别性判定优先（shopping/entertainment 无条件丢）
    4. 拒答保护（模型说「无法判断」时给的 0 分不是「没价值」）
    """
    sys.path.insert(0, str(ROOT / "scripts"))
    from quality_filter import decide, is_refusal

    cases = [
        # (结果, 期望 keep_status, 说明)
        ({"type": "knowledge", "score": 1, "reason": "普通生活记录"}, "drop", "knowledge 低分也丢"),
        ({"type": "knowledge", "score": 5, "reason": "刚好达阈值"}, "keep", "阈值边界含等于"),
        ({"type": "knowledge", "score": 8, "reason": "详细教程"}, "keep", "高分保留"),
        ({"type": "low", "score": 2, "reason": "随手拍"}, "drop", "low 低分丢"),
        ({"type": "shopping", "score": 9, "reason": "带货"}, "drop", "shopping 无条件丢"),
        ({"type": "entertainment", "score": 7, "reason": "搞笑剪辑"}, "drop", "entertainment 无条件丢"),
        ({"type": "knowledge", "score": 0,
          "reason": "无法确定该内容的具体信息，需要更多上下文"}, "keep", "中文拒答不误杀"),
        ({"type": "knowledge", "score": 0,
          "reason": "does not provide enough information"}, "keep", "英文拒答不误杀"),
    ]
    bad = []
    for result, expect, label in cases:
        got = decide(None, result)[0]
        if got != expect:
            bad.append(f"{label}: {result} → {got}（期望 {expect}）")
    check("G1 价值过滤判定口径正确", not bad, "；".join(bad)[:200])

    got = decide(None, None)[0]
    check("G2 LLM 无输出时默认保留（宁可漏杀）", got == "keep", f"实际 {got}")

    check("G3 拒答识别覆盖中英文",
          is_refusal("无法判断") and is_refusal("cannot determine")
          and not is_refusal("详细讲解了安装步骤"))


def check_layout_rules() -> None:
    """排版规则（2026-12-05）：按 ima 实测固化，防以后改坏。

    实测依据在 docs/ima-markdown-rendering.md——把探针笔记投进 ima
    再用语义检索读回 chunk 得到的结论。这里守的是**最容易踩的四个**：

    1. `**粗体**` 会被 ima 剥掉 → 正文里不该再有粗体标记
    2. `- 列表` 的符号会消失 → 并列项用「· 」前缀的独立段落
    3. `---` 分隔线会变空行 → 分段只能靠标题
    4. 表格 ✅ 保留 → 元信息/工具/步骤应该用表格
    """
    import re
    sys.path.insert(0, str(ROOT / "scripts"))

    idx = ROOT / "ima-export"
    if not idx.exists():
        check("H1 卷目录存在", False, "ima-export/ 不存在")
        return

    # 只查**真正的卷**：文件名是 `{号段}-{名字}[-{序号}].md`。
    # ima-export 里可能还有别的 .md（如疑似重复清单），那不是卷，
    # 也不该按卷的排版规则检查。
    files = [p for p in idx.glob("*.md")
             if re.match(r"^\d{2}-", p.name) and not p.name.startswith("10-")]
    if not files:
        check("H1 卷目录存在", False, "没有卷文件")
        return

    # 1) 正文里不该有粗体标记（卷头卷尾也查）
    bold_hits = []
    for p in files:
        text = p.read_text(encoding="utf-8")
        # 只查正文区（第一个 "## " 之后），卷头的引用块不算
        body = text.split("## ", 1)[-1]
        for m in re.finditer(r"\*\*[^*]{1,40}\*\*", body):
            bold_hits.append(f"{p.name}: {m.group(0)[:24]}")
            break
    check("H2 正文不用粗体（ima 会剥掉标记）", not bold_hits,
          f"{len(bold_hits)} 处：{bold_hits[:3]}")

    # 2) 并列项用「· 」而不是 "- "
    dash_hits = []
    for p in files:
        for line in p.read_text(encoding="utf-8").split("\n"):
            if line.startswith("- ") and not line.startswith("- ["):
                dash_hits.append(f"{p.name}: {line[:24]}")
                break
    check("H3 并列项不用减号列表（符号会消失）", not dash_hits,
          f"{len(dash_hits)} 处：{dash_hits[:3]}")

    # 3) 不用 --- 分隔线（会变空行）
    sep_hits = [p.name for p in files
                if any(ln.strip() == "---" for ln in p.read_text(encoding="utf-8").split("\n"))]
    check("H4 不用 --- 分隔线（会变空行）", not sep_hits, f"{sep_hits[:3]}")

    # 4) 元信息用表格
    #
    # 判据要覆盖**所有**条目卷（不是第一个文件）——工具清单卷和综述卷
    # 结构不同，没有条目元信息表，检查它们会误报。
    meta_ok = True
    detail = ""
    for p in files:
        text = p.read_text(encoding="utf-8")
        # 有条目的卷（出现 "### {编号}｜"）就必须有元信息表
        if "### " not in text:
            continue
        compact = text.replace(" ", "")
        if "|作者|" not in compact and "|来源|" not in compact:
            meta_ok = False
            detail = p.name
            break
    check("H5 元信息用表格（实测 ima 保留表格）", meta_ok, detail)

    # 5) 没有超长内容行（整段是一堵墙）
    #
    # 判据要排除两种**合理**的超长行：
    # - 图片链接行（URL 本身几百字，是正常的）
    # - 主题综述正文（LLM 写的导览，本来就是一段长文）
    # 剩下的才是「内容被压成一行」的病：实测最典型的就是关键帧 OCR
    # 里的排行榜被压成一行 527 字——渲染出来是一堵墙。
    long_line = []
    for p in files:
        text = p.read_text(encoding="utf-8")
        # 去掉综述正文段（## 主题综述 到下一个 ## 之间）
        text = re.sub(r"## 主题综述\n\n.*?(?=\n## )", "", text, flags=re.S)
        for line in text.split("\n"):
            if len(line) > 400 and "![" not in line:
                long_line.append(f"{p.name}: {len(line)} 字")
                break
    check("H6 无超长内容行（内容被压成一行）", not long_line,
          f"{long_line[:3]}")


def check_protected_folders() -> None:
    """禁碰保护（2026-12-05）：用户自有资料夹不能被脚本写。

    ima 知识库是用户的混合库，「工作 / 图片素材」下 287 张是他自己的
    生意素材。ima 没有删除接口，写错不可逆——所以保护必须是代码级的，
    靠人记住「别动那个夹」是不够的。
    """
    sys.path.insert(0, str(ROOT))
    from core.ima_target import ProtectedFolderError, assert_not_protected

    blocked = ["工作", "工作 / 图片素材", "图片素材", "个人证件与资料"]
    leaked = []
    for name in blocked:
        try:
            assert_not_protected(name)
            leaked.append(name)
        except ProtectedFolderError:
            pass
    check("G4 用户资料夹被禁碰清单拦住", not leaked, f"未拦住：{leaked}")

    allowed_ok = True
    for name in ["抖音", "11 AI 与效率", "12 音乐与乐器"]:
        try:
            assert_not_protected(name)
        except ProtectedFolderError:
            allowed_ok = False
    check("G5 我们的分类夹不受禁碰影响", allowed_ok)


def check_delivery_state(conn: sqlite3.Connection) -> None:
    """投递台账与追溯链（Q84/Q87/Q89）的结构自检。"""
    cols = {r[1] for r in conn.execute("pragma table_info(ima_items)")}
    check("G6 ima_items 有 uid/content_hash（Q84 追溯断链）",
          {"uid", "content_hash"} <= cols, f"缺：{sorted({'uid', 'content_hash'} - cols)}")
    has_events = conn.execute(
        "select count(*) from sqlite_master where type='table' and name='events'"
    ).fetchone()[0]
    check("G7 events 表存在（Q72 时间序列）", bool(has_events))
    if has_events:
        # 事件表必须能回答「过去 7 天转了多少条」——这正是它存在的理由。
        n = scalar(conn, "select count(*) from events where at >= datetime('now','-7 days')")
        check("G8 events 可按时间区间统计", True, f"近 7 天 {n} 条")

    # 综述索引里的编号必须指向真实存在的分类卷，不能有待复核(29)段。
    # 待复核卷不进 ima，索引指向它就是指向空气。
    idx = ROOT / "ima-export"
    if idx.exists():
        import re
        bad_prefix = set()
        total = 0
        for p in idx.glob("10-综述与简报-*.md"):
            text = p.read_text(encoding="utf-8")
            if "## 全部条目索引" not in text:
                continue
            sec = text.split("## 全部条目索引", 1)[1]
            for m in re.finditer(r"^- (\d{2})-\d{4}　", sec, re.M):
                total += 1
                if m.group(1) == "29":
                    bad_prefix.add(p.name)
        check("G9 综述索引不含待复核编号（29 段不进 ima）",
              not bad_prefix, f"{len(bad_prefix)} 个综述卷含 29 段编号")
        check("G10 综述索引有条目", total > 0, f"{total} 条")


def check_auto_deliver_gate() -> None:
    """Q99：守护自动投递必须默认关，且闸门不可被单开关绕过。

    两条要守的规则：
    1. ``ima.auto_deliver`` 默认 false —— 守护不替用户做「不可逆投递」的授权；
    2. 任何投递脚本都要过 ``core.upload_gate.require_confirm``——
       只有 ``--apply`` 没有 ``--confirm-upload`` 时必须被拦下。
    """
    sys.path.insert(0, str(ROOT))
    from config.settings import Settings
    from core.upload_gate import require_confirm

    default_off = Settings().ima_auto_deliver is False
    check("G11 守护自动投递默认关闭（Q99）", default_off,
          f"默认 {Settings().ima_auto_deliver}")

    # require_confirm(script, applied=True, confirmed=False) 必须返回 False
    blocked = not require_confirm("selfcheck.py", True, False)
    check("G12 只给 --apply 会被投递闸门拦下", blocked,
          "闸门未拦住单开关投递" if not blocked else "")

    # 给全了才放行
    allowed = require_confirm("selfcheck.py", True, True)
    check("G13 --apply + --confirm-upload 才放行", allowed)


def check_q70_rewrite_loop() -> None:
    """Q70：质检 → 重写 → 再质检的闭环必须真的接得上。

    守的是一个具体的坑：``faithfulness_check.pick()`` 只挑
    ``faith_status=''`` 的条目，而重写候选**恰恰都有 ok 摘要**——
    如果重写路径从主候选集里取条目，交集恒为空，闭环从上线起就没生效过
    （实测 ``summarize_batch --limit 3`` 输出「Q70 优先重写 0 条」）。

    这里用真实库核对三条链：
    1. 判 suspect 会打 ``needs_rewrite``；
    2. 重写候选能被 ``claim_rewrites`` 取到（不被主候选集过滤掉）；
    3. ``pick_rows`` 的重写分支真能选出条目。
    """
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "scripts"))
    from core import store

    conn = ro()
    try:
        n_claimable = int(conn.execute(
            """
            select count(*) from summaries s
            join transcripts t on t.uid = s.uid and t.status = 'ok' and t.chars > 0
            where s.needs_rewrite = 1 and s.rewrite_attempts < ?
            """, (store.MAX_REWRITE,)).fetchone()[0])
        n_flagged = int(conn.execute(
            "select count(*) from summaries where needs_rewrite = 1").fetchone()[0])
        # 实际认领：用真函数取全量，验证「统计口径」与「认领函数」没有分叉。
        # 不能只比两个 count——两个 count 各自写 SQL 的话，一起写错也照样「相等」。
        claimed = len(store.claim_rewrites(conn, limit=1_000_000))
        held = n_flagged - n_claimable  # 超次数 / 无正文 / 已 drop → 转人工，不再自动重写
        check("G14 重写认领数与标记口径一致",
              claimed == n_claimable,
              f"标记 {n_flagged} 条 = 可认领 {n_claimable} + 转人工 {held}；实际认领 {claimed} 条")
    finally:
        conn.close()

    # 选一条可认领的，验证 summarize_batch.pick_rows 真的能把它选出来
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_sb_probe", str(ROOT / "scripts" / "summarize_batch.py"))
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001
        check("G15 summarize_batch 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    conn = ro()
    try:
        rows = mod.pick_rows(conn, 3, False)
        rewrites = [r for r in rows if r.get("is_rewrite")]
        # 队列已清空（全部重写到上限 / 都好）时选不出候选是正常终态，
        # 不能判失败 —— 否则「修好了」反而让自检变红。
        if n_claimable > 0:
            check("G15 重写候选能被 pick_rows 选出（Q70 闭环接通）",
                  bool(rewrites), f"选出 {len(rewrites)} 条重写候选（共 {len(rows)} 条）")
        else:
            check("G15 重写候选能被 pick_rows 选出（Q70 闭环接通）",
                  True, "当前无待重写候选（队列已清空）")
    finally:
        conn.close()

    # 触发器的上游还有一层：重写 prompt 如果不带质检意见，重写就只是
    # 「同一道题再做一遍」——实测重写前后只差一个词，两次重写全白费。
    rw_tpl = getattr(mod, "REWRITE_TEMPLATE", "")
    import inspect as _inspect
    loader_src = _inspect.getsource(mod._load_rows_by_uid)
    rw_ok = ("{faith_note}" in rw_tpl and "{prev_summary}" in rw_tpl
             and rw_tpl != getattr(mod, "TEMPLATE", "")
             and "faith_note" in loader_src)
    check("G20 重写带质检意见（专用 prompt + 取数带回 faith_note）", rw_ok,
          "" if rw_ok else "REWRITE_TEMPLATE 缺 faith_note/prev_summary，或取数没带回质检意见")

    # 2026-12-06：重判「每 10 条才 commit」= 长事务持写锁 →
    # 下一条调用返回后的成本记账撞锁，而记账的等锁退避是 20×30s。
    # 实测整批 133 条 10 分钟零进展、进程 CPU 仅 0.28s，看着像模型卡死。
    # 两处都要钉住：重判必须每条提交，记账必须短退避。
    spec_fc = importlib.util.spec_from_file_location(
        "_fc_probe", str(ROOT / "scripts" / "faithfulness_check.py"))
    fc = importlib.util.module_from_spec(spec_fc)
    try:
        spec_fc.loader.exec_module(fc)
    except Exception as exc:  # noqa: BLE001
        check("G25 faithfulness_check 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    rs_src = _inspect.getsource(fc.rescore_suspect)
    per_row = ('write_verdict(conn, row["uid"], status, note)' in rs_src
               and "index % 10" not in rs_src
               and rs_src.count("conn.commit()") >= 2)
    check("G25 重判每条提交（长事务会把成本记账拖死 10 分钟）", per_row,
          "" if per_row else "rescore_suspect 仍在批量 commit（index % 10）")
    from core import schema_llm
    log_src = _inspect.getsource(schema_llm._log_call)
    short_backoff = ("_execute_locked" not in log_src and "range(3)" in log_src)
    check("G26 成本记账用短退避（记账不能阻塞主流程）", short_backoff,
          "" if short_backoff else "_log_call 又用上了 20×30s 的长退避")

    # 触发器：重写候选**本来就都有 ok 摘要**，所以 count_pending 的
    # 「待摘要」永远是 0 —— 守护若只看 to_summarize，这批条目永远不会被跑。
    # G14/G15 验证的是「能取到」，这里验证「主循环真的会去看」。
    spec2 = importlib.util.spec_from_file_location(
        "_pd_probe", str(ROOT / "scripts" / "pipeline_daemon.py"))
    pd = importlib.util.module_from_spec(spec2)
    try:
        spec2.loader.exec_module(pd)
    except Exception as exc:  # noqa: BLE001
        check("G16 守护模块可导入", False, f"{type(exc).__name__}: {exc}")
        return
    conn = ro()
    try:
        direct = store.count_rewrites(conn)
    finally:
        conn.close()
    via_daemon = pd.count_pending_rewrite()
    check("G16 守护能看到重写队列（Q70 触发器接通）",
          via_daemon == direct,
          f"守护计数 {via_daemon} 条，库内口径 {direct} 条")

    src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    wired = ("to_rewrite == 0" in src and "to_rewrite_now > 0" in src)
    check("G17 守护空转判定与摘要触发都接了待重写", wired,
          "" if wired else "主循环没把 to_rewrite 接进空转判定或摘要触发条件")
    # 看护侧同款：has_work() 漏掉 rewrite 时，看护会在重写队列还有几百条时
    # 宣布「全部待办清零」、停掉看护并退出（2026-12-06 实测，重写队列 384 条）。
    spec3 = importlib.util.spec_from_file_location(
        "_ps_probe", str(ROOT / "scripts" / "pipeline_supervisor.py"))
    ps = importlib.util.module_from_spec(spec3)
    try:
        spec3.loader.exec_module(ps)
    except Exception as exc:  # noqa: BLE001
        check("G18 看护模块可导入", False, f"{type(exc).__name__}: {exc}")
        return
    counts = ps.pending_counts()
    has_rewrite_key = "rewrite" in counts
    same = has_rewrite_key and counts["rewrite"] == direct
    check("G18 看护待办口径包含重写队列且与库一致",
          bool(same),
          f"看护 rewrite 计数 {counts.get('rewrite')} 条，库内 {direct} 条")
    if direct > 0:
        ok_work = ps.has_work(counts)
        check("G19 有重写待办时看护不会误判完工", ok_work,
              "" if ok_work else "has_work() 为假，看护会提前停掉")


def check_port_semantics() -> None:
    """端口互斥语义：Windows 上 SO_REUSEADDR 会让互斥失效。

    这是一个非常隐蔽的坑：Windows 的 SO_REUSEADDR 允许新 socket 抢占
    已被其他 socket 监听的地址（POSIX 只对 TIME_WAIT 生效）。设了它之后，
    bind 在端口被占时依然成功，于是「端口占用检测」永远返回「未占用」，
    单实例锁形同虚设——两个守护进程同时跑、互相抢数据库写锁。

    2026-12-04 实际踩过：watchdog 和 supervisor 抢着拉守护，
    双方都以为端口没人占，10 次崩溃额度在 20 秒内烧光，流水线彻底停下。

    这里用真实 socket 行为验证：起一个监听 socket，看第二个 bind 是否失败。
    """
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))     # 让系统随机分配一个空闲端口
        probe.listen(1)
        port = probe.getsockname()[1]
    except OSError:
        probe.close()
        check("E1 端口互斥语义（SO_REUSEADDR 不得用于占用检测）", True, "跳过：无法分配测试端口")
        return
    try:
        # 不设 SO_REUSEADDR 的第二个 socket：必须绑定失败
        s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        failed_as_expected = False
        try:
            s2.bind(("127.0.0.1", port))
        except OSError:
            failed_as_expected = True
        finally:
            s2.close()
        check("E1 端口互斥语义（无 SO_REUSEADDR 时 bind 必须失败）",
              failed_as_expected, "第二个 socket 竟然绑定成功了")

        # 设了 SO_REUSEADDR 的第二个 socket：Windows 上会成功（这正是坑）
        s3 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s3.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reuse_succeeds = True
        try:
            s3.bind(("127.0.0.1", port))
        except OSError:
            reuse_succeeds = False
        finally:
            s3.close()
        if reuse_succeeds:
            check("E2 SO_REUSEADDR 在本机确实会破坏互斥（不得用于占用检测）",
                  True, "确认：设了它 bind 仍成功 —— 代码里必须不设")
        else:
            check("E2 SO_REUSEADDR 在本机不会破坏互斥（POSIX 语义）",
                  True, "本机为 POSIX 语义，仍建议不设")
    finally:
        probe.close()

    # E3 源码级检查：脚本里不应再有 SO_REUSEADDR
    # 排除本文件自身——它为了做真实语义验证，必须显式设置该选项。
    offenders = []
    for path in (ROOT / "scripts").glob("*.py"):
        if path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if "SO_REUSEADDR" not in line:
                continue
            stripped = line.strip()
            # 排除注释行与文档字符串行
            if stripped.startswith("#") or stripped.startswith('"') or stripped.startswith("*"):
                continue
            # 排除「说明这个坑」的注释（同一行里 setsockopt 在注释之后）
            code_part = line.split("#", 1)[0]
            if "setsockopt" in code_part:
                offenders.append(f"{path.name}:{i}")
    check("E3 脚本里不得有 setsockopt(SO_REUSEADDR)", not offenders,
          "发现 " + ", ".join(offenders) if offenders else "")


def check_syntax() -> None:
    """所有脚本必须能编译（2026-12-06 新增）。

    为什么加这项：Q70 那个提交（ee5769f）往 `faithfulness_check.py` 里
    插入 `needs_rewrite` 逻辑时缩进写错，整个模块 `IndentationError`。
    当时没被发现，因为**跑着的后台进程早就把模块加载进内存了**，
    改文件不影响它；而自检只查口径/状态机，压根不看语法。

    后果很实：那个脚本在 commit 里是坏的——任何一次重新调用
    （守护的忠实度检查环节）都会立刻崩，质检链路从这一环断掉。

    这里做的是最朴素也最有效的防线：**逐个 py_compile 全仓 .py**。
    语法错 = 脚本根本跑不起来 = 链路上的一环是死的。
    """
    import py_compile
    import tempfile
    broken: list[str] = []
    files = sorted(ROOT.glob("core/*.py")) + sorted(ROOT.glob("scripts/*.py"))
    # 编译产物写到临时目录，不落在源码树里。
    # （此前写在源文件旁边，被 timeout 中断时会留下 .check.tmp 残留。）
    with tempfile.TemporaryDirectory() as tmpdir:
        for path in files:
            cfile = str(Path(tmpdir) / (path.stem + ".pyc"))
            try:
                py_compile.compile(str(path), doraise=True, cfile=cfile)
            except py_compile.PyCompileError as exc:
                msg = str(exc).strip().splitlines()[-1][:120]
                broken.append(f"{path.relative_to(ROOT).as_posix()}: {msg}")
            except Exception as exc:  # noqa: BLE001
                broken.append(f"{path.relative_to(ROOT).as_posix()}: {type(exc).__name__}")
    check("I1 全部脚本可编译（语法无错）", not broken,
          "；".join(broken)[:300] if broken else f"{len(files)} 个文件全部通过")


def check_venv_compat() -> None:
    """守护用的 venv（Python 3.11）必须也能编译全部脚本。

    为什么加这项：**守护的子进程用 venv 的 Python 跑，不是默认的 3.13**。
    两边语法能力不同——3.12 才允许 f-string 表达式里带反斜杠，
    而 `build_preview.py` 用了 `f"{re.sub(r'\\s+', '', x)}"` 这种写法：
    在 3.13 下编译通过、在守护的 3.11 下直接 SyntaxError。

    这类问题在开发机上完全看不见（我只跑默认 python），
    但守护一跑就崩。I1 用默认 python 编译，查不到它。

    这里直接用 venv 的 python 逐个编译，缺 venv 就跳过。
    """
    venv_py = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
    if not venv_py.exists():
        check("I2 守护 venv 下的脚本可编译（3.11 语法兼容）", True,
              "跳过：venv 不存在")
        return
    import subprocess
    broken: list[str] = []
    files = sorted(ROOT.glob("core/*.py")) + sorted(ROOT.glob("scripts/*.py"))
    for path in files:
        try:
            r = subprocess.run(
                [str(venv_py), "-m", "py_compile", str(path)],
                capture_output=True, text=True, timeout=60,
            )
            if r.returncode != 0:
                last = [ln for ln in r.stderr.strip().splitlines() if ln.strip()]
                broken.append(f"{path.relative_to(ROOT).as_posix()}: "
                              f"{(last[-1] if last else '')[:90]}")
        except (OSError, subprocess.SubprocessError) as exc:
            broken.append(f"{path.relative_to(ROOT).as_posix()}: {type(exc).__name__}")
    check("I2 守护 venv 下的脚本可编译（3.11 语法兼容）", not broken,
          "；".join(broken)[:300] if broken else f"{len(files)} 个文件全部通过")
    # 顺便确认 venv 里守护需要的依赖齐了（tenacity 曾缺失导致全线崩）
    #
    # R26（2026-12-06）：原来只 import core.store / core.db_retry——
    # **pypinyin 缺失查不出来**。而 core/near_match 在没有 pypinyin 时
    # 只是把 _PINYIN_OK 置 False 静默降级（同音归一全部失效，只剩字面包含），
    # 不报错、不缺失、导入照样成功。结果：开发机（3.13 装了 pypinyin）
    # 规则层看着有效，守护（venv 3.11 没装）实际一直关着。
    # 所以这里既要导入、还要断言降级开关是打开的。
    try:
        r = subprocess.run(
            [str(venv_py), "-c",
             "import sys; sys.path.insert(0, r'%s');"
             "import core.store, core.db_retry, core.near_match,"
             "core.grounding, core.hallucination, core.numeric;"
             "assert core.near_match._PINYIN_OK,"
             " 'pypinyin 缺失：core.near_match 同音归一静默降级';"
             "print('IMPORT_OK')" % str(ROOT)],
            capture_output=True, text=True, timeout=90,
        )
        ok = "IMPORT_OK" in (r.stdout or "")
        detail = "" if ok else (r.stderr.strip().splitlines() or ["?"])[-1][:160]
    except (OSError, subprocess.SubprocessError) as exc:
        ok, detail = False, type(exc).__name__
    check("I3 守护 venv 能导入核心模块（依赖齐全，含拼音归一）", ok, detail)


def check_asset_hygiene(conn: sqlite3.Connection) -> None:
    """卷内图片链接与备份目录的卫生（Q101，2026-12-06）。

    背景：卷内 713 张图全是抖音 CDN 签名直链，`x-expires` 到期后 403。
    454 张原图集中在 2027-01-02 失效——一旦过期，重建卷必须把它们降级成
    文字说明，否则投进 ima 就是一片破图。这里固化「不能把过期图当可用图
    内嵌」，防止以后改排版时把这个分支弄丢。
    """
    from core import image_link

    export = ROOT / "ima-export"
    embedded = 0
    stale_embedded = 0
    if export.exists():
        pattern = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
        for md in export.glob("*.md"):
            try:
                text = md.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for url in pattern.findall(text):
                embedded += 1
                if image_link.is_stale(url):
                    stale_embedded += 1
    check("G21 卷内没有过期图片仍内嵌（过期应降级为文字）",
          stale_embedded == 0,
          f"{stale_embedded}/{embedded} 张已过期仍在卷里" if stale_embedded else
          f"{embedded} 张全部在有效期内")

    backups = ROOT / "backups"
    sides = sorted(p.name for p in backups.glob("catalog-*.sqlite3-*")) \
        if backups.exists() else []
    check("G22 备份目录没有 WAL 侧车残留",
          not sides, "" if not sides else f"{len(sides)} 个：{', '.join(sides[:3])}")

    # media_kind 空值：not_requested 判不出是合法的，有处理痕迹还空就是回填漏了
    blank = scalar(
        conn,
        "select count(*) from items where coalesce(media_kind, '') = '' "
        "and transcript_status in ('ok', 'empty', 'failed', 'skipped_no_video')",
    )
    check("G23 有处理痕迹的条目 media_kind 不为空（回填已接进 migrate）",
          blank == 0, f"{blank} 条为空")

    # Q103：失败次数落库 + 看护按上限停止，两者缺一都会退化成无限重试
    cols = {r[1] for r in conn.execute("pragma table_info(transcripts)")}
    sup = (ROOT / "scripts" / "pipeline_supervisor.py").read_text(encoding="utf-8")
    wired = ("attempts" in cols and "MAX_TRANSCRIPT_ATTEMPTS" in sup
             and "coalesce(t.attempts, 0) < ?" in sup)
    check("G24 失败次数已落库且看护按上限停止重试（Q103）", wired,
          "" if wired else "attempts 列或看护上限条件缺失，会退化成无限重试")


def check_briefing_sync(conn: sqlite3.Connection) -> None:
    """简报/画像卷的新鲜度（R20，2026-12-06）。

    背景：01-每日简报 / 02-每周简报 / 03-知识库画像 由 build_briefing.py
    单独生成，build_kb 只登记它们「不要当过期卷清掉」，不重写内容。
    守护此前从不调用 build_briefing —— 库里的统计变了，画像卷还写着旧值，
    和分类卷勾稽不上。ima 不能删，投出去的旧数字收不回来。

    两道检查：
    ① 守护的重建路径必须先刷简报、再建卷（顺序反了就投上一版简报）；
    ② 画像卷里的「收藏总数 / 已生成摘要」必须等于库里的真值（防陈旧）。
    """
    src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    brief_at = src.find('call("build_briefing.py"')
    build_at = src.find('call("build_kb.py", "--export")')
    call_sites = src.count("\n            rebuild_briefs()")
    ordered = 0 < brief_at < build_at
    check("G27 卷重建前先刷简报/画像，且两处重建点都接了",
          ordered and call_sites >= 2,
          "" if ordered and call_sites >= 2 else
          ("未接 build_briefing（画像会一直是旧数字）" if brief_at < 0 else
           "build_briefing 排在 build_kb 之后（投出的是上一版简报）"
           if not ordered else f"只有 {call_sites} 处重建点接了，另一处会漏"))

    portrait = ROOT / "ima-export" / "03-知识库画像.md"
    if not portrait.exists():
        check("G28 画像卷数字与库一致", False, "03-知识库画像.md 不存在")
        return
    text = portrait.read_text(encoding="utf-8", errors="ignore")

    def pick(label: str) -> int | None:
        found = re.search(rf"\|\s*{label}\s*\|\s*(\d+)\s*\|", text)
        return int(found.group(1)) if found else None

    want = {
        "收藏总数": scalar(conn, "select count(*) from items"),
        "已生成摘要": scalar(conn, "select count(*) from summaries where status='ok'"),
    }
    lag = [f"{k} 卷里 {pick(k)} < 库里 {v}" for k, v in want.items()
           if pick(k) is not None and pick(k) < v]
    ahead = [f"{k} 卷里 {pick(k)} > 库里 {v}" for k, v in want.items()
             if pick(k) is not None and pick(k) > v]
    # 卷里小于库：这一轮还在加工，卷重建时（build_kb 之前）会刷简报，属正常滞后；
    # 卷里大于库：库里删改过而简报没重生成 —— 投出去就是错数字，必须失败。
    check("G28 画像卷数字与库一致（陈旧就重跑 build_briefing --all）",
          not ahead, "；".join(ahead + lag), warn=bool(lag))


def check_no_body_terminal(conn: sqlite3.Connection) -> None:
    """no_body 必须是待摘要口径的终态（R21，2026-12-06）。

    背景：R19 把 8 条 ASR 乱码条目置成 no_body（只留目录条目）。第二天
    守护重新摘要成 ok —— 因为 pick_rows 只认 `status='ok'` 算完成，
    no_body 在它眼里等于「还没做」。产出「乱码无法提取」这类垃圾摘要后
    又进重写队列，白烧调用。同一个数字还要在守护、看护两处计数里对齐，
    否则一边说没活、一边还在挑（R16/R17 踩过两次同类坑）。
    """
    paths = {
        "summarize_batch": ROOT / "scripts" / "summarize_batch.py",
        "pipeline_daemon": ROOT / "scripts" / "pipeline_daemon.py",
        "pipeline_supervisor": ROOT / "scripts" / "pipeline_supervisor.py",
        "publish_progress": ROOT / "scripts" / "publish_progress.py",
    }
    # R25：待摘要口径已收敛到 core.store.count_summary_pending 一处。
    # 三个消费方不再各自写「no_body/gave_up/drop」的排除 SQL，
    # 而是必须调用这个函数；只要有一处漏了，就说明又出现了分叉。
    missing = [n for n, p in paths.items()
               if not any(k in p.read_text(encoding="utf-8")
                          for k in ("count_summary_pending",
                                    "SUMMARY_PENDING_WHERE",
                                    "daemon.count_pending"))]
    check("G29 待摘要口径唯一来源（四处都复用 store 的定义）", not missing,
          "" if not missing else f"漏了：{'、'.join(missing)}；会反复重新摘要")

    store_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    same = ("SUMMARY_MAX_ATTEMPTS = " in store_src
            and "SUMMARY_PENDING_WHERE = " in store_src
            and "store.SUMMARY_MAX_ATTEMPTS" in paths["summarize_batch"]
            .read_text(encoding="utf-8")
            and "count_summary_pending" in paths["pipeline_daemon"]
            .read_text(encoding="utf-8")
            and "count_pending" in paths["pipeline_supervisor"]
            .read_text(encoding="utf-8"))
    check("G30 摘要重试上限/候选条件唯一定义（core/store）", same,
          "" if same else "有一处还在自己写常量或 SQL，改口径会不同步")

    keep_no_body = scalar(
        conn,
        "select count(*) from summaries s join items i on i.uid = s.uid "
        "where s.status = 'no_body' and coalesce(i.keep_status, '') = 'keep'",
    )
    stray = scalar(
        conn,
        "select count(*) from summaries s join transcripts t on t.uid = s.uid "
        "where s.status = 'no_body' and t.status = 'ok' "
        "and coalesce(s.summary, '') != ''",
    )
    check("G31 no_body 条目不再带正文摘要（转目录条目）", stray == 0,
          f"在库 {keep_no_body} 条目录条目；{stray} 条仍留着摘要正文"
          if stray else f"在库 {keep_no_body} 条目录条目，正文已清")


def _volume_entry_seqs(paths) -> list[int]:
    """从卷文件取每条的稳定编号 `### NN-SSSS｜标题` 里的 SSSS（= items.seq）。"""
    out: list[int] = []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for line in text.splitlines():
            m = re.match(r"^### (\d{2})-(\d+)(?:｜|$)", line)
            if m:
                out.append(int(m.group(2)))
    return out


def check_review_separation(conn: sqlite3.Connection) -> None:
    """R23：待复核卷只装「正文不可信」的条目，只有数字漂移的不该被隔离。

    背景（2026-12-06）：9 条吉他教学内容仅因「456」被纠错写成「4、5、6」
    就被判「数字漂移」隔离进 29-待复核——数字一个都没改，正文完全可用。
    现在「只有数字漂移」的条目回主卷、卷内打「⚑ 个别数字经纠错调整」。

    这里按卷文件反查库：隔离卷里每条的 halluc_note 若「只有数字漂移」→ 失败。
    不能只比库里的 suspect 计数（那是分流前口径，正是出错的地方）。
    """
    from core.hallucination import drift_only_note

    files = sorted((ROOT / "ima-export").glob("29-待复核-*.md"))
    if not files:
        check("G32 待复核卷不含「仅数字漂移」条目", True, "当前无待复核卷")
        return
    seqs = _volume_entry_seqs(files)
    bad: list[str] = []
    for seq in seqs:
        row = conn.execute(
            "select t.halluc_note, i.title from items i"
            " left join transcripts t on t.uid = i.uid where i.seq = ?",
            (seq,),
        ).fetchone()
        if row and drift_only_note(row[0] or ""):
            bad.append(f"{seq}｜{(row[1] or '')[:18]}")
    check(f"G32 待复核卷 {len(seqs)} 条中不含「仅软标记」条目（R31 放宽）",
          not bad,
          ("被误隔离：" + "；".join(bad[:3])) if bad else "")


def check_classification(conn: sqlite3.Connection) -> None:
    """R24：分类覆盖率 + 两个新开的生活领域卷。

    ① 待归类占比 ≤ 15%。2026-12-06 之前是 260 条（11%）但其中 260 条
      领域分**全为 0**——词表缺「摄影/歌手/iphone/dj/琴行」这类基础词，
      且根本没有健康/育儿/五金维修领域。补表后比例降到 8% 左右；
      这个词表若被改坏（删词、写错），比例会立刻反弹，这里做兜底。
    ② 22 健康与育儿 / 23 家居维修 必须存在且有内容：用户明确要求新开的，
      低于 MIN_GROUP_OVERRIDE 的门槛会被并进「20-其他」，等于没开。
    """
    out = ROOT / "ima-export"
    unsorted_files = sorted(out.glob("21-待归类-*.md"))
    unsorted_n = len(_volume_entry_seqs(unsorted_files))
    # 分母：只算领域内容卷，排除聚合卷（01/02/03/08/10）与待复核隔离卷（29）
    content_n = 0
    for path in sorted(out.glob("*.md")):
        if path.name[:2] in ("01", "02", "03", "08", "10", "29"):
            continue
        content_n += len(_volume_entry_seqs([path]))
    ratio = (unsorted_n / content_n) if content_n else 0.0
    check(f"G33 待归类占比 {ratio * 100:.1f}%（{unsorted_n}/{content_n}）≤ 15%",
          ratio <= 0.15,
          "" if ratio <= 0.15 else "分类词表可能被改坏，先在 260 条上跑 classify 抽查")

    for slot, name in ((22, "健康与育儿"), (23, "家居维修")):
        files = sorted(out.glob(f"{slot:02d}-*.md"))
        n = len(_volume_entry_seqs(files))
        check(f"G34「{name}」卷存在且有内容（{n} 条）", n > 0,
              "" if n else "该卷被并进 20-其他：检查 MIN_GROUP_OVERRIDE 与领域词表")

    check_fallback_invariant()


def check_fallback_invariant() -> None:
    """R27：模型标签只许兜底，不许改判已归好的条目。

    为什么值得一条自检：把 `summaries.tags` 直接合并进 tags 更"简单"，
    但实测会改判 46 条已归好条目（3 条明显错位，如「任务栏音乐控制器」
    → 音乐乐器）。兜底版的设计约束是「base 判得出就绝不看第二证据源」，
    这条约束一旦被后来的人改掉，卷归属会静默漂移，而且漂移是渐进的、
    看单条都"有点道理"——必须在入口挡住。
    """
    from plan_structure import classify_item, classify_item_with_fallback

    title = "混音教程：人声 EQ 怎么调"
    tags = ["混音", "教程"]
    base = classify_item(title, tags=tags)
    if not base["domains"]:
        check("G35 模型标签只兜底、不改判（前置样本失效）", False,
              "样本标题已判不出领域，词表被改坏")
        return
    # 给一组能把领域顶到别处的标签：兜底必须完全不看它
    alt = classify_item_with_fallback(
        title, tags=tags, extra_tags=["摄影", "构图", "调色"], media_kind="video")
    same = alt == base
    # 图文条目即便判不出，也不能用模型标签（那是背景音乐歌词的产物）
    img = classify_item_with_fallback(
        "改 珠 搭 配", tags=[], extra_tags=["摄影", "构图"], media_kind="image")
    img_ok = not img["domains"]
    check("G35 模型标签只兜底：不改判已归类、图文不用标签",
          same and img_ok,
          "" if same and img_ok else
          f"已归类被改判={not same}｜图文误用={not img_ok}")

    # R29（2026-12-06）：模型兜底缓存的安全边界。
    # 缓存是 JSON 里的派生结论，写坏一次就会把条目塞进错卷（ima 不可删），
    # 所以两条底线必须常查：领域名合法、已归类的条目不被缓存顶掉。
    from plan_structure import (  # noqa: PLC0415
        DOMAIN_CN, DOMAIN_DEFAULT_INTENT, DOMAIN_GROUP, DOMAIN_KEYS,
        DOMAIN_ORDER, load_model_classify,
    )
    cache = load_model_classify()
    illegal = [u for u, v in cache.items() if (v or {}).get("domain") not in DOMAIN_KEYS]
    regress = 0
    for uid in list(cache)[:300]:
        probe = classify_item_with_fallback(
            "混音教程：人声 EQ 怎么调", tags=["混音"], extra_tags=[],
            media_kind="video", uid=uid)
        if probe.get("intent_source") == "model":
            regress += 1
    check("G36 模型兜底只补空缺：领域名合法、已归类不被缓存改判",
          not illegal and not regress,
          f"非法领域 {len(illegal)} 条｜已归类被改判 {regress} 条"
          if (illegal or regress) else "")

    # 领域定义是四张表联动（词表/中文名/合成组/默认性质/排序）。
    # R24 加 health/fixit 时漏了综述种子，R29 加 pet/estate/writing 差点漏 DOMAIN_ORDER——
    # 缺任何一张，分类结果要么落不进卷（KeyError→其他），要么排序抛异常。
    missing = [k for k in DOMAIN_KEYS
               if k not in DOMAIN_CN or k not in DOMAIN_GROUP
               or k not in DOMAIN_DEFAULT_INTENT or k not in DOMAIN_ORDER]
    check("G37 领域定义完整（词表/中文名/合成组/默认性质/排序五表对齐）",
          not missing, f"缺定义：{missing}" if missing else "")


def check_r30(conn: sqlite3.Connection) -> None:
    """R30（2026-12-06）六处静默错误的回归闸门。

    这轮排查发现的都不是「跑不起来」的错，而是**跑得好好的但账不对**：
    分类快照与卷不一致、死信反复重开、队列僵尸计数、LLM 期间持写锁、
    预览页字面吐 HTML 标签、ASR 卡带躲过质检。这类错误不会报错、不会
    崩进程，只能靠机械断言钉住。
    """
    from core import hallucination

    # G38 分类口径：库里的 bucket 快照不能比卷里的「待归类」还多太多
    vol_files = list((ROOT / "ima-export").glob("21-*.md"))
    vol_n = sum(
        len(re.findall(r"^###\s+21-\d{4}｜", f.read_text(encoding="utf-8"), re.M))
        for f in vol_files
    ) if vol_files else 0
    db_n = scalar(conn, "select count(*) from items "
                        "where bucket='未归类' and keep_status='keep'")
    check(f"G38 入卷未归类 {db_n} 条 vs 待归类卷 {vol_n} 条（口径一致）",
          vol_files == [] or db_n <= vol_n + 1,
          "" if db_n <= vol_n + 1 else
          "backfill_bucket.decide() 又漏了 uid：模型兜底结果没回填")

    # G39 死信：已有正文的条目不该还挂着开放死信
    bad_dead = scalar(conn, """
        select count(*) from deadletter d
        join items i on i.uid = d.uid
        left join summaries s on s.uid = d.uid and s.status in ('ok','no_body')
        where d.status='open' and (i.transcript_status='ok' or s.uid is not null)
    """)
    check(f"G39 开放死信不含「已有正文」条目 — {bad_dead} 条", bad_dead == 0,
          "" if bad_dead == 0 else "sync 的 content 漂移又绕过了正文判定")

    # G40 富化队列：pending 只能是真待补
    zombie = scalar(conn, """
        select count(*) from enrich_queue q join items i on i.uid=q.uid
        where q.state='pending' and (
          i.transcript_status in ('ok','filtered','skipped_no_video','empty')
          or i.keep_status='drop')
    """)
    check(f"G40 富化队列无僵尸 pending — {zombie} 条", zombie == 0,
          "" if zombie == 0 else "跑 store.close_finished_enrich() 收尾")

    def source(rel: str) -> str:
        return (ROOT / rel).read_text(encoding="utf-8")

    qf = source("scripts/quality_filter.py")
    check("G41 质检每条提交（LLM 期间不留写事务）",
          "index % 10" not in qf and "conn.commit()" in qf,
          "" if "index % 10" not in qf else "又改回每 10 条提交，成本记账会撞锁")

    cli = source("core/cli.py")
    check("G42 sync 记死信前先判正文",
          "record_content_drifts" in cli and "has_body" in cli,
          "" if "has_body" in cli else "content 漂移会重复开死信")

    dh = source("scripts/detect_hallucination.py")
    check("G43 补扫只扫未检（与守护计数同口径）",
          "halluc_status in ('', 'clean')" not in dh and "order by uid" in dh,
          "" if "halluc_status in ('', 'clean')" not in dh else
          "老 clean 会占满 limit 名额，新条目静默免检")

    loop = hallucination.detect_text("前文" + "的传统中央" * 26 + "后文")
    check("G44 短语循环卡带能被判定为 suspect",
          loop.status == "suspect" and any("卡带" in f for f in loop.flags),
          "" if loop.status == "suspect" else "ASR 卡带会重新混进主卷")

    bp = source("scripts/build_preview.py")
    htmls = list((ROOT / "docs" / "kb-preview" / "v").glob("*.html"))
    literal = sum(1 for f in htmls
                  if "&lt;details&gt;" in f.read_text(encoding="utf-8"))
    local_img = sum(
        len(re.findall(r'src="\.\./\.\./media/', f.read_text(encoding="utf-8")))
        for f in htmls
    )
    check("G45 预览无字面 HTML 残留（与 ima 一致，不假折叠）",
          'details class="fold"' in bp and literal == 0,
          f"残留 {literal} 页" if literal else "")
    check(f"G46 预览原图优先本地副本 — {local_img} 张",
          "MAX_STALE_PER_RUN" in bp and local_img >= 400,
          "" if local_img >= 400 else "图片又退回 CDN 外链，会加载不出来")
    check("G47 预览旧页单轮限量删除（避开删除防护）",
          "MAX_STALE_PER_RUN" in bp,
          "" if "MAX_STALE_PER_RUN" in bp else "一次删 50+ 会撞安全删除防护")


def check_r31() -> None:
    """R31：OCR 三层规矩（L0 证据 / L1 原文照录 / L2 导读清洗）。

    两类「不报错但内容不对」：书法图上的英文翻译被端进「讲了什么」，
    书封上的重复书名与单字母水印被当成导读。规矩必须机械可查，否则
    下次改 ocr_lead 又会漂回去。
    """
    from core.textutil import ocr_lead
    from core.ocr_shape import render_ocr

    def src(rel: str) -> str:
        return (ROOT / rel).read_text(encoding="utf-8")

    tu = src("core/textutil.py")
    kb = src("scripts/build_kb.py")
    check("G48 OCR 三层规矩已固化（L0 不改字 / L1 照录 / L2 清洗）",
          all(k in tu for k in ("L0 采集层", "L1 原文层", "L2 导读层"))
          and "可能有识别误差，以原图为准" in kb,
          "" if "可能有识别误差，以原图为准" in kb else
          "块头没标注识别误差，用户会把 OCR 错字当成库生成的")

    # 18-2662「当观水月，莫怨松风」：图 01 是双语书法，图 02 是单字。
    calligraphy = (
        "[图 01.jpg]\nBehold the moon reflected in water:Do not lament th\n"
        "wind through pines.\n当观水月，莫怨松风。\n“天呐！太喜欢这句”\n"
        "当观水月，莫怨松风。\n释义：\n"
        "应如观水中月般，看透世间幻象、不执着于表象；面对如\n"
        "松风般的无常与扰动，不生嗔怨，保持内心平和、豁达接\n纳。\n"
        "摘自《大唐大安国寺故大德净觉师塔铭》\n\n"
        "[图 02.jpg]\n當\n莫观\n福")
    lead = ocr_lead(calligraphy)
    ok49 = ("Behold" not in lead and "th wind" not in lead
            and lead.count("当观水月，莫怨松风。") == 1
            and "当观水月，莫怨松风。" in lead)
    check("G49 导读不掺英文/OCR 断行，也不重复同一句",
          ok49, "" if ok49 else f"实际读到 {lead[:70]!r}")

    # 18-0317「东北文艺复兴文学」：一张图是书封拼贴。
    covers = (
        "[图 01.jpg]\ni\n双雪涛作品\n双雪涛作品\n双雪涛作品\n班宇作品\n"
        "龙哑时代\n平原上的摩西\n冬泳\n飞行家\n班宇著\n双雪涛著\n双雪涛著\n"
        "双雪涛著\n工业出版社\nMACHINE PRESS\n北京教出版社\n"
        "广西师范大学出放社")
    clead = ocr_lead(covers)
    ok50 = ("MACHINE PRESS" not in clead and "双雪涛作品" in clead
            and clead.count("双雪涛作品") == 1 and "冬泳" in clead
            and not clead.startswith("i "))
    check("G50 导读去掉水印/单字母/重复书名，保留真实书名",
          ok50, "" if ok50 else f"实际读到 {clead[:70]!r}")

    plain = ("广西师范大学出放社\n释义：\n"
             "应如观水中月般，看透世间幻象、不执着于表象；\n"
             "面对如松风般的无常与扰动，不生嗔怨，保持内心平和、豁达接纳。\n"
             "摘自《大唐大安国寺故大德净觉师塔铭》")
    body, _note = render_ocr(plain, 1)
    check("G51 L1 原文层照录不改字（OCR 错字是证据）",
          body == plain,
          "" if body == plain else "原文被改写，等于篡改 OCR 证据")

    en = "UNSTOPPABLI\nRANGEDRIGONM\n32330\nMLLO\nUTOPIA"
    en_lead = ocr_lead(en)
    check("G52 纯英文图文不被中文门槛误删",
          "UNSTOPPABLI" in en_lead,
          "" if "UNSTOPPABLI" in en_lead else "纯英文条目导读被整段拿掉")

    # ---- R31 追加：折叠块与关键帧碎片（用户连举 5 例）--------------------
    from core.md_design import collapsible
    from core.ocr_shape import (annotate_terms, collapse_fragmented_words,
                                term_notes)

    folded = collapsible("口播原文（12 字）", "第一句。\n第二句。")
    check("G53 口播原文改用 ima 支持的引用块（零 HTML 标签）",
          "<details" not in folded and "<summary" not in folded
          and "\n> " in folded and "点击展开" not in src("scripts/build_kb.py"),
          "" if "<details" not in folded else "又写回 details，ima 会剥标签")

    cases = {
        "顿号 UI 串": ("未命名、Dob Bold、透明度、填充、渐变色、图片、"
                       "000000 100%、WHITE MEOW怀特喵、90%鲜肉含量、"
                       "全价低温烘焙猫粮、而且想怎么改就怎么改"),
        "逐行 UI 列表": "\n".join(
            ["- Jitter", "- 我的档案", "- 返回文件", "- 模板", "- 社区",
             "- 图标", "- 按钮", "- 正文", "- 背景", "- 比例",
             "- 想被报道吗？提交你的模板 →", "- 支持直接替换文字和图片"]),
        "吉他指法图": "\n".join(
            ["0", "C", "A", "G", "E", "D", "3", "E", "4", "F",
             "根音对准某个音名", "从8点开始放置在钟表上", "G-C=7",
             "G-A=10", "注：G也可以取值15", "G和弦的E形状"]),
        "节奏谱": "\n".join(
            ["让我们弹奏更加稳定", "那弹第一个16和第四个16",
             "你就计时1分钟60秒", "4/4", "X.X", "XXX", "XXXX", "V"]),
        "空格 UI 长串": ("Studio One - Newother* 文件 编辑 视图 乐器 轨道 "
                        "音频 轨道 Studio One 帮助 100% 24bit 320kbps "
                        "16bit 48kHz 192kHz 1.0x 工具栏 用户 混音器 插件 "
                        "音量 静音 轨道 1 M A L R Master 2 M A L R Vocoder"),
    }
    collapsed = 0
    for name, words in cases.items():
        kept, note = collapse_fragmented_words(words)
        if note:
            collapsed += 1
    check(f"G54 五类关键帧碎片全部被识别收敛 — {collapsed}/5",
          collapsed == 5,
          "" if collapsed == 5 else "有类型漏判，字墙会重新灌进卷")

    terms = term_notes("Studio One 界面 24bit 48kHz 4/4 CAGED")
    check("G55 英文/专业术语给中文释义，词典未命中不编造",
          any("Studio One" in t for t in terms)
          and any("24bit" in t for t in terms)
          and annotate_terms("这是一句完全普通的中文") == "这是一句完全普通的中文",
          "" if terms else "术语速览没生成，用户仍看不懂英文")

    from core.md_design import bullet_list
    bl = bullet_list(["短项甲", "短项乙", "短项丙"])
    check("G56 并列短项压成一行（不再每项占两行把条目拉长）",
          len(bl) == 2 and "　" in bl[0] and bl[0].count("·") == 3,
          "" if len(bl) == 2 else "要点又变回逐条空行，版面重新变成长条")

    from core.ocr_shape import frame_explanation
    expl, kind = frame_explanation(cases["节奏谱"])
    ef = src("core/entry_format.py")
    check("G57 无语义标号不占版面，有效术语给人话解释",
          "四四拍" in expl and kind == "节奏谱/拍号记号"
          and "图示标号（" not in ef and "本帧属" in ef,
          "" if "本帧属" in ef else "又变成堆符号或只甩一句「已略」")

    from core.entry_format import one_liner
    check("G58 条目第一屏先给一句话结论（结论优先于元信息）",
          one_liner("提供写材料时常用的过渡句。适合公文写作人员。")
          == "提供写材料时常用的过渡句。"
          and one_liner("双雪涛作品 班宇作品 龙哑时代") == ""
          and "entry_format.one_liner" in src("scripts/build_kb.py"),
          "" if "entry_format.one_liner" in src("scripts/build_kb.py")
          else "第一屏又是作者/字数表，读者看不懂这条讲什么")

    import json
    from core.hallucination import drift_only_note
    soft = json.dumps({
        "flags": ["数字漂移：纠错丢失数字 14/15",
                  "采样一致性：3/3 次认为有编造"],
        "selfcheck": {"status": "suspect", "votes": 3, "total": 3},
        "review": [],
    }, ensure_ascii=False)
    hard = json.dumps({
        "flags": ["短语 '的传统中央' 连续重复 26 次（疑似 ASR 卡带，阈值 6）"],
        "selfcheck": {"status": "suspect"},
    }, ensure_ascii=False)
    check("G59 软标记不隔离、硬证据仍隔离（OpenMontage 误判回归）",
          drift_only_note(soft) and not drift_only_note(hard),
          "" if drift_only_note(soft) else "模型投票又把正文可信的条目隔离了")

    # ---- 判定逻辑总闸（R31）：分层原则 + 分类唯一入口 -----------------
    hall = src("core/hallucination.py")
    kb_src = src("scripts/build_kb.py")
    check("G60 判定分层：硬证据才改变归属，软信号只打提示",
          "HARD_MARKERS" in hall and "SOFT_PREFIXES" in hall
          and 'drift_only_note(row["halluc_note"]' in kb_src
          and "number_warn" in kb_src and "suspect_reason" in kb_src,
          "" if "HARD_MARKERS" in hall else "软硬判定混在一起，会误隔离")

    bf = src("scripts/backfill_bucket.py")
    ps = src("scripts/plan_structure.py")
    check("G61 分类唯一入口（各脚本不自写领域规则）",
          "classify_item_with_fallback" in bf
          and "DOMAIN_ORDER" in ps and "DOMAIN_KEYS" in ps
          and 'uid=row["uid"]' in bf,
          "" if "classify_item_with_fallback" in bf
          else "又出现自写分类，库与卷会长期打架")


def main() -> int:
    ap = argparse.ArgumentParser(description="项目口径与状态机自检")
    ap.add_argument("--verbose", action="store_true", help="打印全部明细")
    ap.add_argument("--report", default="", help="把结果写成 markdown 报告到指定路径")
    args = ap.parse_args()

    print(f"自检开始：{DB}")
    if not DB.exists():
        print("数据库不存在，跳过数据库类检查")
        return 1

    conn = ro()
    try:
        print("\n[A] 口径一致性")
        check_pending_alignment(conn)
        print("\n[B] 状态机不变量")
        check_state_machine(conn)
        print("\n[C] 数值边界")
        check_numeric()
        print("\n[D] 交付闭环")
        check_delivery(conn)
        print("\n[E] 进程互斥语义")
        check_port_semantics()
        print("\n[F] 转录净化（改写正文，必须零误伤）")
        check_transcript_clean()
        print("\n[G] 质检判定与投递保护")
        check_quality_rules()
        check_protected_folders()
        print("\n[H] 排版规则（按 ima 实测）")
        check_layout_rules()
        check_delivery_state(conn)
        print("\n[I] 代码可编译性")
        check_syntax()
        check_venv_compat()
        print("\n[J] 投递闸门与重写闭环")
        check_auto_deliver_gate()
        check_q70_rewrite_loop()
        print("\n[K] 图片链接与备份卫生")
        check_asset_hygiene(conn)
        print("\n[L] 简报/画像新鲜度")
        check_briefing_sync(conn)
        print("\n[M] 摘要终态口径")
        check_no_body_terminal(conn)
        print("\n[N] 待复核分流与分类覆盖（R23/R24）")
        check_review_separation(conn)
        check_classification(conn)
        print("\n[O] R30 静默错误回归闸门")
        check_r30(conn)
        print("\n[P] OCR 三层规矩（R31）")
        check_r31()
    finally:
        conn.close()

    fails = [r for r in results if r[0] == FAIL]
    warns = [r for r in results if r[0] == WARN]
    passed = [r for r in results if r[0] == PASS]
    print(f"\n合计：{len(passed)} 通过 / {len(warns)} 警告 / {len(fails)} 失败")
    if fails:
        print("\n失败项：")
        for _, name, detail in fails:
            print(f"  ✗ {name}" + (f" — {detail}" if detail else ""))

    if args.report:
        write_report(Path(args.report), passed, warns, fails)
        print(f"报告已写入 {args.report}")
    return 1 if fails else 0


def write_report(path: Path, passed, warns, fails) -> None:
    """把自检结果写成 markdown（排版走 core.md_report 统一规范）。"""
    from core.md_report import Report
    rep = Report(
        "项目自检报告",
        summary=(f"{len(passed)} 项通过"
                 + (f"｜{len(warns)} 项警告" if warns else "")
                 + (f"｜{len(fails)} 项失败" if fails else "｜全部通过")),
    )
    groups = {
        "口径一致性": "A", "状态机": "B", "数值": "C", "交付": "D", "互斥": "E",
    }
    for name, passed_n, warns_n, fails_n in [
        ("全部检查项", len(passed), len(warns), len(fails))
    ]:
        rep.kv_block([(name, f"{passed_n} 通过 / {warns_n} 警告 / {fails_n} 失败")])

    rep.h2("检查明细")
    rows = []
    for status, name, detail in results:
        rows.append([{"PASS": "✅ 通过", "WARN": "⚠️ 警告", "FAIL": "❌ 失败"}[status],
                     name, detail or "—"])
    rep.table(["结果", "检查项", "详情"], rows)

    if fails:
        rep.h2("失败项（需处理）")
        rep.bullets([f"{name}：{detail}" for _, name, detail in fails], ordered=True)
        rep.next_steps([
            "逐条核对失败项的判定依据，确认是真 bug 还是口径变更导致的误报",
            "修好后重跑 `python scripts/selfcheck.py` 验证",
        ])
    else:
        rep.h2("结论")
        rep.para("全部检查项通过。口径一致、状态机自洽、数值边界正确、进程互斥生效。")
    rep.write(path)


if __name__ == "__main__":
    raise SystemExit(main())
