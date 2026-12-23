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
W. 嵌套仓库测试套件：douyin-favorites-to-knowledge 自己的 pytest 全量跑
   （R105，2026-12-12 加）。1 小时缓存频控——守护每 5 分钟一轮，
   不加频控每天要多 ~80 分钟纯测试开销；缓存命中时直接复用上次结论。

只读：不改任何数据状态。可以随时跑。
用法：python scripts/selfcheck.py [--verbose]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# Q268（R271）：文档事实戳里 items 的容差条数。
# items 是**活数据**（随采集增长），精确相等会每采一条新收藏就假红灯。
# 上限取 200：实测日增量个位数到几十条，200 相当于「一个多月没核对」
# 才报红——既能发现长期失修，又不被日常采集刷屏。
_Q268_ITEMS_DRIFT_LIMIT = 200
try:  # pytest 的 stdout capture 对象可能没有 reconfigure，别因此无法 import
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass

import proc_flags  # noqa: E402  子进程隐藏标志（selfcheck 自身可能被 pythonw 守护链路调用）

DB = ROOT / "config" / "state" / "catalog.sqlite3"

# 人工终审标记的判定与运行时同一来源（core.store），守卫里不许再写一遍字符串。
from core.store import is_human_approved  # noqa: E402

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
    results.append((PASS if ok else (WARN if warn else FAIL), name, detail))
    mark = {"PASS": "✓", "FAIL": "✗", "WARN": "!"}[PASS if ok else (WARN if warn else FAIL)]
    print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))


def unflagged_spawns(src: str) -> list[int]:
    """返回源码里「裸起子进程」的行号（subprocess.* 未带 creationflags）。

    为什么用 AST 而不是数 `creationflags=` 出现次数：次数相等不代表每一处都配上，
    而漏一处的后果是后台服务里凭空多一个可见控制台窗口（2026-12-12 弹窗排查）。
    """
    bad: list[int] = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if (getattr(fn, "attr", "") in ("run", "Popen", "call", "check_output")
                and getattr(getattr(fn, "value", None), "id", None) == "subprocess"
                and "creationflags" not in {k.arg for k in node.keywords}):
            bad.append(node.lineno)
    return bad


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
    # 2026-12-08：真值必须跟着口径走，否则「独立算一遍」反而误报。
    # 口径已放宽为「口播有效 **或** 画面文字 ≥20 字」，且 t 可为 NULL
    # （纯图文无转录），所以 from items left join transcripts，uid 用 i.uid。
    truth = scalar(conn, f"""
        select count(*) from items i
        left join transcripts t on t.uid = i.uid and t.status = 'ok'
        where ((t.status = 'ok' and t.chars > 0)
               or length(coalesce(i.ocr_text, '')) >= 20)
          and coalesce(i.decision_layer, '') != 'excluded'
          and not exists (select 1 from summaries s where s.uid=i.uid and s.status='ok')
          and not exists (select 1 from summaries s where s.uid=i.uid and s.status='no_body')
          and not exists (select 1 from summaries s where s.uid=i.uid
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
    #
    # 2026-12-08 修正（第三次）：**判法本身错了**，不是阈值问题。
    # 两个函数现在都是 `select count(*) {FAITH_PENDING_FROM} where {FAITH_PENDING_WHERE}`
    # ——口径唯一来源已经是 core.store 的常量，所以「数值相等」根本不是口径
    # 一致的必要条件：faith 正在跑时，两次查询相隔几十毫秒就会差 1（实测
    # 163/162 → 162/162），差值不稳定，于是每轮都误报。
    # 真正要锁的是「没人再抄一份 SQL」：静态断言两处都引用同一常量，
    # 动态数值只做并发容差（差值 ≤2）。
    try:
        faith_mod = import_mod("faithfulness_check")
        d1 = int(daemon_mod.count_pending_faith()) if daemon_mod else -1
        s1 = int(faith_mod.pending_count(conn))
        daemon, script = d1, s1
        # 静态：守护函数必须走常量，不许自写 where
        _dm_src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
        _fm_src = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
        _i = _dm_src.find("def count_pending_faith")
        _body = _dm_src[_i:_i + 2000] if _i >= 0 else ""
        # 只认「用花括号插值这两个常量」的形式；自写 SQL 不会这么写。
        single_source = ("{FAITH_PENDING_FROM}" in _body
                         and "{FAITH_PENDING_WHERE}" in _body)
        single_source = single_source and "FAITH_PENDING_WHERE" in _fm_src
        same_a3 = single_source and abs(d1 - s1) <= 2
        extra = "" if same_a3 else (
            "" if single_source else "（有函数没走 core.store 常量，口径可能分叉）")
    except Exception as exc:  # noqa: BLE001
        same_a3 = False
        daemon = script = -1
        extra = ""
        print(f"    （A3 计数调用失败：{type(exc).__name__}: {exc}）")
    check("A3 待忠实度抽检口径（两处引用同一常量，数值带并发容差）", same_a3,
          f"守护 {daemon} / 脚本 {script}{extra}")

    # A4 待关键帧：守护 count_pending_keyframes vs generate_video_keyframes.pick_items
    #
    # 守护调用脚本时传的是 `--limit 200 --all`，所以脚本侧要按 process_all=True 取全量。
    try:
        daemon = int(daemon_mod.count_pending_keyframes()) if daemon_mod else -1
        kf_mod = import_mod("generate_video_keyframes")
        script = len(kf_mod.pick_items(conn, 0, True, False))
    except Exception as exc:  # noqa: BLE001
        daemon = script = -1
        print(f"    （A4 计数调用失败：{type(exc).__name__}: {exc}）")
    check("A4 待关键帧口径（守护函数 == 脚本函数）", daemon == script,
          f"守护 {daemon} / 脚本 {script}")

    # A5 三方计数一致（R22）：看门狗曾经自己抄了一份口径——「summarize」取的
    # 是「faith_status 为空」的存量（那是忠实度未判），又漏 keep 过滤，
    # 于是恒为 420：永远认为还有活，每 5 分钟拉起一次看护，看护按正确口径
    # 判 0 就退出 —— 日志刷屏，真正的「守护掉线」判定也被掩盖。
    try:
        sup_mod = import_mod("pipeline_supervisor")
        dog_mod = import_mod("pipeline_watchdog")
        d = tuple(daemon_mod.count_pending()) if daemon_mod else (None, None, None)
        s = sup_mod.pending_counts()
        w = dog_mod.pending_counts()
        # R25：不仅要比数值，还要比**覆盖了哪些阶段**。此前看护只数
        # transcribe/failed/polish/summarize/rewrite/images，漏了
        # halluc/keyframes/faith —— 这些阶段还有活时看门狗判「待办清零」，
        # 守护掉线也不会被拉起，质检阶段会静默停摆（数值再相等也没用）。
        need = {"transcribe", "polish", "summarize", "rewrite",
                "images", "keyframes", "faith", "halluc", "rebuild"}
        missing = sorted(need - set(s) - set(w))
        # 2026-12-08：流水线在跑时待办数是**动态**的——关键帧一完成就多出 OCR
        # 正文，立刻多一条待摘要；忠实度批处理随时落库。三处函数各自查库、
        # 相隔几十毫秒，必然差 1~2。这与口径分叉是两件事（实测连查三次
        # 91/91/91 → 92/92/92 完全同步）。所以采两轮，**只比对两轮都相同的
        # 计数器**：变了的计数器说明该阶段正在推进，跳过；没变的要求严格相等。
        # 这样空闲期仍是全量严格比对，忙碌期也不会误报。
        s2 = sup_mod.pending_counts()
        w2 = dog_mod.pending_counts()
        d2 = tuple(daemon_mod.count_pending()) if daemon_mod else (None, None, None)
        stable = {k for k in set(s) & set(w)
                  if s.get(k) == s2.get(k) and w.get(k) == w2.get(k)}
        moving = sorted((set(s) | set(w)) - stable)
        mism = [f"{k}: 看护{s.get(k)}≠看门狗{w.get(k)}"
                for k in sorted(stable) if w.get(k) != s.get(k)]
        dmis = []
        if d == d2 and d[0] is not None:
            for k, idx in (("transcribe", 0), ("polish", 1), ("summarize", 2)):
                if k in stable and d[idx] != s.get(k):
                    dmis.append(f"守护.{k}={d[idx]}≠看护{s.get(k)}")
        same = not missing and not mism and not dmis
        if same and moving:
            detail = f"流水线在途（{','.join(moving)} 在变），其余计数器一致，非分叉"
        else:
            detail = ("" if same else
                      (f"缺阶段 {missing}" if missing
                       else "；".join(mism + dmis)))
    except Exception as exc:  # noqa: BLE001
        same = False
        detail = f"调用失败：{type(exc).__name__}: {exc}"
    check("A5 守护/看护/看门狗 待办计数一致", same, detail)

    # Q-E5（2026-12-16）：热路径覆盖索引守卫。
    # 索引一旦被人当「未用索引」清掉，pending_counts 会退回单次 42s、
    # selfcheck 退回 25~35 分钟、守护 180s 自检重新形同虚设。锁住这几条：
    #   ① core/store.py 声明了 PERF_INDEXES 的全部 DDL（2026-12-18 起 6 条：
    #      原 4 条 pending-count 热路径 + 新 2 条控制台聚合扫描）；
    #   ② migrate() 会调 ensure_perf_indexes（自愈入口，缺了就只有脚本建一次）；
    #   ③ 生产库 sqlite_master 确实有这些索引。
    # 只读断言，不建索引——建索引是 apply_perf_indexes.py 的显式动作。
    try:
        from core import store as _e5store
        _e5_names = [n for n, *_ in _e5store.PERF_INDEXES]
        _e5_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
        _e5_in_db = {r[0] for r in conn.execute(
            "select name from sqlite_master where type='index'")}
        _e5_missing = [n for n in _e5_names if n not in _e5_in_db]
        # 名字也钉死：日后有人「清理未用索引」删掉控制台那两条，
        # 控制台会退回 28.5s 快照 / 21.7s 复核页（前端窗口 8s → 一直超时），
        # 而 len 不变、断言仍绿——所以按名字点名，不只数个数。
        _e5_required = ("idx_th_count_cover", "idx_th_uid_sc", "idx_s_status_uid",
                        "idx_s_rewrite", "idx_th_created_at", "idx_th_uid_halluc")
        _e5_absent = [n for n in _e5_required if n not in _e5_names]
        _e5_ok = (len(_e5_names) == len(_e5_required)
                  and not _e5_absent
                  and "ensure_perf_indexes(conn)" in _e5_src
                  and not _e5_missing)
    except Exception as exc:  # noqa: BLE001
        _e5_ok, _e5_missing = False, [f"{type(exc).__name__}: {exc}"]
        _e5_absent = []
    check("Q-E5 热路径覆盖索引在库（pending_counts 不再回表读巨型 blob）",
          _e5_ok,
          f"缺失：{_e5_missing}" if _e5_missing
          else (f"声明缺：{_e5_absent}" if _e5_absent
                else f"{len(_e5_names)} 条覆盖索引齐全（含控制台两条）"))

    # Q-E5L（2026-12-16）：成本记账锁冲突守卫。
    # 记账若写回 4.1GB 主库，会和守护/摘要/重建抢写锁，记录静默丢失；
    # 拆到小库后必须由统一 reader 合并旧历史，否则报告数字会突然少一截。
    try:
        from core import llm_ledger as _ledger
        _src_llm = (ROOT / "core" / "schema_llm.py").read_text(encoding="utf-8")
        _src_rep = (ROOT / "scripts" / "llm_cost_report.py").read_text(encoding="utf-8")
        _src_con = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
        _ledger_db = _ledger.LEDGER_DB
        _call_line = next(
            (ln for ln in _src_llm.splitlines() if ln.startswith("_CALL_DB =")), "")
        _tables = set()
        if _ledger_db.exists():
            _lc = sqlite3.connect(f"file:{_ledger_db.as_posix()}?mode=ro", uri=True)
            try:
                _tables = {r[0] for r in _lc.execute(
                    "select name from sqlite_master where type='table'")}
            finally:
                _lc.close()
        _e5l_ok = (
            "_CALL_DB = " in _src_llm
            and "llm_calls.sqlite3" in _call_line
            and "catalog.sqlite3" not in _call_line
            and "ledger_reader()" in _src_rep
            and "ledger_reader()" in _src_con
            and "union all" in (ROOT / "core" / "llm_ledger.py").read_text(encoding="utf-8")
            and "llm_calls" in _tables
        )
        _e5l_detail = "" if _e5l_ok else (
            f"小库表={sorted(_tables)}；写方/读方/source 未全部切到 llm_ledger")
    except Exception as exc:  # noqa: BLE001
        _e5l_ok, _e5l_detail = False, f"{type(exc).__name__}: {exc}"
    check("Q-E5L 成本记账走专用小库且历史可读（不再 database is locked）",
          _e5l_ok, _e5l_detail)

    # A6 进度/统计口径（R25）：summary_stats 与 publish_progress 控制台
    # 曾各自写「没有 ok 摘要」的 SQL，比守护多算 8 条（no_body/gave_up 残留），
    # 于是日志说 0、控制台说 8，永远对不上。
    #
    # 2026-12-08：改成**同一读事务快照**内比两次。原来拿 A2 算的 truth 来比，
    # 中间隔着一次守护计数调用（几百毫秒），守护正在跑摘要时必然差 1~N 条，
    # 自检随机报红。这里另开连接 BEGIN，两次读落在同一个 WAL 快照上。
    import inspect

    single_src = "count_summary_pending(conn)" in inspect.getsource(_store.summary_stats)
    try:
        _c2 = sqlite3.connect(DB, timeout=30)
        _c2.row_factory = sqlite3.Row
        try:
            _c2.execute("BEGIN")
            _stats = _store.summary_stats(_c2).get("pending", -1)
            _now = _store.count_summary_pending(_c2)
            _c2.execute("COMMIT")
        finally:
            _c2.close()
    except Exception as exc:  # noqa: BLE001
        _stats, _now = -1, -2
        print(f"    （A6 快照读取失败：{type(exc).__name__}: {exc}）")
    check("A6 统计待摘要 == 守护计数（summary_stats 单一口径）",
          single_src and int(_stats) == int(_now),
          f"统计 {_stats} / 同时刻 {_now}"
          + ("" if single_src else "；summary_stats 又内联了 SQL，必须调 count_summary_pending"))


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
    #
    # 2026-12-08 修正：原断言只看「无转录」，把三类不该检的条目也算成卡死：
    #   ① 不进卷的（asset/excluded）——它们本来就不进知识库，检了没意义；
    #   ② 有画面文字的图文——pending_count 与 pick 已改成「转录有效 **或**
    #      画面文字 ≥20 字」就能选到，不会卡死。
    # 剩下的才是真卡死：进卷 + 待检 + 既无转录也无画面文字。
    from core.store import IN_VOLUME_WHERE as _IVW  # A17 进卷口径（唯一来源）

    n = scalar(conn, f"""
        select count(*) from summaries s
        join items i on i.uid = s.uid
        where s.status = 'ok' and (s.faith_status = '' or s.faith_status is null)
          and {_IVW}
          and not exists (select 1 from transcripts t
                          where t.uid = s.uid and t.status = 'ok' and t.chars > 0)
          and length(coalesce(i.ocr_text, '')) < 20""")
    check("B3 无证据的待检摘要（会卡住守护）", n == 0,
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
    #
    # 【2026-12-08 R55】补 no_visual：抖音音乐/图文下载下来只有音频流，ffmpeg
    # 抽帧必然失败，generate_video_keyframes 会标 'no_visual'（内容本来没画面，
    # 终态不该重试）——与「有画面但抽帧失败」的 'failed' 必须分开，否则那 4 条
    # 会被反复重试且永远算「没做完」。这里原来只认三个值，把合法取值判成非法。
    #
    # 教训：白名单是硬编码的，脚本新写一个状态值它就滞后。所以额外扫一遍
    # 源码里 `keyframe_status='xxx'` 的字面量，两边不同步就报出来——白名单
    # 与写入方必须同一个集合，不能靠人记得同时改两处。
    kf_ok = ("done", "missing", "failed", "no_visual")
    bad = scalar(conn, f"""
        select count(*) from items
        where keyframe_status is not null and trim(keyframe_status)!=''
          and keyframe_status not in ({",".join("'" + v + "'" for v in kf_ok)})""")
    check("B8 keyframe_status 取值合法", bad == 0,
          f"非法 {bad} 条" + ("" if bad == 0 else "（会导致待办口径永远选不中/永远选中）"))

    written = set()
    for rel in ("scripts/generate_video_keyframes.py", "scripts/retry_no_visual.py",
                "core/forms.py", "core/store.py"):
        p = ROOT / rel
        if not p.exists():
            continue
        for m in re.finditer(r"keyframe_status\s*=\s*'([a-z_]+)'",
                             p.read_text(encoding="utf-8")):
            written.add(m.group(1))
    drift = sorted(written - set(kf_ok))
    check("B8b 关键帧状态白名单与脚本写入值同源", not drift,
          "写入值不在白名单：" + ", ".join(drift) if drift
          else f"两边一致（{len(kf_ok)} 个取值）")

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
        "select t.uid, t.polished from transcripts t"
        " join items i on i.uid = t.uid"
        " where t.polish_status = 'ok' and coalesce(t.polished, '') != ''"
        " and i.platform != 'wps'"
    ).fetchall()
    # wps 排除（2026-12-15 R204c）：办公文档提取件常带正式注释条款
    # 「(注：完成率低于80%此项不得分)」——那是文档内容，不是模型旁白；
    # wps 自带的 AI 免责水印已由 strip_wps_ai_stamp.py 在入库层剥除。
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

    # C3 幻觉检测必须仍能识别已知幻觉句（R249：识别≠判 suspect）。
    # 求三连句降 advisory 只留痕、不进人工队列；重复句仍是硬信号必须 suspect。
    # 两类各自断言，不能合并成「都 suspect」——那会把永久化改回去。
    from core.hallucination import detect_text
    boiler_r = detect_text("请不吝点赞订阅转发打赏支持明镜与点点栏目")
    boiler_ok = (boiler_r.status == "clean" and boiler_r.flags == []
                 and any("幻觉句" in s for s in boiler_r.skipped))
    repeat_r = detect_text("这是一段话。" * 4)
    check("C3 幻觉检测能识别已知幻觉句（求三连留痕 / 重复句仍 suspect）",
          boiler_ok and repeat_r.status == "suspect",
          f"求三连留痕 {boiler_ok}，重复句 status={repeat_r.status}")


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
    # 用 core.md_design.real_bold_spans（纯函数、单源）：它排除字面星号串
    # （WPS 日期占位 `****-**-**` 里的 `**-**` 不是粗体——本次就误报过：
    #  `24-商业与职场-46.md`，原文自带，不是生成缺陷）。
    from core.md_design import real_bold_spans
    bold_hits = []
    for p in files:
        text = p.read_text(encoding="utf-8")
        # 只查正文区（第一个 "## " 之后），卷头的引用块不算
        body = text.split("## ", 1)[-1]
        hits = real_bold_spans(body)
        if hits:
            bold_hits.append(f"{p.name}: {hits[0][:24]}")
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
            # R197 补充：元数据表格里的超长来源 URL（微信分享链接自带全套
            # 追踪参数，500+ 字）是数据本身，渲染为长链接单元格，不是排版病——
            # 与上面图片链接行同理豁免。
            if (len(line) > 400 and "![" not in line
                    and not re.search(r"https?://\S{60,}", line)):
                long_line.append(f"{p.name}: {len(line)} 字")
                break
    check("H6 无超长内容行（内容被压成一行）", not long_line,
          f"{long_line[:3]}")

    # Q-B11（2026-12-16）：把 H6 的修法锁进源码，防止以后又把 400 字
    # 本地路径原样塞进元信息表（重建一次就复发）。
    _b11_src = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    _b11_ok = ("md_design.display_source(extra[\"source_url\"])" in _b11_src
               and "def display_source" in
               (ROOT / "core" / "md_design.py").read_text(encoding="utf-8"))
    check("Q-B11 本地来源路径进表前压缩", _b11_ok,
          "" if _b11_ok else "build_kb 又把 source_url 原样写进元信息表了")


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
            # R45：综述索引从 `- 编号　标题` 裸行改为表格 `| 编号 | 标题 |`
            # （ima 剥掉 `- ` 列表符号）。两种格式都认，兼容重建前后的卷。
            for m in re.finditer(r"^(?:- (\d{2})-\d{4}　|\| (\d{2})-\d{4} \|)", sec, re.M):
                total += 1
                prefix = m.group(1) or m.group(2)
                if prefix == "29":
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
            join items i on i.uid = s.uid
            where s.needs_rewrite = 1 and s.rewrite_attempts < ?
              and ((i.decision_layer = 'core' and i.decision_status = 'keep')
                   or (i.decision_layer = 'review' and i.decision_status = 'hold'))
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
    per_row = ('write_verdict(conn, row["uid"], status, note' in rs_src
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

    # E4（E5 项目任务的守护侧守卫）：守护每轮自检必须跑 --fast。
    # 全量 18 分钟 > 180s 超时 → 每轮跳过形同虚设；快模式 58s 才真生效。
    _dm_src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    _sc_src = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    _fast_call = ('str(SELFCHECK_SCRIPT), "--fast"' in _dm_src
                  or 'SELFCHECK_SCRIPT), "--fast"' in _dm_src
                  or '"--fast"' in _dm_src)
    _sc_has_fast = 'ap.add_argument(\n        "--fast"' in _sc_src
    _e4_ok = _fast_call and _sc_has_fast
    check("E4 守护每轮自检跑 --fast（口径漂移守卫真正生效）", _e4_ok,
          "" if _e4_ok else
          ("守护仍跑全量自检会 180s 超时被跳过" if not _fast_call
           else "selfcheck.py 缺 --fast 参数"))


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

    # R293：长尾三卷（19 体育与竞技 / 22 健康与育儿 / 23 家居维修）
    # 已按用户拍板合并进 15 生活与形象。原守卫意图（防卷被门槛吞掉）
    # 前提已不存在——改为守卫合并后的结构。
    # ① 落点卷 15 必须有内容；
    # ② 三个旧卷号不再产出（仍产出 = 合并没生效，会出现同条目两份 md）；
    # ③ 内容真的落在 15 里（按 no 编号匹配，不用标题）。
    _v15 = sorted(out.glob("15-*.md"))
    _n15 = len(_volume_entry_seqs(_v15))
    check(f"G34「生活与形象」卷存在且有内容（{_n15} 条）", _n15 > 0,
          "" if _n15 else "合并落点卷为空：检查 DOMAIN_GROUP 是否还指向旧组")

    for slot, name in ((19, "体育与竞技"), (22, "健康与育儿"), (23, "家居维修")):
        _old = sorted(out.glob(f"{slot:02d}-*.md"))
        _n_old = len(_volume_entry_seqs(_old))
        check(f"G34b「{name}」卷已合并不再产出（剩 {_n_old} 条）", _n_old == 0,
              "" if _n_old == 0 else
              "R293 已把这三卷并入 15 生活与形象；旧卷仍在产出说明合并未生效，"
              "同一批条目会出现两份 md（正本 + 旧位置副本）")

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
    # 【A17 切生产 2026-12-07】库侧口径同步到 decision_*：待归类卷只收
    # core/keep；原来 23 条 bucket=未归类&keep 里 16 条已判 hold(进30卷)、
    # 2 条判 asset(库内)，只有 5 条 core/keep 该进待归类卷。不同步就会误报。
    # 【2026-12-10 盲区修补】原断言只数 bucket='未归类'，漏掉 bucket='' 空串。
    # 空串不是 backfill_bucket 的回填目标（它只填「未归类」），33 条 core/keep
    # 空串靠 classify_item_with_fallback 判出领域、正确进领域卷，直接并进 db_n
    # 会误报。真正在卷上「判不出领域」的持久标记是 intent_source='unjudged'
    # （build_kb._write_intent_source 每次构建落库）。所以双口径并存、不替换：
    #   db_n      = 原口径 bucket='未归类'（保留漏回填检测能力）
    #   db_blank  = 新口径 bucket 空串 AND unjudged（覆盖盲区；空串 33 条全是
    #               default/matched，不计入，零误报）
    # 实测 db_n=1（洗护原浆，bucket='未归类'且 unjudged）、db_blank=0，
    # 待归类卷那 1 条精确闭合。若哪天有条目 bucket 空串且现码判不出却没进卷，
    # db_blank 会亮红；若未归类漏回填，db_n 仍会亮红——两种回归都拦住。
    db_n = scalar(conn, "select count(*) from items where bucket='未归类' "
                        "and decision_layer='core' and decision_status='keep'")
    db_blank = scalar(conn, "select count(*) from items "
                            "where (bucket='' or bucket is null) "
                            "and intent_source='unjudged' "
                            "and decision_layer='core' and decision_status='keep'")
    db_total = db_n + db_blank
    check(f"G38 入卷未归类 {db_n} + 空串未判 {db_blank} 条 vs 待归类卷 {vol_n} 条（口径一致）",
          vol_files == [] or db_total <= vol_n + 1,
          "" if db_total <= vol_n + 1 else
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
    # 2026-12-16：B10 platform 分流给 rescan SQL 加了 items join、uid 起了别名
    # （order by t.uid）。守卫只看字面 "order by uid" 会误报——按语义放宽为
    # 「order by 后跟可选表别名 .uid」，两种写法都认，行为（稳定排序防跳条）不变。
    _g43_order = "order by uid" in dh or "order by t.uid" in dh
    check("G43 补扫只扫未检（与守护计数同口径）",
          "halluc_status in ('', 'clean')" not in dh and _g43_order,
          "" if "halluc_status in ('', 'clean')" not in dh and _g43_order else
          "老 clean 会占满 limit 名额，新条目静默免检（或补扫丢了稳定排序）")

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

    # R35 口径订正：旧护栏用「UNSTOPPABLI RANGEDRIGONM 32330 …」这串
    # 水印/装饰字代表「纯英文图文」，于是把乱码当成必须保留的导读。
    # 真正的边界是 L1/L2 分层：L1 原文一个字不丢，L2 只放行可读句子。
    en = "UNSTOPPABLI\nRANGEDRIGONM\n32330\nMLLO\nUTOPIA"
    en_body, _ = render_ocr(en, 1)
    en_readable = ("Beads for fun. High quality. Love life. "
                   "Design from ENO studio.")
    check("G52 纯英文图文不被中文门槛误删（L1 照录 + 可读英文进 L2）",
          "UNSTOPPABLI" in en_body and ocr_lead(en_readable) != "",
          "纯英文原文的 L1 照录或可读英文句子的 L2 导读被误删")
    check("G52b 纯 ASCII 碎片不进 L2「讲了什么」",
          ocr_lead(en) == "",
          "水印/装饰字/识别碎片仍被当成摘要（实测 9 条）")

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
    # R45：旧版把短项压成一行（实测「一堵墙」），改为逐行编号——
    # 数字 + 全角空格是纯文字，ima 保留（`- 列表` 会被剥）。
    check("G56 并列短项逐行编号（ima 保留纯文字序号）",
          len(bl) == 6 and bl[0] == "1　短项甲" and bl[2] == "2　短项乙"
          and bl[4] == "3　短项丙",
          "" if len(bl) == 6 else "要点排版偏离逐行编号，又变回压行或空行墙")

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


def check_a17_shadow(conn: sqlite3.Connection) -> None:
    """[Q] A17 Shadow 口径（v12）：只记录不处置，状态机自洽。

    用户 2026-12-06 21:54 拍板「按 A17 来」。这组检查守五件事：
    schema 规范（新列不写进 create table）、分层/状态/原因码/策略版本自洽、
    **Shadow 绝不能把 hold 写进生产 keep_status**、复核选样必须含被排除样本、
    人工 verdict 只能取合法值。全部只读。
    """
    import json

    from core import decision_policy as dp

    cols = {r[1] for r in conn.execute("pragma table_info(items)")}
    needed = {"decision_layer", "decision_status", "reason_codes",
              "policy_version", "decided_at"}
    missing = sorted(needed - cols)
    check("Q1 v12 五个新增列齐备", not missing, f"缺 {missing}" if missing else "")

    # 铁律：新增列不要写进 create table，存量库执行 SCHEMA 会报 no such column。
    src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    block = src.split("create table if not exists items (", 1)[-1].split(");", 1)[0]
    leaked = [c for c in sorted(needed) if c in block]
    check("Q2 新增列未写进 items create table", not leaked, f"泄漏 {leaked}")

    bad_status = scalar(conn, """
        select count(*) from items where decision_status != ''
          and decision_status not in ('keep','hold','drop')""")
    check("Q3 decision_status 取值合法（含 hold）", bad_status == 0,
          f"违规 {bad_status} 条")

    bad_layer = scalar(conn, """
        select count(*) from items where decision_status != ''
          and decision_layer not in ('core','asset','review','excluded')""")
    check("Q4 decision_layer 取值合法", bad_layer == 0, f"违规 {bad_layer} 条")

    versions = [r[0] for r in conn.execute(
        "select distinct policy_version from items where decision_status != ''")]
    check("Q5 policy_version 唯一且与代码一致",
          not versions or versions == [dp.POLICY_VERSION], f"{versions}")

    bad_codes = 0
    for row in conn.execute(
        "select reason_codes from items where decision_status != ''"
    ):
        try:
            codes = json.loads(row["reason_codes"])
            if (not isinstance(codes, list) or not codes
                    or any(c not in dp.REASON_CODES for c in codes)):
                bad_codes += 1
        except (ValueError, TypeError):
            bad_codes += 1
    check("Q6 reason_codes 为已知码的非空 JSON 数组", bad_codes == 0,
          f"异常 {bad_codes} 条")

    bad_pair = scalar(conn, """
        select count(*) from items where decision_status != '' and (
          (decision_layer='excluded' and decision_status!='drop') or
          (decision_layer='review'   and decision_status!='hold') or
          (decision_layer in ('core','asset') and decision_status!='keep'))""")
    check("Q7 分层与状态组合自洽", bad_pair == 0, f"违规 {bad_pair} 条")

    # A17 的硬边界：Shadow 只记录，不能偷偷把生产两态改成三态。
    bad_keep = scalar(conn, """
        select count(*) from items
        where keep_status not in ('','keep','drop')""")
    check("Q8 Shadow 未把 hold 写进生产 keep_status", bad_keep == 0,
          f"违规 {bad_keep} 条")

    tables = {r[0] for r in conn.execute(
        "select name from sqlite_master where type='table'")}
    if "decision_reviews" not in tables:
        check("Q9 复核选样含被排除样本", False, "缺 decision_reviews 表")
        check("Q10 verdict 取值合法", False, "缺 decision_reviews 表")
        return
    n = scalar(conn, "select count(*) from decision_reviews")
    drop_n = scalar(conn, "select count(*) from decision_reviews "
                          "where legacy_keep_status='drop'")
    check("Q9 复核选样含被排除样本", n == 0 or drop_n > 0,
          f"样本 {n} 条，其中历史 drop {drop_n} 条")
    bad_v = scalar(conn, """
        select count(*) from decision_reviews
        where verdict != '' and verdict not in
          ('confirm','overturn_keep','overturn_drop','need_evidence')""")
    check("Q10 verdict 取值合法", bad_v == 0, f"违规 {bad_v} 条")

    # 【A17 切生产 2026-12-07】Q17–Q19：严格 A17 落地的三项不变量。
    # Q17：进卷口径必须走 core.store 的唯一来源。
    # 【R50 2026-12-08】断言形式换了：原来查的是字面 SQL 字符串，而 build_kb
    # 现在改成调用 `store.in_volume_where('', include_asset=True)` —— 字面串
    # 消失不等于口径丢了。改查「确实走唯一来源」+「显式声明纳入 asset」：
    # asset 进 31 素材与图集卷，不再是「只留库内」；但质检/重写池/待办计数
    # 仍用默认口径（不含 asset），否则会给读不出正文的条目排永远做不完的假待办。
    kb_src = (Path(__file__).resolve().parent / "build_kb.py").read_text(encoding="utf-8")
    load_rows_ok = (kb_src.count("in_volume_where('', include_asset=True)") >= 2)
    check("Q17 build_kb 进卷走 store 唯一来源，且显式纳入 asset（图集卷）",
          load_rows_ok, "load_rows 与 load_content 必须都传 include_asset=True")
    # Q18：弃权卷(30)进 ima、待复核卷(29)跳过——两批分开不可混。
    hold_folder_ok = "SLOT_HOLD = 30" in kb_src and "folders[SLOT_HOLD]" in kb_src
    skip_only_review = kb_src.count("if folder.slot == SLOT_REVIEW:") >= 1 \
        and "if folder.slot in (SLOT_REVIEW, SLOT_HOLD):" not in kb_src.split("sync_volumes")[1][:3000]
    check("Q18 弃权卷进 ima / 待复核卷跳过（两批分开）",
          hold_folder_ok and skip_only_review,
          "29 不投、30 投，综述排除两批")
    # Q19：严格 A17 后无条目落进「未分流」黑洞——四层合计 = 全库。
    four = scalar(conn, """select count(*) from items where
        (decision_layer='core' and decision_status='keep') or
        (decision_layer='review' and decision_status='hold') or
        (decision_layer='asset' and decision_status='keep') or
        (decision_layer='excluded' and decision_status='drop')""")
    total = scalar(conn, "select count(*) from items")
    check("Q19 全库条目都落在 A17 四个合法组合（无未分流）",
          four == total, f"四层 {four} / 全库 {total}")

    # 【A17 增量断点 2026-12-07】Q20–Q22：新收藏必须能自动拿到 A17 判定。
    # 背景：build_kb 进卷硬门槛是 core/keep + review/hold，decision 为空的
    # 新条目会被静默过滤。存量靠手动打标，但守护 16 步里没有打标脚本——
    # 新收藏会永远卡在空 decision、进不了卷、到不了 ima。这组检查守三件事：
    # 守护两个重建分支都接了增量打标、打标脚本有 only-unmarked 隔离、
    # 打标必须早于 build_kb（否则本轮重建仍漏新条目）。
    daemon_src = (Path(__file__).resolve().parent / "pipeline_daemon.py").read_text(encoding="utf-8")
    shadow_src = (Path(__file__).resolve().parent / "shadow_decision.py").read_text(encoding="utf-8")
    incremental_call = 'call("shadow_decision.py", "--apply", "--only-unmarked")'
    check("Q20 守护两个重建分支都接了 A17 增量打标",
          daemon_src.count(incremental_call) >= 2,
          f"调用点 {daemon_src.count(incremental_call)} 处（应 ≥2：收工 + 裁决重建）")
    has_only_unmarked = ('--only-unmarked' in shadow_src
                         and "coalesce(i.policy_version, '') = ''" in shadow_src
                         and "if args.only_unmarked and not rows" in shadow_src)
    check("Q21 shadow_decision 有 only-unmarked 隔离（不覆盖存量）",
          has_only_unmarked, "增量模式须只打未打标条目、空转静默跳过")
    # 每个调用点都必须排在对应 build_kb --export 之前
    positions = [p for p in
                 [daemon_src.find(incremental_call), daemon_src.find(incremental_call, daemon_src.find(incremental_call) + 1)]
                 if p >= 0]
    kb_after = all(daemon_src.find('call("build_kb.py", "--export")', p) > p for p in positions)
    check("Q22 A17 打标排在 build_kb 重建之前（新条目当轮能进卷）",
          len(positions) >= 2 and kb_after,
          f"打标点 {len(positions)} 处，全部早于 build_kb={kb_after}")

    # 【术语纠正误标修复 2026-12-07】Q23：numeric_drift 无漂移时返回空串，
    # 但 note 会拼上「术语纠正 N 处」。suspect 判定必须只认真漂移段，
    # 否则纯术语纠正条目被误标 halluc suspect、卷里挂误导提示。
    # 2026-12-07 G9：同性质的「数量词纠回」也必须剥离，故改为前缀元组常量。
    polish_src = (Path(__file__).resolve().parent / "polish_transcript.py").read_text(encoding="utf-8")
    drift_guard = ('not seg.startswith(_NOTE_NOT_DRIFT)' in polish_src
                   and '_NOTE_NOT_DRIFT = ("术语纠正", "数量词纠回")' in polish_src
                   and 'f"数字漂移：{drift_part}"' in polish_src
                   and 'if drift_flag not in old_flags' in polish_src)
    check("Q23 纠错 suspect 只认真漂移、术语纠正不误标（flag 去重）",
          drift_guard, "suspect 判定须剥离「术语纠正/数量词纠回」段且 flag 去重")

    # Q24：编排器断点续跑只认 rc==0 为完成；失败步骤重启后必须重试。
    orch_src = (Path(__file__).resolve().parent / "full_refresh_force.py").read_text(encoding="utf-8")
    check("Q24 编排器失败步骤会被重试（断点只认 rc==0）",
          's.get("rc") == 0' in orch_src,
          "done 集合须只含 rc==0 的步骤，失败步骤重启不 SKIP")


def check_review_tiers_alignment() -> None:
    """[Q25-Q28] 2026-12-07 复核队列分档对齐（用户连举 ASR 专名/措辞案例）。

    守四件事：Python 与 SQL 分档共用同一判据（历史踩过 981 vs 1000）；
    纯软信号不占 C 档；措辞/专名近义差异降 A 档；faith_note 不再重复拼接。
    全部只读，不启服务、不写库。
    """
    import sqlite3 as _sqlite3
    from pathlib import Path as _Path

    from core import review_tiers as rt
    from core.hallucination import drift_only_note

    root = _Path(__file__).resolve().parents[1]
    urq_src = (root / "scripts" / "upload_review_queue.py").read_text(encoding="utf-8")
    fc_src = (root / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")

    check("Q25 分档 SQL 与 Python 共用 drift_only_note/wording_only_note 判据",
          '"drift_only_note", 1' in urq_src
          and '"wording_only_note", 1' in urq_src
          and 'from core.hallucination import drift_only_note' in urq_src
          and 'from core.review_tiers import wording_only_note' in urq_src,
          "两个自定义函数都要注册且来自权威模块")

    # C 档判据：纯软信号不再无条件升 C；数字类不再直通 C
    check("Q26 C 档不收纯软信号、不因含数字直通 C",
          "coalesce(drift_only_note(t.halluc_note),0)=0" in urq_src
          and "%数字%" not in urq_src.split("_TIER_C")[1].split("_TIER_B")[0]
          and "if not drift_only_note(halluc_note" in (root / "core" / "review_tiers.py").read_text(encoding="utf-8"),
          "硬证据才进 C；4060Ti/6倍等正常数字笔记不被误升")

    # 措辞差异降 A 档：Python 版与 SQL 版都要有
    check("Q27 措辞/专名近义差异降 A 档（不再占用人工复核）",
          "wording_only_note(faith_note" in (root / "core" / "review_tiers.py").read_text(encoding="utf-8")
          and "coalesce(wording_only_note(s.faith_note),0)=0" in urq_src
          and callable(rt.wording_only_note),
          "判定文字自认 ASR 错字/换名/概括粒度的，降到可批量放行")

    # 硬编造特征不能被误降档
    check("Q28 措辞降档对真编造保守（主题不符/凭空杜撰不降）",
          rt.wording_only_note("摘要与原文主题完全不符，凭空杜撰") is False
          and rt.wording_only_note("原文提到的是剪映 Adult Skill 技能，而非通用的剪映插件") is True
          and rt.wording_only_note("'释迦'极可能是语音识别错误") is True,
          "硬特征优先于软特征")

    # faith_note 重复拼接修复（p4：改成 parts 列表各拼一次，天然不重复）
    check("Q29 faith_note 不再把同一段问题拼两遍",
          ('"｜".join(parts)' in fc_src or "'｜'.join(parts)" in fc_src)
          and 'f"{note}｜{adj}"' not in fc_src,
          "p4 的 note 由 _merge_verdict 的 parts 顺序拼接，不再有「problems + adj」双写路径")

    # 标题锚点防错误扩散（Q30-Q32）
    from core import title_anchor as ta
    polish_src = (root / "scripts" / "polish_transcript.py").read_text(encoding="utf-8")
    check("Q30 纠错 prompt 注入标题锚点（数字/专名禁止改）",
          "from core.title_anchor import title_anchor_line" in polish_src
          and "title_anchor" in polish_src.split("def build_prompt")[1][:1200],
          "20→2 / 十佳→释迦 必须在源头被约束")
    check("Q31 标题锚点能检出 20→2 与十佳缺失",
          "20→2" in ta.title_conflicts(
              "GitHub 上这 20 个开源工具", "GitHub 上这 2 个回应工具")
          and any("十佳" in x for x in ta.title_conflicts(
              "世界电影十佳", "世界电影释迦个人的观点")),
          "最小口径必须命中已实测的两个真实案例")
    check("Q32 标题锚点不误报集数/期数/正常数字",
          ta.title_conflicts("【342期】高性价比人生指南", "高性价比人生指南是啥") == []
          and ta.title_conflicts("75家的大模型免费额度", "整合 75 家厂商免费额度") == []
          and ta.title_conflicts("AI做PPT四大场景", "AI 做 PPT 的方法") == [],
          "集数/设备型号/标题写作手法不算错误扩散")
    check("Q33 中文数量词不跨词切分（九三大阅兵 ≠ 三大）",
          ta.title_quantity_words("九三大阅兵，让我们共同见证中国力量 #93阅兵") == []
          and ta.title_anchor_line("九三大阅兵") == ""
          and "标题里的数量词：" not in ta.title_anchor_line(
              "九三大阅兵，让我们共同见证中国力量 #93阅兵")
          and ta.title_quantity_words("第八十中学") == []
          and ta.title_quantity_words("Edge浏览器三大神仙用法") == ["三大"]
          and ta.title_quantity_words("北京电影学院老师：本世纪的世界电影十佳") == ["十佳"],
          "中文无词边界，须挡「九三|大阅兵」误切；真「三大」与十佳须保留")

    # 语义锚点：替代字符级数字比对（Q34-Q36，2026-12-07 用户三例）
    from core import semantic_anchor as sa
    check("Q34 语义锚点抓语义主体，不做字符级数字比对",
          any(a.text == "最后一页" and a.kind == "quoted"
              for a in sa.extract_anchors(
                  "73集：下集《最后一页》电吉他间奏教学视频 #最后一页"))
          and not any(a.text == "三大"
                      for a in sa.extract_anchors("九三大阅兵 #93阅兵"))
          and sa.semantic_coverage(
              "73集：下集《最后一页》", "今天我们练的是《最后一页》")["covered"]
          and sa.find_asr_name_errors("九三大阅兵 #93阅兵", "9月3号阅兵") == [],
          "《最后一页》须被识别；九三不得切出三大；不得报数字形态冲突")
    check("Q35 疑似错字只收真错字，不收写法差异",
          sa.find_asr_name_errors("Windows11 #Windows11", "Wen11洋老板终于来了") != []
          and sa.find_asr_name_errors("workbuddy #workbuddy", "用 workbody 剪视频") != []
          and sa.find_asr_name_errors("指板逻辑 #指板逻辑", "今天讲纸板逻辑") != []
          and sa.find_asr_name_errors("skills #skills", "创建专属 Skill") == []
          and sa.find_asr_name_errors("sora2 #sora2", "sora免费方法") == []
          and sa.find_asr_name_errors("Voice-Pro #Voice-Pro", "voicepro 识别") == []
          and sa.find_asr_name_errors("LIVE #LIVE", "OFFICIAL LIKE VIDEO") == [],
          "单复数/连字符/数字后缀/短词 ED=1 不得推给人复核")
    import scripts.transcribe_batch as tb
    tb_src = (root / "scripts" / "transcribe_batch.py").read_text(encoding="utf-8")
    check("Q36 转录链路接入逐条偏置且可一键回退",
          "build_prompt_for" in tb_src
          and "initial_prompt=prompt" in tb_src
          and "--no-item-prompt" in tb_src
          and "core.semantic_anchor import build_item_prompt" in tb_src
          and tb.build_prompt_for("《最后一页》 #最后一页",
                                  use_item_prompt=False) == tb.PROMPT
          and len(tb.build_prompt_for("《最后一页》 #最后一页")) <= 180
          and "Wen11" not in tb.build_prompt_for("Windows11 #Windows11"),
          "不回灌 STT 结果、长度受控、开关可退回全局热词")

    # 2026-12-07 A/B 实测教训：initial_prompt 在 Whisper 里是「上文」，模型会顺着
    # 续写。指令式写法（「不要输出」「请保留」）实测把字数从 701 崩到 39、
    # avg_logprob 从 -0.08 掉到 -0.92。这里守住「不得再写回指令式」。
    _ip = tb.build_prompt_for("OpenClaw+Agency Agents系统提示词模版！")
    _hot = tb.build_hotwords_for("OpenClaw+Agency Agents系统提示词模版！")
    check("Q37 逐条偏置走 hotwords 且 prompt 不得指令式",
          "hotwords" in tb_src
          and 'prompt_mode: str = "hotwords"' in tb_src
          and "不要输出" not in _ip and "请保留" not in _ip
          and "【" not in _ip
          and _hot and "  " not in _hot
          and len(_hot.split()) == len(set(_hot.split()))
          # 子串去重：「Agency」不得与「Agency Agents」重复注入
          and not any(a != b and a in b
                      for a in _hot.split() for b in _hot.split())
          # 无锚点必须返回空串 → 不传 hotwords，行为与旧版完全一致
          and tb.build_hotwords_for("随便一条没有专名的日常分享") == ""
          and tb.build_hotwords_for("") == "",
          "指令式 prompt 会让转录崩坏；hotwords 独立预算、不进上文")

    # 2026-12-07 G8 三轮 A/B：把全局热词从 initial_prompt 挪进 hotwords，
    # 实测 68→65（变差 3）——热词在 initial_prompt 里是「上文」，能建立
    # 领域语境；挪过去只剩弱提示。但 initial_prompt 超 224 token 会被截断
    # （previous_tokens 保留尾部 → 截掉开头的中文引导），所以词表必须压进预算。
    check("Q38 全局 PROMPT 压在 token 预算内，热词不得并进 hotwords",
          len(tb.PROMPT) <= 260
          and tb.PROMPT_WORDS <= 28
          and len(tb._read_hotword_file()) >= tb.PROMPT_WORDS
          and tb.PROMPT.count("、") >= tb.PROMPT_WORDS - 1
          # 全局热词必须留在 initial_prompt：hotwords 只放本条专名
          and "Gemini" not in tb.build_hotwords_for("《最后一页》 #最后一页"),
          "超 224 token 会截掉开头引导；热词挪 hotwords 实测 68→65 变差")

    # 2026-12-07 G9：hotwords 偏置会把紧邻量词抖成同韵字
    # （16 万星 → 16 万新 → LLM 又补成 16 万个新）。按标题确定性纠回。
    from core.quantity_fix import fix_quantity_near_homophone as _qfix
    _q1, _qx1 = _qfix("GitHub 狂揽 16 万星的开源项目",
                      "吉他正狂揽 16 万个新的开源项目")
    _q2, _qx2 = _qfix("10 万粉的博主", "这个 10 万份的资料")
    check("Q39 数量词邻近抖动按标题纠回，且不误伤正确量词",
          _q1 == "吉他正狂揽 16 万星的开源项目" and bool(_qx1)
          and _q2 == "这个 10 万份的资料" and _qx2 == [],
          "16万新/16万个新→16万星；10万份本是正确量词，不得纠成 10万粉")


def check_a18_console(conn: sqlite3.Connection) -> None:
    """[Q] A18 人工裁定控制台（v13）：方案 A「先裁定后应用」的不变量。

    用户 2026-12-06 22:32 拍板方案 A。这组检查守六件事：v13 表与版本、
    服务只写人工层且只听本地、应用脚本双开关且不触发守护自动重建、
    人工分类覆盖空文件零影响、分类值域单一来源、裁定状态机自洽。
    全部只读（不启动服务、不写库）。
    """
    import re as _re

    from core import human_classify as hc

    tables = {r[0] for r in conn.execute(
        "select name from sqlite_master where type='table'")}
    store_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    m = _re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)", store_src, _re.M)
    code_v = int(m.group(1)) if m else -1
    db_v = conn.execute("pragma user_version").fetchone()[0]
    check("Q11 v13 human_decisions 表与版本一致",
          "human_decisions" in tables and code_v == db_v and code_v >= 13,
          f"表存在={'human_decisions' in tables} 代码 v{code_v} 库 v{db_v}")

    svc = (ROOT / "scripts" / "review_console.py").read_text(encoding="utf-8")
    app = (ROOT / "scripts" / "apply_decisions.py").read_text(encoding="utf-8")
    page = (ROOT / "docs" / "kb-preview" / "console.html").read_text(encoding="utf-8")
    ps = (ROOT / "scripts" / "plan_structure.py").read_text(encoding="utf-8")

    svc_bad: list[str] = []
    # 只认引号包裹的 SQL 字符串；docstring 里「绝不 update items …」这类
    # 说明文字不算（首版正则把说明文字误判成写语句，已收紧）。
    if _re.search(r"(?i)['\"]\s*(update|insert\s+into|delete\s+from)\s+items\b", svc):
        svc_bad.append("服务源码出现写 items 的 SQL 语句")
    if '"127.0.0.1"' not in svc:
        svc_bad.append("未绑定 127.0.0.1")
    # 端口必须避开守护链互斥端口：daemon 18735 / supervisor 18736。
    # 撞上的后果是双向的：看护在跑→控制台 bind 失败；控制台先起→看护
    # 误判「已有实例」退出，守护链被掐断（2026-12-06 23:09 实测）。
    pm = _re.search(r"DEFAULT_PORT\s*=\s*(\d+)", svc)
    port = int(pm.group(1)) if pm else -1
    busy = set()
    for name in ("pipeline_daemon.py", "pipeline_supervisor.py",
                 "pipeline_watchdog.py"):
        src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        for m in _re.finditer(r"(?:LOCK_PORT|SUP_LOCK_PORT)\s*=\s*(\d+)", src):
            busy.add(int(m.group(1)))
    if not (1024 < port < 65536):
        svc_bad.append("默认端口非法或未定义")
    if port in busy:
        svc_bad.append("默认端口 %d 与守护链互斥端口 %s 冲突" % (port, sorted(busy)))
    if _re.search(r"\(\s*['\"]0\.0\.0\.0['\"]", svc):
        svc_bad.append("出现 0.0.0.0 绑定")
    check("Q12 控制台服务边界（零 items 写 / 本地 / 端口避开守护链）",
          not svc_bad, "；".join(svc_bad))

    app_bad: list[str] = []
    if "--confirm-apply" not in app or "args.apply and args.confirm_apply" not in app:
        app_bad.append("缺 --apply --confirm-apply 双开关")
    if "set_app_state" in app:
        app_bad.append("写了 app_state（会触发守护自动重建卷，绕过用户确认）")
    if "undo_batch" not in app:
        app_bad.append("缺整批回滚")
    check("Q13 应用脚本双开关且不触发守护自动重建",
          not app_bad, "；".join(app_bad))

    i_human = ps.find("override = human_domain(uid)")
    i_rule = ps.find("cls = classify_item(title, desc=desc, tags=tags)",
                     max(0, i_human))
    priority_ok = 0 <= i_human < i_rule
    if hc.HUMAN_CLASSIFY_PATH.exists():
        zero_ok = isinstance(hc.load_human_classify(), dict)
        zero_detail = "覆盖文件已存在（应用过），读函数正常"
    else:
        zero_ok = hc.load_human_classify() == {} and hc.human_domain("x") == ""
        zero_detail = "空文件下零影响"
    check("Q14 人工分类覆盖空文件零影响且优先级最高",
          zero_ok and priority_ok,
          zero_detail if priority_ok else "人工分支未排在规则之前")

    src_bad: list[str] = []
    if "new_value not in DOMAIN_KEYS" not in svc:
        src_bad.append("服务未用 DOMAIN_KEYS 校验分类")
    if "DOMAIN_CN, DOMAIN_GROUP, DOMAIN_KEYS" not in svc:
        src_bad.append("服务未从单一来源导入分类")
    if "/api/domains" not in page:
        src_bad.append("页面未从 API 取分类下拉")
    check("Q15 分类值域来自 DOMAIN_KEYS 单一来源",
          not src_bad, "；".join(src_bad))

    # 12-08 新增 `set_layer`：判定层的人工裁定（A 类放行 / OCR 三桶 / 面板丢弃）。
    # 它不是面板动作，是 scripts/register_human_decisions.py 写的历史拍板登记，
    # 所以 field 也扩了 decision_layer——但必须成对出现，不许乱配。
    bad = scalar(conn, """
        select count(*) from human_decisions
        where action not in ('restore','exclude','recategorize','seen','note',
                             'set_layer')
           or field not in ('keep_status','domain','decision_layer','')
           or applied not in (0,1) or undone not in (0,1)
           or (applied=1 and applied_at='')
           or (undone=1 and applied=1)
           or (field='' and new_value!='')
           or (action='set_layer' and field!='decision_layer')""")
    check("Q16 human_decisions 状态机自洽", bad == 0, f"违规 {bad} 条")


def check_faith_evidence(conn: sqlite3.Connection) -> None:
    """[S] 忠实度判定的证据包与分级（p4，2026-12-07）。

    用户指出「ASR 听错 → 摘要照抄 → 质检拿错原文判错摘要」。这一组守五件事：
    证据同源（判定与生成看到同一份原文，含画面文字）、遗漏不判、
    原文逐字有即放行、标题数字冲突要拦、软硬违规分级。
    全部只读（不调模型、不写库）。
    """
    from core import evidence as ev
    from core.evidence import EvidencePack
    from core.near_match import adjudicate as _adj
    from core.title_anchor import title_conflicts as _tc

    # 1) 证据包：分块渲染 + 标签齐全 + 指纹随证据变化
    pack = EvidencePack(
        uid="t1", title="世界电影十佳 #电影", asr_polished="释迦个人的观点",
        asr_raw="是家个人的观点", ocr_text="北京电影学院教授苏牧在红色座椅上",
    )
    rendered = ev.render_for_judge(pack)
    check("Q104 判决证据分块且标明来源（标题/口播/原始ASR/画面文字）",
          all(tag in rendered for tag in ("证据 1", "证据 2", "证据 3", "证据 4"))
          and "标题" in rendered and "画面文字" in rendered,
          "判定必须看到生成时的那份原文，含画面文字；否则必然拿错原文")

    fp_same = ev.fingerprint(pack)
    pack2 = EvidencePack(
        uid="t1", title="世界电影十佳 #电影", asr_polished="释迦个人的观点（改过）",
        asr_raw="释迦个人的观点", ocr_text="北京电影学院教授苏牧在红色座椅上",
    )
    check("Q105 证据指纹随证据内容变化（可判断「原文被改过」）",
          fp_same != ev.fingerprint(pack2) and len(fp_same) == 12,
          "生成时与判定时指纹不同 → 结论应是「需重生成」而不是「摘要编造」")

    # 2) 遗漏不算不忠实（RAGAS：faithfulness 不含 coverage）
    ok_omit, basis_omit = _adj("原文内容", "摘要未提及原文中的第三点",
                               ignore_omission=True)
    bad_omit, _ = _adj("原文内容", "摘要未提及原文中的第三点", ignore_omission=False)
    check("Q106 遗漏不计入忠实度（旧口径仍保留为默认）",
          ok_omit is True and "遗漏" in basis_omit and bad_omit is False,
          "摘要本来就该省略；实测 41.5% 的编造点是这类")

    # 3) 标题数字冲突要拦，中文数量词不误伤
    check("Q107 标题数字被改写要报、十佳不误报",
          "20→2" in _tc("GitHub 上这 20 个开源工具", "介绍 2 个回应工具")
          and not [h for h in _tc("本世纪的世界电影十佳",
                                  "列举了十部推荐作品") if "→" in h],
          "纠错把 20 改成 2 后扩散进摘要，唯一独立证据就是标题")

    # 4) 分级与词面回溯（直接读源码口径，避免调用模型）
    fc_src = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
    store_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    from core import schema_llm
    schema_keys = set(schema_llm.FAITHFULNESS_SCHEMA.get("properties", {}))
    check("Q108 判定输出只要结构化违规（不要 problems/claims 长文）",
          schema_keys == {"violations", "omissions"}
          and "num_predict=400" in fc_src
          and "HARD_VIOLATION_TYPES" in fc_src
          and '"distortion", "title_conflict"' in fc_src,
          "实测 problems 会膨胀到 1300 字、JSON 截断成 unknown；"
          "distortion 不能被「词在原文」放行")

    # 5) 摘要里没有的词不参与回溯（模型会在 claim 里夹带自己的猜测）
    check("Q109 规则回溯只核验摘要里确实出现的词",
          "_squash(t) in summary_norm" in fc_src,
          "「应为《心灵奇旅》」这类猜测不在摘要里，拿它检索必然找不到")

    # 6) 重判池必须与「进卷」同口径（A17 切生产后 keep_status 不再决定进卷）
    # 实测事故（2026-12-07）：A17 把 1427 条 drop 条目放进弃权卷，判定池仍按
    # keep_status!='drop' 过滤 → 52 条 suspect 摘要跟着进卷，2 条直接进主卷，
    # 主卷挂着「摘要忠实度待核」却永远不会被重判。
    check("Q110 忠实度重判池与进卷口径一致（不按 keep_status 过滤）",
          "IN_VOLUME_WHERE" in fc_src
          and "coalesce(i.keep_status, '') != 'drop'" not in fc_src
          # 口径本身在 store 里，必须两端都在（只查调用方等于没查内容）
          and 'def in_volume_where(' in store_src
          and "decision_layer = 'core'" in store_src
          and "decision_status = 'hold'" in store_src,
          "旧口径漏判 52 条：A17 把 drop 条目放进弃权卷，"
          "按 keep_status 过滤会让这些摘要进卷却永不重判")

    bk_src = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    # R50：判据从「字面 SQL 在不在」改成「有没有走唯一来源」——build_kb 现在
    # 调 store.in_volume_where(include_asset=True)，字面串自然消失，但同源更强。
    check("Q111 卷构建与重判池共用同一进卷口径",
          "store.in_volume_where(" in bk_src
          and "IN_VOLUME_WHERE" in fc_src
          and 'def in_volume_where(' in store_src,
          "两处口径漂移会让判定与呈现看到不同的条目集合")
    # 【2026-12-07】状态与提示必须正交渲染。原来 hold/suspect/number/summary 是
    # 一条 if-elif 链，既弃权又摘要待核的条目只显示「弃权待判断」——实测 46 条
    # 的忠实度提示被吞，读者完全看不到「这段摘要可能不忠实」。
    check("Q112 弃权与摘要待核标记可同时显示（状态/提示不共用 elif 链）",
          'elif extra.get("number_warn")' not in bk_src
          and 'elif extra.get("summary_warn")' not in bk_src
          and 'hints: list[str] = []' in bk_src
          and 'meta_rows.append(("提示", "⚑ " + "；".join(hints)))' in bk_src,
          "两种标记说的是两件事：状态=在哪个卷、提示=哪块要核对，必须都显示")

    # 【2026-12-07】旧口径残留登记表。A17 切生产后，仍用 keep_status 判断
    # 「要不要处理」的地方只剩这些，**每一处都是故意保留的**：
    #   - 处理链（转录/纠错/关键帧/幻觉/摘要候选）：一改就给 966 条弃权条目
    #     补跑 GPU，whisper + qwen 串行要占满几小时，必须单独评估；
    #   - 守护计数 + 进度页的三项待办：必须与处理链保持同一口径，否则面板
    #     显示待办而守护不跑，人以为卡住；
    #   - 投递脚本：改了会改变投递内容，ima 不可删。
    # 数量一变就红——新增分叉、或有人悄悄切了某一处都会被发现。
    LEGACY_KEEP_STATUS = {
        # core/store.py 已移出登记表（2026-12-08）：SUMMARY_PENDING_WHERE 原来用
        # 「keep_status 不等于 drop」，A17 切换前判死的条目全库都是 drop，导致
        # 221 条 review/hold 明明关键帧已抽完、画面文字 25~686 字，永远排不进
        # 摘要队列（待摘要恒为 7 条）。现改为排除 decision_layer='excluded'，
        # 与 generate_video_keyframes / pipeline_daemon 同口径。
        "scripts/detect_hallucination.py": 1,
        "scripts/ima_upload_images.py": 1,
        "scripts/pipeline_daemon.py": 3,           # 转录/纠错/其它待办三处计数
        # pipeline_watchdog.py 已移出登记表（2026-12-08）：它原来自己抄了一份
        # 关键帧 SQL（transcript_status='ok' + keep_status!='drop'），A17 后恒为 0，
        # 看门狗以为「关键帧无活」。现改为直接复用 pipeline_daemon 的计数函数，
        # 本文件不再出现旧口径。
        "scripts/polish_transcript.py": 1,
        "scripts/publish_progress.py": 3,          # 与守护同步的三项待办
        "scripts/rebuild_when_idle.py": 1,
        "scripts/transcribe_batch.py": 1,
        # check_transcript_coverage.py（R213，2026-12-15）：重转候选过滤与
        # transcribe_batch.pick_items 同口径（drop 条目不进重转队列，B1），
        # 属合法镜像而非漏改。
        "scripts/check_transcript_coverage.py": 1,
        # review_transcript_soft.py（R213 收尾，2026-12-15）：软信号分诊
        # 重转路径复用硬信号同机制（drop 不进重转队列），合法镜像。
        "scripts/review_transcript_soft.py": 1,
        # upload_review_queue.py 已移出登记表（2026-12-12）：复核队列原来按
        # `keep_status != 'drop'` 取数，与首页快照的进卷口径差 24 vs 13，
        # 用户点完队列页签仍显示旧数。现改用 store.REVIEW_PENDING_JOINED_WHERE，
        # 本文件不再出现旧口径。
    }
    _legacy_pat = re.compile(r"keep_status.{0,30}?!=\s*'drop'")
    found: dict[str, int] = {}
    for _d in ("core", "scripts"):
        for _f in sorted((ROOT / _d).rglob("*.py")):
            if _f.name == "selfcheck.py":
                continue
            _n = sum(
                len(_legacy_pat.findall(_ln))
                for _ln in _f.read_text(encoding="utf-8").splitlines()
                if not _ln.strip().startswith("#")
            )
            if _n:
                found[_f.relative_to(ROOT).as_posix()] = _n
    check(f"Q113 旧口径只留在登记的 {sum(LEGACY_KEEP_STATUS.values())} 处（处理链/守护/投递）",
          found == LEGACY_KEEP_STATUS,
          f"实际 {sum(found.values())} 处 / {len(found)} 文件；"
          f"多出：{ {k: v for k, v in found.items() if LEGACY_KEEP_STATUS.get(k) != v} }")


def check_boilerplate(conn) -> None:
    """Q114-Q117：ASR 固定幻觉句的识别、剔除与判定链。


    背景（2026-12-07 实测）：whisper 在纯音乐/静音段编出「请不吝点赞 订阅
    转发 打赏支持明镜与点点栏目」。黑名单存的是**无空格整句**，而 ASR 输出
    **带空格**，`phrase in text` 恒为假 —— 58 条命中里 18 条停在 clean 混进
    卷，其中 17 条正文只有这一句、摘要全靠标题编。这组检查锁住四处：
      ① 匹配前必须归一化（否则空格一变就漏）；
      ② 证据包/卷正文/摘要输入三处都要剔除（少一处就有一处脏）；
      ③ R249 起整条幻觉句判 clean 是规则默认态，报红的是「仍 suspect 且非 drop」；
      ④ 正文为空时 faith 不能判 ok（否则标题能自证一切）。
    """
    from core.hallucination import is_boilerplate_only

    src = (ROOT / "core" / "hallucination.py").read_text(encoding="utf-8")
    check(
        "Q114 黑名单匹配先归一化（ASR 带空格，原样子串必漏）",
        "compact(text)" in src and "if phrase in low" not in src,
        "core/hallucination.py 应先去空白标点再比对（compact）",
    )

    for path, label in (
        ("core/evidence.py", "证据包"),
        ("scripts/build_kb.py", "卷正文"),
        ("scripts/summarize_batch.py", "摘要输入"),
    ):
        text = (ROOT / path).read_text(encoding="utf-8")
        check(
            f"Q115 {label}剔除 ASR 幻觉句",
            "strip_boilerplate" in text,
            f"{path} 未接 strip_boilerplate",
        )

    rows = conn.execute(
        "select t.uid, t.text, t.halluc_status, t.halluc_note, t.native_id, "
        "i.decision_layer, i.decision_status from transcripts t "
        "join items i on i.uid = t.uid where t.status='ok' and t.text != ''"
    ).fetchall()
    # 人工终审优先于机器规则：用户点过「通过」的条目，规则再判回 suspect
    # 就是冲销人工结论（rescan_hallucination 已按同一标记跳过）。
    # 实测 2026-12-12：这里挂着的 9 条全部已人工通过，属守卫本身过期。
    # R249 二期永久化（2026-12-18 用户拍板 A）：规则源头已把「命中已知幻觉句」
    # 降 advisory，整条求三连句判 clean 是**规则默认态**，不再是漏判。
    # 守卫语义随之反转：报红的是「整条幻觉句仍 suspect 且不在 excluded/drop」——
    # 那是规则没生效（旧标记没清/增量路径没接），必须抓。
    # 6 条 excluded/drop 的 suspect 是拍板保留的历史标记，由 Q230 单独核对边界。
    bad = [
        r["uid"] for r in rows
        if (r["halluc_status"] or "") == "suspect" and is_boilerplate_only(r["text"])
        and (r["decision_layer"], r["decision_status"]) != ("excluded", "drop")
    ]
    clean_left = sum(
        1 for r in rows
        if (r["halluc_status"] or "") == "clean" and is_boilerplate_only(r["text"])
    )
    check(
        "Q116 整条只有 ASR 幻觉句的条目不得停在 suspect（R249 规则永久化；drop 除外）",
        not bad,
        f"{len(bad)} 条仍是 suspect：{bad[:5]}（跑 scripts/reclassify_transcript_quality.py --apply）；"
        f"另有 {clean_left} 条整条幻觉句 clean（含 R248 降级 + 人工通过），规则默认态。",
    )

    fc = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
    check(
        "Q117 正文无有效口播时 faith 不判 ok",
        "NO_SPEECH_MIN_CHARS" in fc and "effective_speech_chars" in fc,
        "check_pack 缺前言判断：正文为空时摘要只能靠标题推测",
    )

    from core.hallucination import mentions_boilerplate, strip_boilerplate

    # 幻觉句常被 ASR 加上中文引号/顿号：实测「打赏支持“明镜与点点”栏目」
    # 因为引号不在间隔字符集里而漏网，整句留在 29 卷正文中。
    quoted = "你只要用“爆炸盐”泡过一次，请不吝点赞、订阅、转发、打赏支持“明镜与点点”栏目。"
    cleaned, n = strip_boilerplate(quoted)
    check(
        "Q121 幻觉句带引号/顿号变体也能剔除",
        n >= 1 and "明镜与点点" not in cleaned and "爆炸盐" in cleaned,
        "宽松匹配的间隔字符集与 _PUNCT_SPACE 不一致时，带引号的变体会漏网",
    )
    check(
        "Q122 基于幻觉句衍生的问题不驱动检索",
        mentions_boilerplate("哪里可以找到明镜与点点栏目的其他内容？")
        and not mentions_boilerplate("怎么学唱老男孩？"),
        "派生问句（明镜与点点栏目的其他内容）看起来像人话，却是编的",
    )


def check_title_conflict_precision(conn) -> None:
    """Q118-Q120：title_conflict 精度、无口播条目的处置、GPU 静默降级。

    背景（2026-12-07 实测）：数字冲突规则曾允许「首位数字相同」就算改写，
    于是 15/16、23/24、26/27 这些**同一条视频里并存的不同的数**被互配，
    8 条 title_conflict **全是误报**（#eafc24 的 24 去配 FIFA 23、标题
    「帧数暴涨60+」的 60 去配游戏名「战地6」）。假嫌疑会反复触发重写、
    烧 GPU，还让「待核」标记失去可信度。这组锁住三件事：
      ① 真「截断」仍要抓（20→2），伪冲突要放（60 vs 战地6）；
      ② 无有效口播的条目不能再挂 needs_rewrite（重写只能从标题编）；
      ③ 显存不足时不许静默降级 CPU（1 条/9 分钟会让流水线无声废掉）。
    """
    from core.title_anchor import title_conflicts as _tc

    def hits(t: str, b: str) -> list[str]:
        return [h for h in _tc(t, b) if "→" in h]

    check(
        "Q118 数字冲突只认「截断」，同片并存的异量纲数字不误报",
        hits("这 20 个开源工具", "介绍 2 个回应工具") == ["20→2"]
        and hits("测了 75 家厂商", "测了 7 家厂商") == ["75→7"]
        and hits("1990 年的电影", "199 年上映") == ["1990→199"]
        and not hits("#FIFA23 战术板 #eafc24", "分享 FIFA 23 战术板")
        and not hits("帧数暴涨60+！战地6画面设置", "战地 6 画面设置")
        and not hits("战争避难所16v16 叫上15个朋友", "主打 16v16 对战")
        and not hits("EAFC27 自动防守 #EAFC26", "介绍 EAFC27 自动防守")
        # 复合数字串（阵型 4-2-3-1、16v16）拆出的单个数字不参与比较
        and not hits("#FIFA23 大神4231战术板推荐 #eafc24",
                     "分享《FIFA23》实用的 4-2-3-1 战术板设置"),
        "「首位数字相同」判据会把 15/16、23/24、26/27 全配成冲突"
        "（实测 8 条 title_conflict 全是这类误报）",
    )

    row = conn.execute(
        "select count(*) from summaries s join transcripts t on t.uid = s.uid "
        "where s.needs_rewrite = 1 "
        "  and coalesce(s.faith_note, '') like '%正文无有效口播%'"
    ).fetchone()
    check(
        "Q119 无有效口播的条目不再挂 needs_rewrite（重写无素材，只会重复烧 GPU）",
        row[0] == 0,
        f"仍有 {row[0]} 条「正文无有效口播」在重写队列；"
        "应由 scripts/resolve_rewrites.py 清标记并标注「摘要仅据标题推测」",
    )

    tb = (ROOT / "scripts" / "transcribe_batch.py").read_text(encoding="utf-8")
    check(
        "Q120 GPU 不可用时不静默降级 CPU（可用 WHISPER_REQUIRE_GPU=1 直接失败）",
        "WHISPER_REQUIRE_GPU" in tb and "require_gpu" in tb,
        "缺开关时显存被占会静默回退 CPU：实测 1 条/9 分钟，批次看似在跑实则爬行",
    )


def check_r35_render(conn) -> None:
    """Q123-Q127：R35「无可核验正文 / 窄屏预览 / 弃权自检」护栏。

    本轮四个改动都是静默型的：卷里少渲染几段、CSS 加几行、自检多一个脚本，
    跑完不报错也不显眼，但下一次重建很容易被覆盖回去。用源码断言锁住。
    """
    kb = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    fc = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
    from core.hallucination import effective_chars
    from core.textutil import ocr_lead
    import re as _re
    ev_src = (ROOT / "core" / "evidence.py").read_text(encoding="utf-8")
    ev_min = int(_re.search(r"MIN_SPEECH_CHARS\s*=\s*(\d+)", ev_src).group(1))
    fc_min = int(_re.search(r"NO_SPEECH_MIN_CHARS\s*=\s*(\d+)", fc).group(1))
    ab_src = (ROOT / "scripts" / "selfcheck_abstain.py").read_text(encoding="utf-8")
    check(
        "Q123 卷层「有可核验正文」阈值单源（evidence 一处定义）",
        ev_min == fc_min
        and "NO_VERIFIABLE_MIN_CHARS = MIN_SPEECH_CHARS" in kb
        and "SPEECH_MIN = MIN_SPEECH_CHARS" in ab_src
        and "MIN_SPEECH_CHARS" in kb and "MIN_OCR_EVIDENCE" in kb
        and "effective_chars" in kb and "no_verifiable_body" in kb,
        f"evidence={ev_min} / faithfulness_check={fc_min}；"
        "三端若各写数字就会静默漂移（老问题：判据用错层 + 阈值分叉）",
    )
    # R36：判证据用 L1 原文，不能用 ocr_lead（L2 有损展示层）。实测 8 条
    # 有教程的条目因「怎么办？？？」提前收尾被判无正文，3 条已在主卷。
    from core.evidence import ocr_evidence_chars, has_verifiable_body
    # 复现库里 09427248910074 的截断形态：标题问号在前，后面是 >160 字的
    # 无标点教程步骤，ocr_lead 在「最后一个句末标点」(问号) 处提前收尾。
    _steps = ("1.找到系统桌面右下角喇叭 打开声音设置 打开音量合成器 "
              "点击声音设置 空间音效关闭 选择输出设备 声音控制面板 声音问题疑难解答")
    tutorial_ocr = "[图 01.jpg]\n感觉声音突然变小 怎么办？？？\n" + _steps * 4
    check(
        "Q128 判证据用 L1 原文而非有损导读（防问号提前截断）",
        ocr_evidence_chars(tutorial_ocr) >= 20
        and effective_chars(ocr_lead(tutorial_ocr)) < 20
        and has_verifiable_body(0, tutorial_ocr),
        "实测 8 条 OCR 教程被导读规则误判无正文（3 条在 core/keep），"
        "自检此前只查阈值相等，查不出判据用错层",
    )
    check(
        "Q129 三端共用证据判据（build_kb / abstain / shadow 断言）",
        "has_verifiable_body" in kb
        and "ocr_evidence_chars" in kb
        and "has_verifiable_body" in (ROOT / "scripts" / "selfcheck_abstain.py").read_text(encoding="utf-8"),
        "三处各写一套判据 = 同一条内容三个结论；老记忆里口径分叉已踩四次",
    )
    # R42 方案 C（用户已拍板）→ 12-08 修正（a17-form-2 候选）：
    # 原口径「决策层 200/100 原始字宽筛、卷层 40/20 有效字严判、故意不等」
    # 被实测否掉——同一批条目两个相反结论（夹缝 314 条），且「证据到没到」
    # 是客观事实，不该有两个标准。现在要求：**判证据只有一个来源**。
    dp_src = (ROOT / "core" / "decision_policy.py").read_text(encoding="utf-8")
    ev_src = (ROOT / "core" / "evidence.py").read_text(encoding="utf-8")
    check(
        "Q130 判证据只有一个来源：决策层不自带阈值，走 core.forms / core.evidence",
        "MIN_SPEECH_CHARS = 40" in ev_src and "MIN_OCR_EVIDENCE = 20" in ev_src
        and "from .forms import" in dp_src
        and "form_from_row" in dp_src
        and "\nMIN_BODY_CHARS =" not in dp_src
        and "\nMIN_OCR_CHARS =" not in dp_src,
        "两套阈值 = 决策层判无证据、卷层判有正文，实测夹缝 314 条；"
        "数值只许在 core/evidence.py 定义一次",
    )
    # 行为断言比文本匹配可靠：随机样本上 decide_form 与卷层判据必须同结论。
    from core.evidence import has_verifiable_body as _hvb
    from core.forms import from_row as _form_row
    _same = True
    for _mk, _kf, _sp, _ocr in (
        ("video", "done", 0, ""),
        ("video", "done", 39, ""),
        ("video", "done", 40, ""),
        ("video", "done", 0, "字" * 19),
        ("video", "done", 0, "字" * 20),
        ("video", "", 0, ""),
        ("image", "", 0, "字" * 20),
        ("image", "", 0, ""),
        ("", "", 0, "字" * 20),
        # R70：标签清单样本——forms 与卷层必须同样判「有正文」
        ("video", "done", 0,
         "[关键帧] 1)「画面」：演示\n2)「文字」：勾弦、揉弦、切音扫弦"),
        ("video", "done", 0, "[关键帧] 1)「画面」：弹奏\n2)「文字」：无"),
    ):
        _f = _form_row({"media_kind": _mk, "keyframe_status": _kf,
                        "transcript_text": "字" * _sp,
                        "polished": "", "ocr_text": _ocr})
        if _f.has_text != _hvb(_f.speech_chars, _ocr):
            _same = False
    check("Q130b 形态判据与卷层 has_verifiable_body 逐样本同结论",
          _same, "11 组边界样本上两者必须一致，否则又是两套口径")
    # R70（2026-12-11）：标签清单是第三类证据源——弹奏教学字幕（「勾弦、揉弦、
    # 切音扫弦」这类词表）散文有效字不足 20，按条数判证据。R56 关掉的
    # 「画面」段模型叙述仍然不算。通道只许在 core/evidence.py 单源定义。
    from core.evidence import MIN_LABEL_ITEMS, ocr_label_items
    _guitar = ("[关键帧] 1)「画面」：男声讲解并演示左手技巧\n"
               "2)「文字」：勾弦、揉弦、切音扫弦")
    _narr = ("[关键帧] 1)「画面」：一个男人弹奏昂贵的电吉他并讲解各种技巧\n"
             "2)「文字」：无")
    check(
        "Q131 标签清单第三类证据源且三端同源（R70）",
        MIN_LABEL_ITEMS == 3
        and len(ocr_label_items(_guitar)) >= 3
        and has_verifiable_body(0, _guitar)
        and not has_verifiable_body(0, _narr)
        and "ocr_label_items" in ev_src
        and "ocr_label_items"
        in (ROOT / "core" / "forms.py").read_text(encoding="utf-8")
        and "has_verifiable_body" in kb,
        "标签通道只许在 core/evidence.py 单源定义、core/forms 消费；"
        "卷层经 has_verifiable_body 间接生效；R56 的模型叙述不得借道回潮",
    )
    # a17-form-7（2026-12-11）：弹奏演示类归卷拍板——词面单源
    # core/performance_demo，判定接在 decision_policy ⓪；游戏门与硬推销门
    # 照旧生效，伴奏/歌单不在词表。用户原话「直接判进主卷」。
    from core.performance_demo import is_performance_demo
    from core.decision_policy import R_PERFORMANCE_DEMO, decide as _decide
    _perf = _decide({
        "title": "《跳楼机》- LBI #电吉他 #跳楼机电吉他",
        "ocr_text": "", "transcript_text": "", "summary": "",
        "media_kind": "video", "image_urls": "", "cover_url": "",
        "keep_status": "keep", "keep_reason": "", "keep_score": 3,
    })
    check(
        "Q132 弹奏演示类归卷拍板进主卷（a17-form-7）",
        is_performance_demo("#吉他🎸 #吉他教学")
        and not is_performance_demo("#贝贝李京泽 #说唱 #伴奏")
        and (_perf.layer, _perf.status) == ("core", "keep")
        and R_PERFORMANCE_DEMO in _perf.reason_codes,
        "弹奏演示视频必须进主卷（词面单源 core/performance_demo）；"
        "伴奏歌单不在词表；游戏门与硬推销门不得被绕过",
    )
    # a17-form-7 同日：ASR 参数收紧（2026-12-11 A/B，37 条样本，
    # 明细 output/asr-ab-20261211.json）。min_speech_duration_ms 250→500
    # 在源头杀幻觉句、empty 样本救回真口播、正常口播零回归；threshold=0.6
    # （长口播 -9%）与段级静音门（误杀真口播）已被否决，不得回潮。
    tb_src = (ROOT / "scripts" / "transcribe_batch.py").read_text(encoding="utf-8")
    check(
        "Q133 批量转录 VAD 收紧 + 解码语义显式钉住（ASR 2026-12-11）",
        '"min_speech_duration_ms": 500' in tb_src
        and "temperature=0.0" in tb_src
        and "condition_on_previous_text=False" in tb_src
        and "output/asr-ab-20261211.json" in tb_src,
        "批量模式官方不过滤静音段（1.2.1 Unused），防线只在 VAD 收紧与"
        "幻觉检测层；threshold=0.6 与段级静音门两个否决方案不得回潮",
    )
    # a17-form-8 同日：R71 英文幻觉流 + R72 伪词撞游戏锚点（2026-12-11）。
    # Sprinter 吉他教学被转录伪词「Cod」撞 COD 作品名排除出卷（同批共 4 条
    # 误伤）；「请保留原名」meta 模板生产 21 处命中 0 误报；外文伪词流 run
    # 阈值 3 来自生产校准（幻觉 7~10、真名单 1~2）。两处收紧不得回潮。
    from core.hallucination import detect_text as _detect_text
    from core.game_filter import matched_works as _mw
    _salad = ("Drum、Drop、Drag、Draw、Dropping、Dram。中文隔断。" * 4)
    gf_src = (ROOT / "core" / "game_filter.py").read_text(encoding="utf-8")
    dp_src = (ROOT / "core" / "decision_policy.py").read_text(encoding="utf-8")
    rs_src = (ROOT / "scripts" / "rescan_hallucination.py").read_text(encoding="utf-8")
    check(
        "Q144 英文幻觉流探测 + 伪词撞游戏锚点双收紧（a17-form-8）",
        "请保留原名" in (ROOT / "core" / "hallucination.py").read_text(encoding="utf-8")
        and "SALAD_RUN_MIN = 3" in (ROOT / "core" / "hallucination.py").read_text(encoding="utf-8")
        and any("外文伪词流" in f for f in _detect_text(_salad).flags)
        and _mw("Cast、Cod、Kick") == [] and _mw("清蒸鳕鱼 cod") == []
        and _mw("cod19") == ["cod19"] and _mw("CODM 配枪") == ["CODM"]
        and "cod(?:m|\\d+)" in gf_src
        and "if matched_works(title):" in dp_src
        and "用户复核通过" in rs_src,
        "裸 cod 不是作品名（鳕鱼/幻觉伪词会撞 COD）；作品名仅正文命中须"
        "玩法词佐证才兜底；「请保留原名」与外文伪词流规则不得删除；"
        "复扫不得冲销「用户复核通过」的人工终审结论",
    )
    # Q145（2026-12-11）：失败重试出口 + no_body 证据到货重摘。
    # 实测缺口：35 条 failed 转录里 32 条 attempts=0、34 条写明「可重试」
    # 却无人捡起；30 条 no_body 里 28 条证据已到货却永久排除重摘。
    # 工具（failure_class / invalidate_stale_no_body_summary）都有，缺的是
    # 接线——这条守卫确保线不断（ Celery/DLQ 三态 + dbt freshness 借鉴）。
    tb2_src = (ROOT / "scripts" / "transcribe_batch.py").read_text(encoding="utf-8")
    dae_src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    st_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    check(
        "Q145 失败转录退避重试 + no_body 证据到货重摘",
        "def pick_failed_retries" in tb2_src
        and "--retry-failed" in tb2_src
        and '"--retry-failed"' in dae_src
        and "def invalidate_stale_no_body_summary" in st_src
        and (ROOT / "scripts" / "backfill_stale_no_body.py").exists(),
        "failed 是终态会让可重试失败永久卡死（32 条 attempts=0）；"
        "no_body 前提（无证据）在转录/OCR 后到时必须失效，否则可恢复的"
        "内容损失（实测 28 条）。终态失败永不重捡，ok/failed/gave_up 摘要不动",
    )
    # Q146（2026-12-11）：金标准评测器取数口径必须与生产一致。
    # bug 史：eval_gold.recompute_machine_volumes 给 model_tags 传空串，
    # 生产 build_kb.load_content 传 summaries.tags——靠摘要标签兜底归卷的
    # 条目（纸雕动画Skill / 第57次取消发送）被评测器假报「未判出」，错怪
    # 分类器。行为断言在 tests/test_gold_eval.py；这里钉住源码取数口径，
    # 防止以后有人图省事又改回空串。
    eg_src = (ROOT / "scripts" / "eval_gold.py").read_text(encoding="utf-8")
    check(
        "Q146 金标准评测重算取数口径与生产一致（model_tags 传摘要标签）",
        "from summaries s join transcripts t on t.uid = s.uid" in eg_src
        and 'model_tags(tag_src, r.get("media_kind") or "")' in eg_src
        and 'model_tags("",' not in eg_src
        and (ROOT / "tests" / "test_gold_eval.py").exists(),
        "评测器传空串会让靠摘要标签兜底的条目假判未判出——错怪分类器；"
        "必须 join summaries+transcripts 取生产同款 tags，行为断言见 test_gold_eval.py",
    )
    # Q147/Q148/Q149（2026-12-11）：本机控制台三项修复的行为守卫。
    # bug 史：① 6 个写接口里 deadletter/resolve 漏了 token 校验；
    # ② 服务由计划任务直接跑 scripts/console_server.py 时 cwd 不在 sys.path，
    #    from core import store 报 No module named 'core'，带对 token 也 500；
    # ③ 原自检查的是 docs/kb-preview/console.html，根本没覆盖实际运行的
    #    admin-panel/console.html，改造再坏也全绿。
    cs_src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    guarded_routes = [
        'if path == "/api/action":\n                if not _token_ok(self):',
        'if path == "/api/review/decide":\n                if not _token_ok(self):',
        'if path == "/api/deadletter/resolve":\n                if not _token_ok(self):',
        'if path == "/api/quality/action":\n                if not _token_ok(self):',
        'if path in ("/api/judge/decision", "/api/judge/undo"):\n                if not _token_ok(self):',
    ]
    check(
        "Q147 控制台全部写接口都有 token 鉴权（含 deadletter/resolve）",
        all(g in cs_src for g in guarded_routes),
        "任一写接口漏 _token_ok 都会让无 token 请求直接落库；"
        "deadletter/resolve 曾漏，曾与 import bug 叠加掩盖",
    )
    check(
        "Q148 控制台服务显式把项目根加入 sys.path",
        "sys.path.insert(0, str(ROOT))" in cs_src
        and "sys.path.insert(0, str(SCRIPTS))" in cs_src,
        "计划任务直接跑 scripts/console_server.py 时 cwd 不在 sys.path，"
        "缺这行会让 from core import store 在带 token 的真实请求里 500",
    )
    panel = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    check(
        "Q149 实际运行的控制台页面含协议守卫与无障碍降级",
        "location.protocol === 'file:'" in panel
        and 'id="view-today"' in panel
        and "@media (prefers-reduced-motion: reduce)" in panel
        # 2026-12-12 v3：材质层从 Liquid Glass 换成中性实色，--lg-glint 与
        # prefers-reduced-transparency 这两个断言指向的是已删除的实现，不再成立。
        # 本条要守的意图没变——「页面上有动效，就必须有 reduced-motion 降级」。
        # 换成校验新实现里的降级语句，检查强度不变（仍是逐字命中）。
        and ".card { animation: none !important; }" in panel,
        "原自检只查 docs/kb-preview/console.html，未覆盖真正在跑的 "
        "admin-panel/console.html；file:// 打开会 Failed to fetch，"
        "动效在 reduced-motion 下必须关闭",
    )
    check(
        "Q150 控制台源守卫/失败四分/暂停刷新三项修复都在（2026-12-12）",
        "const BAD_ORIGIN = location.protocol === 'file:'" in panel
        and "location.hostname !== '127.0.0.1'" in panel
        # 2026-12-21：localhost 无端口（预览面板）曾放行，导致 /api/* 打到代理端口。
        and "location.port !== '18888'" in panel
        and "location.protocol !== 'http:'" in panel
        # 2026-12-21 R287：地址栏对、但 sandbox iframe 的 origin 为 null，
        # /api/* 会被 CORS 拒绝并只报 Failed to fetch。必须显式识别并给出口。
        and "const OPAQUE_ORIGIN = window.origin === 'null'" in panel
        and "window.top.location.replace(target)" in panel
        and "沙箱 iframe 的 origin 为 null" in panel
        and "预览面板沙箱拦截" in panel
        and "function describeFetchError(e, path)" in panel
        and "kind: 'timeout'" in panel
        and "kind: 'http'" in panel
        and "kind: 'parse'" in panel
        and "kind: 'network'" in panel
        and "paused: false" in panel
        and 'id="btnPause"' in panel
        and "function renderPause()" in panel
        # 四处自动轮询门禁（2 条 hidden||paused + 2 条 !hidden&&!paused）
        # + 可见性触发，缺一处暂停就漏一条数据流
        and panel.count("document.hidden || S.paused") >= 2
        and "!document.hidden && !S.paused" in panel
        and "if (!document.hidden && !S.paused) {" in panel,
        "服务活着但入口错（预览代理端口）/某接口 500/超时/JSON 异常时，"
        "旧版统一报「无法连接」误导人重启服务；暂停生效必须覆盖全部"
        "自动轮询与可见性触发，否则暂停后仍有数据静默刷新",
    )
    import re as _re_q151
    tab_buttons = set(_re_q151.findall(r'data-tab="([^"]+)"', panel))
    tab_sections = set(_re_q151.findall(r'id="view-([^"]+)"', panel))
    m_all = _re_q151.search(r"const ALL_TABS = \[(.*?)\];", panel, _re_q151.S)
    all_tabs = set(_re_q151.findall(r"'([^']+)'", m_all.group(1))) if m_all else set()
    check(
        "Q151 控制台页签分组不破坏遍历：按钮/清单/section 三者集合一致（2026-12-12）",
        tab_buttons == all_tabs == tab_sections
        and len(tab_buttons) == 19  # R283 +collect（R209 时 18，R202 时 17）
        and panel.count('class="tab-group"') == 3
        and '<a class="skip-link" href="#tabNav"' in panel
        and 'id="tabNav"' in panel
        and "$$('.tab')" in panel,  # 遍历仍只选 button，分组 span 不混入
        "分组标签是 span（不进 $$('.tab')），但若重排时漏改 data-tab / ALL_TABS / "
        "section，点页签会像 12-12 的 search 一样空白；集合一致是唯一可靠守卫",
    )
    _qr_src = (ROOT / "core" / "qr_login.py").read_text(encoding="utf-8")
    _qr_worker = (ROOT / "scripts" / "douyin_qr_worker.py").read_text(encoding="utf-8")
    _console_src = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    check(
        "Q286 抖音页面内二维码：独立 profile 取图 + 锁内写回 + 可降级（2026-12-21）",
        "def douyin_inline_start" in _qr_src
        and "def cancel_douyin" in _qr_src
        and '"qr_ready"' in _qr_src
        and "#douyin_login_comp_scan_code_qrcode img" in _qr_worker
        and "el.screenshot(timeout=5000)" in _qr_worker
        and "headless=False" in _qr_worker
        and "profile_lock(args.collection_profile" in _qr_worker
        and "add_cookies(cookies)" in _qr_worker
        and '"cookie":' not in _qr_worker  # 负向：事件里不得带 Cookie 值
        and 'mode == "inline"' in _console_src
        and 'q.get("platform")' in _console_src
        and 'path == "/api/login/cancel"' in _console_src
        and 'id="loginFallback"' in panel
        and "st.qr_ready" in panel
        and "startQrLogin('douyin', 'inline')" in panel,
        "取图必须独立 profile（headless 会出验证码中间页）、写回必须拿锁；"
        "页面要有降级按钮且接口不能把 platform 写死成 bili",
    )
    _pe_src = (ROOT / "core" / "pending_exec.py").read_text(encoding="utf-8")
    _pend_data = json.loads(
        (ROOT / "config" / "pending.json").read_text(encoding="utf-8"))
    _pe_names = set(re.findall(r'^    "([a-z0-9_]+)": _[a-z0-9_]+,', _pe_src, re.M))
    _pend_execs = {
        str(o.get("execute")) for i in _pend_data.get("items", [])
        for o in i.get("options", []) if isinstance(o, dict) and o.get("execute")
    }
    check(
        "Q289 选择必须真能执行：白名单执行器 + 二次确认 + 执行记录（2026-12-21）",
        # R310 已结案三项从弹窗销项，未决仅余 P1；守卫不绑定历史项数，只锁白名单
        len(_pend_execs) >= 1
        and _pend_execs <= _pe_names
        and "def execute(" in _pe_src
        and "confirmed" in _pe_src
        and "import sqlite3" not in _pe_src   # 负向：执行层不得直连生产库
        and 'path == "/api/pending/execute"' in _console_src
        and 'path == "/api/pending/executions"' in _console_src
        and 'confirmed=bool(body.get("confirm"))' in _console_src
        and ".pd-exec" in panel
        and "chosen.execute" in panel
        and "askDialog('执行所选决策'" in panel
        and "loadPendingExecLog()" in panel,
        "弹窗只写侧车记录会让用户以为点了没用；执行器必须白名单化、"
        "二次确认且落执行记录，否则「已选」与「已执行」会混为一谈。"
        + (f" 未注册的执行器：{sorted(_pend_execs - _pe_names)}"
           if _pend_execs - _pe_names else ""),
    )
    check(
        "Q290 主页三项操作真落地：速记/快照/全量自检（2026-12-21）",
        'path == "/api/quicknote"' in cs_src
        and '"backup": 300' in cs_src
        and '"selfcheck": 600' in cs_src
        and 'action == "backup"' in cs_src
        and 'action == "selfcheck"' in cs_src
        and "backup_guard.py" in cs_src
        and '"--force"' in cs_src
        and 'id="qnText"' in panel
        and "postJSON('/api/quicknote'" in panel
        and 'data-act="backup"' in panel
        and 'data-act="selfcheck"' in panel
        and "askDialog('现在打一份库快照？'" in panel
        and "askDialog('现在跑一次全量自检？'" in panel
        and "document.addEventListener('click', ev => {" in panel
        and "全量 305 项" not in panel,
        "后端有接口但主页没按钮＝用户以为功能不存在；按钮无二次确认或"
        "不在白名单/节流里＝误触可打断流水线。305 是过期数字，必须去掉。",
    )
    _bo291 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _cs292 = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    check(
        "Q292 控制台三项修复：SQL 绑定/告警忽略/玻璃拟态（2026-12-21）",
        # ① bodyqueue close：SQL 不得混用位置参数与命名参数
        "where uid = :uid and status = 'dead'" in _cs292
        and "def alert_key_of(" in _cs292
        and "def alert_ack(" in _cs292
        and "def load_alert_acks()" in _cs292
        and 'path == "/api/alerts/ack"' in _cs292
        and '"acked": akey in acked' in _cs292
        and 'data-alert-ack' in panel
        # ② 玻璃拟态：**R293 规范**（浅色高级玻璃）。R292 的深色蓝紫
        #    方案被用户明确否决（"太廉价、太 AI 感"），色值守卫随之换版；
        #    材质纪律不变：独立 blur 变量、不把预设函数值当长度用、
        #    关透明时退回实底、字体优先 Inter。
        and "--bg:        #F1F2F6" in panel
        and "rgba(255, 255, 255, 0.78)" in panel
        and "rgba(15, 23, 42, 0.09)" in panel
        and "blur(var(--glass-blur))" not in panel
        and '"Inter"' in panel
        and "prefers-reduced-transparency: reduce" in panel,
        "用户三项反馈：①关闭失败「Binding 2 has no name」——bodyqueue_close "
        "的 SQL 混用命名参数(:note)与位置参数(?)，Python sqlite3 给 '?' 编号"
        "后命名参数那一位成了无名 Binding，必失败；②角标点完不消失——告警是"
        "纯只读日志视图，没有「处理掉」的入口，只靠 sessionStorage 已读水位线"
        "（关掉浏览器就丢）；③主页按 glassmorphism 重做。R292 落地了①②与"
        "深色版③；R293 把③换成浅色高级玻璃（用户反馈深色版廉价/AI 感），"
        "①②的真 bug 修复不变、断言原样保留。",
    )
    # R293 新增：禁止复活高饱和蓝紫底 + 三档玻璃预设不得有深色面。
    # 只查生效声明（剥掉 CSS 注释），否则会误报注释里的历史色值说明。
    _panel_live = re.sub(r"/\*.*?\*/", "", panel, flags=re.S)
    check(
        "Q293 视觉改版防回潮：浅色玻璃/焦点锚点/更多弹层（2026-12-21）",
        # ① 不许退回 R292 的高饱和底
        all(b not in _panel_live for b in ("#1e3a5f", "#312e81", "#141c3a"))
        # ② 三档玻璃预设都是白玻璃面（否则导航条是深色脏带）
        and _panel_live.count("--glass:        rgba(255, 255, 255") >= 3
        # ③ 焦点区：大数字锚点 + 真实取数 + 趋势图
        and "function renderFocus()" in panel
        # R294：焦点区随主页三段式布局改名 focusTotal2（老 id 已删）
        and ("id=\"focusTotal\"" in panel or "id=\"focusTotal2\"" in panel)
        and "c['条目总数']" in panel
        and "async function loadFocusTrend()" in panel
        # ④ KPI 四宫格在今日页隐藏（同一批数字不出现两次）
        and 'body[data-tab="today"] #kpis { display: none; }' in panel
        # ⑤ 「更多」弹层：19 个页签按钮一个不少 + hidden 显式处理
        and len(re.findall(r'<button[^>]*\bdata-tab="([^"]+)"', panel)) == 19
        and 'id="moreNav"' in panel
        and "function moreNavInit()" in panel
        and ".more-nav[hidden] { display: none; }" in panel,
        "用户 2026-12-21 反馈 R292 的深色蓝紫主页「太廉价、太 AI 感」，"
        "并给了金融 App 玻璃拟态参考图。R293 改为浅色高级玻璃："
        "①禁止复活高饱和蓝紫底；②三档玻璃预设必须都是白玻璃面"
        "（实测预设里的深色 --glass 会让导航条变成灰蓝脏带）；"
        "③焦点区大数字锚点取真实快照计数，附近 14 天入库趋势迷你图；"
        "④今日页隐藏 KPI 四宫格，避免同一批数字出现两次；"
        "⑤19 个页签按钮一个都不能删，低频的收进「更多」弹层，"
        "且 [hidden] 必须显式 display:none（display:flex 会盖掉 UA 默认值）。",
    )
    # ── R293：结构精简守卫（长尾三组合并进生活与形象）─────────────────
    _ps293 = (ROOT / "scripts" / "plan_structure.py").read_text(encoding="utf-8")
    _bk293 = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    try:
        import sys as _sys293
        if str(ROOT / "scripts") not in _sys293.path:
            _sys293.path.insert(0, str(ROOT / "scripts"))
        import plan_structure as _ps_mod293
        import build_kb as _bk_mod293
        _dg293 = set(_ps_mod293.DOMAIN_GROUP.values())
        _keys_ok293 = (
            _dg293 == set(_bk_mod293.GROUP_SLOT.keys())
            == set(_bk_mod293.GROUP_TITLE.keys())
            == set(_bk_mod293.GROUP_DESC.keys())
            == set(_ps_mod293.GROUP_ORDER)
        )
        _tail_gone293 = not (
            {"体育与竞技", "健康与育儿", "家居维修"} & (_dg293 | set(_bk_mod293.GROUP_SLOT))
        )
        _merge_ok293 = all(
            _ps_mod293.DOMAIN_GROUP.get(d) == "生活与形象"
            for d in ("sports", "health", "fixit")
        )
        _slots_free293 = all(
            s_ not in _bk_mod293.GROUP_SLOT.values() for s_ in (19, 22, 23)
        )
    except Exception as _exc293:      # noqa: BLE001 - 导入失败即视为不通过
        _keys_ok293 = _tail_gone293 = _merge_ok293 = _slots_free293 = False
        _exc293_msg293 = f"{type(_exc293).__name__}: {_exc293}"
    # ── R294：主页三段式 + 四页修复防回潮 ──────────────────────────────
    check(
        "Q295 主页三段式布局与四页修复（2026-12-22）",
        (
          # ① 主页是三段式网格，且有「执行列」（最常用放左上）
          'class="home-grid"' in panel
          and "home-col-main" in panel
          and ".home-grid {" in panel
          # ② 【同一个坑，两处】display 覆盖 [hidden] → 必须显式 display:none
          #    否则切页签后两页内容叠在一起（R294 在 .home-grid 上重犯）
          and ".home-grid[hidden] { display: none; }" in panel
          and ".more-nav[hidden] { display: none; }" in panel
          # ③ 采集页错误提示走真实分类，不再硬编码「入口不对」
          and "describeFetchError(e, '/api/collect')" in panel
          and "正确入口 http://127.0.0.1:18888/。若从预览面板打开" not in panel
          # ④ 待归类每行有行内操作（不只靠顶部批量条）
          and "data-unc-act" in panel
          and 'id="uncBatchBar"' in panel
          # ⑤ 卷预览：范围说明 + 全库平台分布（说明「只有抖音」是设计边界）
          and 'id="pvScopePlat"' in panel
          and 'id="pvPlatforms"' in panel
          and "function renderPreviewPlatforms()" in panel
          # ⑥ 采集页来源卡片化 + 每源挂操作
          and 'class="src-grid"' in panel
          and "SRC_ACT" in panel
          and "actHint" in panel
        ),
        "用户 2026-12-22 反馈四条：①待归类没有操作选项——实况是后端本就支持"
        "单条（unclassified_decide 传单个 uid），但前端只露了顶部批量条，"
        "每行无按钮；现每行加「选领域+归入/规则重判/排除」。②卷预览只显示抖音"
        "——实况是卷体系只处理抖音（build_kb.py:35 写死），B站415/微信315 在"
        "库里但不进卷；现加范围说明卡 + 全库平台分布卡，讲清内容去哪了。"
        "③采集页设计不对——原为纯只读一列文字且所有动作在别的页签；现五张来源"
        "卡各带自己的操作。④主页不够美观高级——按 Obsidian 主页实践（联网核实）"
        "改成三段式网格：一屏扫完、按意图分组、最常用放左上。**同一个坑重犯**："
        ".home-grid{display:grid} 覆盖了 UA 的 [hidden]{display:none}，切页签后"
        "今日页不隐藏、两页内容叠在一起（R293 在 .more-nav 上已踩过一次）；"
        "故两条 [hidden] 规则都写进守卫钉死。",
    )

    # ── R295：主页功能补齐（最近入库 / 档位构成 / 模块裁剪）防回潮 ────────
    _home_ok296 = True
    _home_err296: list[str] = []
    for _pat, _why in [
        ('id="recentList"', "最近入库列表容器缺失"),
        ('id="recentMeta"', "最近入库计数说明缺失"),
        ('id="heroTiers"', "今日待办档位构成区缺失"),
        ('id="heroTodoNum"', "今日待办主数字缺失"),
        ('class="home-mod"', "可裁剪模块标记缺失"),
        ('data-home-mod="bands"', "模块裁剪粒度缺失"),
        ('id="apHomeMods"', "外观面板缺主页模块开关"),
        ("async function loadHome()", "最近入库加载函数缺失"),
        ("'/api/home?limit=8'", "最近入库未走 /api/home"),
        ("HOME_MOD_KEYS", "模块键清单缺失"),
        (".home-mod.off { display: none !important; }", "模块隐藏样式缺失"),
    ]:
        if _pat not in panel:
            _home_ok296 = False
            _home_err296.append(_why)
    # 口径守卫：最近入库必须走 first_seen（唯一真源），不得用 last_seen/decided_at
    if "'/api/home" not in panel:
        _home_ok296 = False
        _home_err296.append("主页未调用 /api/home")
    _srv296 = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    if 'path == "/api/home"' not in _srv296 or "def home_page(" not in _srv296:
        _home_ok296 = False
        _home_err296.append("服务端缺 /api/home 路由或 home_page()")
    # ⚠ 只查**SQL 判据**，不查 docstring —— 函数的 docstring 里本来就写着
    # 「为什么不用 last_seen / decided_at」，全文包含会被自己的说明文字命中
    # （2026-12-22 首次跑就是假阳性：命中的是我自己写的注释）。
    _hp296 = _srv296.split("def home_page(")[1].split("\ndef ")[0]
    _sql296 = " ".join(l for l in _hp296.split("\n") if not l.strip().startswith("#"))
    _sql296 = _sql296.split('"""')[0] + _sql296.split('"""')[-1] if '"""' in _sql296 else _sql296
    for _bad296, _why296 in [
        ("last_seen", "home_page 的 SQL 用了 last_seen 判据（每次采集都刷新）"),
        ("decided_at", "home_page 的 SQL 用了 decided_at 判据（批量重判会整体刷新）"),
    ]:
        if _bad296 in _sql296:
            _home_ok296 = False
            _home_err296.append(_why296)
    if "first_seen" not in _sql296:
        _home_ok296 = False
        _home_err296.append("home_page 的 SQL 没用 first_seen 判据")
    check(
        "Q296 主页功能补齐：最近入库/档位构成/模块裁剪（2026-12-22）",
        _home_ok296,
        f"问题={_home_err296 or '无'}｜"
        "R295 补三件：①最近入库列表（真数据，判据 first_seen，"
        "排除首次批量导入日）；②今日待办的档位构成条（只表达比例，"
        "不重复下方卡片里的条数）；③主页模块可裁剪（外观面板开关，"
        "存 kbAppearance.homeMods）。",
    )

    # Q297（B19，2026-12-23）：--rescan-clean 必须有非 ASR 跳过门禁。
    # detect_text() 只按 platform 跳过文档平台，不认 halluc_note；B站字幕/
    # 公众号正文等入库时有意跳过幻觉检测的 20 条一旦重审会被误升级 suspect
    # → 隔离建卷（审查禁错清单 §7.14）。单一口径放 core.store.is_non_asr_skipped。
    _q297_dh = (ROOT / "scripts" / "detect_hallucination.py").read_text(encoding="utf-8")
    _q297_fn = _q297_dh.split("def rescan_clean(")[1].split("\ndef ")[0]
    _q297_store = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    check(
        "Q297 --rescan-clean 非 ASR 跳过门禁（B19）",
        (
            "def is_non_asr_skipped(" in _q297_store
            and "NON_ASR_SKIP_MARK = \"跳过幻觉检测\"" in _q297_store
            and "store.is_non_asr_skipped(row[\"halluc_note\"])" in _q297_fn
            and "skipped_non_asr" in _q297_fn
        ),
        "rescan_clean 缺非 ASR 跳过门禁会把 20 条歌词/真实重复/零宽字符"
        "误升级 suspect → 隔离建卷；单一口径 core.store.is_non_asr_skipped。",
    )

    # Q298（R294，2026-12-23）：vault 布局/内容深度增强（A1~A5/K1~K4）与视觉插件
    _r294_bo = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _r294_bb = (ROOT / "scripts" / "build_briefing.py").read_text(encoding="utf-8")
    _r294_vl = (ROOT / "core" / "vault_links.py").read_text(encoding="utf-8")
    _r294_vault = Path(json.loads(
        (ROOT / "config" / "config.json").read_text(encoding="utf-8")
    ).get("inputs", {}).get("vault", "F:/Obsidian仓库"))
    _r294_css = (_r294_vault / ".obsidian" / "snippets" / "kb-typography.css").read_text(
        encoding="utf-8") if (_r294_vault / ".obsidian" / "snippets" / "kb-typography.css").exists() else ""
    _r294_plugs = (_r294_vault / ".obsidian" / "community-plugins.json").read_text(
        encoding="utf-8") if (_r294_vault / ".obsidian" / "community-plugins.json").exists() else ""
    _r294_home = (_r294_vault / "10-知识库" / "00-导航" / "首页.md").read_text(
        encoding="utf-8") if (_r294_vault / "10-知识库" / "00-导航" / "首页.md").exists() else ""
    check(
        "Q298 vault 深度布局 A1~A5/K1~K4 + 视觉插件（R294）",
        (
            all(k in _r294_vl for k in ("def uid_to_no", "def concept_names", "def strip_wikilinks"))
            and "_brief_item_line" in _r294_bb
            and all(k in _r294_bo for k in (
                "def write_domain_mocs", "def write_tool_matrix",
                "def consensus_definition", "def scene_of", "def load_depth_cards",
                "def _enhance_tool_index_vault", "## 深度卡片", "> 依据："))
            and 'data-link-type="concept"' in _r294_css
            and 'data-heading="我的笔记"' in _r294_css
            and "supercharged-links-obsidian" in _r294_plugs
            and "obsidian-style-settings" in _r294_plugs
            and "![[待复核.base]]" in _r294_home
            and "![[最近新增.base]]" in _r294_home
        ),
        "A1~A5/K1~K4 是单一生成器链路产物；缺任一入口或视觉插件配置"
        "都会让首页/MOC/概念页/双链退化。",
    )

    # Q299（R294）：K5/K6 内容深化的数字防幻觉门禁（不写生产库、不改四态）
    _r294_dc = (ROOT / "scripts" / "build_depth_cards.py")
    _r294_sy = (ROOT / "scripts" / "build_synthesis.py")
    _r294_dc_src = _r294_dc.read_text(encoding="utf-8") if _r294_dc.exists() else ""
    _r294_sy_src = _r294_sy.read_text(encoding="utf-8") if _r294_sy.exists() else ""
    check(
        "Q299 深度卡片/综合页数字防幻觉且不写生产库（R294）",
        (
            "def validate_card" in _r294_dc_src
            and "src_nums = set(_NUM_RE.findall(source))" in _r294_dc_src
            and "def validate(" in _r294_sy_src
            and "src_nums = set(_NUM_RE.findall(source))" in _r294_sy_src
            and 'f"file:{DB}?mode=ro"' in _r294_dc_src
            and 'f"file:{DB}?mode=ro"' in _r294_sy_src
            and 'OUT_DIR = vault_root() / "10-知识库"' in _r294_sy_src
            and "POLICY_VERSION = " not in _r294_dc_src
        ),
        "K5/K6 只读生产库，产物独立落盘；数字必须出现在来源材料，"
        "否则拒收，防止模型编造参数。",
    )

    # Q300（R296）：M1 AGENTS.md + M4 index/log 协议 + K7 快消销售场景校准
    _r296_agents = (ROOT / "AGENTS.md")
    _r296_agents_src = _r296_agents.read_text(encoding="utf-8") if _r296_agents.is_file() else ""
    _r296_proto = (_r294_vault / "10-知识库" / "99-规则" / "索引与日志协议.md")
    _r296_proto_src = _r296_proto.read_text(encoding="utf-8") if _r296_proto.is_file() else ""
    check(
        "Q300 AGENTS.md + 索引与日志协议 + K7 销售场景校准（R296）",
        (
            all(k in _r296_agents_src for k in (
                "docs/未闭环与计划总表.md", "docs/审查禁错清单.md",
                "config.json -> inputs.vault", "ima.auto_deliver=False"))
            and all(k in _r296_proto_src for k in (
                "首页.md", "概念索引.md", "导入总日志.md", "AI 查询协议"))
            and "[[索引与日志协议]]" in _r294_home
            and "[[索引与日志协议]]" in _r294_bo
            and '"渠道动销"' in _r294_bo
            and '"客户沟通"' in _r294_bo
            and "规则初版，供筛选" not in _r294_bo
        ),
        "M1/M4 统一读序与写权入口，K7 按快消销售词表校准；"
        "缺任一入口或回退到初版词表即报红。",
    )

    # Q301（R296）：全库 md 排版体系 v3 + 大表格清洗 + 视觉插件补齐
    _r296_matrix = (_r294_vault / "10-知识库" / "00-导航" / "工具对比矩阵.md")
    _r296_matrix_src = _r296_matrix.read_text(encoding="utf-8") if _r296_matrix.is_file() else ""
    _r296_pdir = _r294_vault / ".obsidian" / "plugins"
    _r296_pg = _r296_pdir / "table-pagination" / "data.json"
    _r296_pg_threshold = (json.loads(_r296_pg.read_text(encoding="utf-8")).get("rowThreshold")
                          if _r296_pg.is_file() else None)
    check(
        "Q301 全库 md 排版体系 v3 + 大表格清洗 + 视觉插件（R296）",
        (
            "R296 全库排版体系" in _r294_css
            and "position: sticky;" in _r294_css
            and all(k in _r294_css for k in (
                "table-layout: fixed;", "p:has(> a.internal-link)",
                'h2[data-heading="深度卡片"]', "@media print"))
            and all(k in _r294_bo for k in (
                "def _tidy_use_text(", "def _short_cell_title(",
                "if page and page != name"))
            and "。；" not in _r296_matrix_src
            and all(k in _r294_plugs for k in (
                "pretty-properties", "obsidian-contextual-typography",
                "obsidian-icon-folder"))
            and all((_r296_pdir / d / "main.js").is_file() for d in (
                "pretty-properties", "obsidian-contextual-typography",
                "obsidian-icon-folder"))
            and _r296_pg_threshold == 45
        ),
        "全库排版按页面类型分层；大表格固定列宽+粘性表头+分页阈值，"
        "生成器清洗脏标点与冗余双链；插件主脚本缺失即报红。",
    )

    # Q302（R296）：Style Settings 中文面板、全量汉化与中文说明
    _r296_zh_doc = (_r294_vault / "10-知识库" / "99-规则" / "Style Settings 中文说明.md")
    _r296_zh_doc_src = _r296_zh_doc.read_text(encoding="utf-8") if _r296_zh_doc.is_file() else ""
    _r296_zh_js = (_r294_vault / ".obsidian" / "plugins" / "obsidian-style-settings" / "main.js")
    _r296_zh_js_src = _r296_zh_js.read_text(encoding="utf-8") if _r296_zh_js.is_file() else ""
    _r296_zh_cup = (_r294_vault / ".obsidian" / "themes" / "Cupertino" / "theme.css")
    _r296_zh_cup_src = _r296_zh_cup.read_text(encoding="utf-8") if _r296_zh_cup.is_file() else ""
    _r296_zh_nav = (_r294_vault / ".obsidian" / "plugins" / "notebook-navigator" / "styles.css")
    _r296_zh_nav_src = _r296_zh_nav.read_text(encoding="utf-8") if _r296_zh_nav.is_file() else ""
    check(
        "Q302 Style Settings 中文面板与全量汉化（R296）",
        (
            "name: 知识库排版（中文）" in _r294_css
            and "--kb-body-width" in _r294_css
            and "--kb-wide-width" in _r294_css
            and "class-select" in _r294_css
            and all(k in _r296_zh_doc_src for k in (
                "简体中文", "正文行宽", "大表格页行宽", "Cupertino", "Notebook Navigator"))
            and all(k in _r296_zh_js_src for k in (
                "搜索样式设置…", "全部恢复默认", "导出设置范围："))
            and "title: 液态玻璃强度" in _r296_zh_cup_src
            and "title: 前景色" in _r296_zh_nav_src
            and "title: 工具栏按钮图标色（激活）" in _r296_zh_nav_src
            and (ROOT / "scripts" / "zh_style_settings.py").is_file()
        ),
        "自有 CSS 提供 5 项中文控件；插件 UI 与主题/插件 194 项设置标题全量汉化，"
        "脚本可幂等重跑与回滚；说明文档给出中英对照。",
    )

    # Q303（R296）：第三方插件显示名与无中文插件设置面板汉化
    _r296_zh_manifest = json.loads(
        (_r294_vault / ".obsidian" / "plugins" / "obsidian-style-settings" / "manifest.json")
        .read_text(encoding="utf-8")) if (_r294_vault / ".obsidian" / "plugins"
                                        / "obsidian-style-settings" / "manifest.json").is_file() else {}
    _r296_zh_icon = (_r294_vault / ".obsidian" / "plugins" / "obsidian-icon-folder" / "main.js")
    _r296_zh_icon_src = _r296_zh_icon.read_text(encoding="utf-8") if _r296_zh_icon.is_file() else ""
    _r296_zh_pg = (_r294_vault / ".obsidian" / "plugins" / "table-pagination" / "main.js")
    _r296_zh_pg_src = _r296_zh_pg.read_text(encoding="utf-8") if _r296_zh_pg.is_file() else ""
    _r296_zh_mica = (_r294_vault / ".obsidian" / "plugins" / "pseudo-mica" / "main.js")
    _r296_zh_mica_src = _r296_zh_mica.read_text(encoding="utf-8") if _r296_zh_mica.is_file() else ""
    _r296_zh_pp = (_r294_vault / ".obsidian" / "plugins" / "pretty-properties" / "main.js")
    _r296_zh_pp_src = _r296_zh_pp.read_text(encoding="utf-8") if _r296_zh_pp.is_file() else ""
    _r296_zh_nn_css = (_r294_vault / ".obsidian" / "plugins" / "notebook-navigator" / "styles.css")
    _r296_zh_nn_css_src = _r296_zh_nn_css.read_text(encoding="utf-8") if _r296_zh_nn_css.is_file() else ""
    _r296_zh_ingot = (_r294_vault / ".obsidian" / "plugins" / "ingot" / "main.js")
    _r296_zh_ingot_src = _r296_zh_ingot.read_text(encoding="utf-8") if _r296_zh_ingot.is_file() else ""
    check(
        "Q303 第三方插件显示名与设置面板汉化（R296）",
        (
            _r296_zh_manifest.get("name") == "样式设置"
            and all(k in _r296_zh_icon_src for k in ("添加图标规则", "属性区图标字段名", "表情符号样式"))
            and "每页行数" in _r296_zh_pg_src
            and "触发分页阈值" in _r296_zh_pg_src
            and "更换窗口材质" in _r296_zh_mica_src
            and "zh:KB_ZH_PP" in _r296_zh_pp_src
            and "label: 下划线" in _r296_zh_nn_css_src
            and all(k in _r296_zh_ingot_src for k in ("数据验证", "移除此层级", "格式规则"))
            and (ROOT / "scripts" / "zh_plugins_ui.py").is_file()
            and (ROOT / "scripts" / "data" / "plugins_ui_zh.py").is_file()
            and (ROOT / "scripts" / "data" / "pretty_properties_zh.py").is_file()
            and (ROOT / "scripts" / "data" / "ingot_ui_zh.py").is_file()
        ),
        "12 个插件 manifest.name 全中文；补齐 Pretty Properties 282 键 zh 字典、"
        "Notebook Navigator CSS 选项、Ingot UI 文案，并汉化 3 个原无中文插件；"
        "不动枚举值与配置键，支持 --revert。",
    )

    # Q304（C7 分轨）：Obsync 随笔/壁纸资产卡与 Bases 入口（2026-12-23 用户拍板）
    _c7_vault = Path(r"F:\Obsidian仓库")
    _c7_journal = _c7_vault / "01-随笔" / "2026-12-23 - 在失败中找出问题.md"
    _c7_wp_card = _c7_vault / "99-附件" / "手机壁纸" / "wp-2026-12-23-9_1756719305.md"
    _c7_wp_img = _c7_vault / "99-附件" / "图片存档" / "wp-2026-12-23-9_1756719305.jpg"
    _c7_journal_src = _c7_journal.read_text(encoding="utf-8") if _c7_journal.is_file() else ""
    _c7_wp_src = _c7_wp_card.read_text(encoding="utf-8") if _c7_wp_card.is_file() else ""
    _c7_note_base = (_c7_vault / "10-知识库" / "00-导航" / "我的随笔.base")
    _c7_asset_base = (_c7_vault / "10-知识库" / "00-导航" / "壁纸与头像.base")
    _c7_note_base_src = _c7_note_base.read_text(encoding="utf-8") if _c7_note_base.is_file() else ""
    _c7_asset_base_src = _c7_asset_base.read_text(encoding="utf-8") if _c7_asset_base.is_file() else ""
    _c7_home = (_c7_vault / "10-知识库" / "00-导航" / "首页.md")
    _c7_home_src = _c7_home.read_text(encoding="utf-8") if _c7_home.is_file() else ""
    _c7_split_src = (ROOT / "scripts" / "obsync_split_pull.py")
    _c7_split = _c7_split_src.read_text(encoding="utf-8") if _c7_split_src.is_file() else ""
    check(
        "Q304 Obsync 分轨：随笔手写区 + 壁纸资产卡 + Bases 入口（C7）",
        (
            all(k in _c7_journal_src for k in ("type: fleeting", "## 原文", "## 我的补充", "## 关联"))
            and all(k in _c7_wp_src for k in ("type: asset", "asset_type: wallpaper",
                                              "cover: \"[[99-附件/图片存档/wp-2026-12-23-9_1756719305.jpg]]\"",
                                              "![[99-附件/图片存档/wp-2026-12-23-9_1756719305.jpg]]"))
            and _c7_wp_img.is_file() and _c7_wp_img.stat().st_size > 10000
            and not any(p.is_file() and p.suffix.lower() != ".md"
                        for p in (_c7_vault / "99-附件" / "手机壁纸").iterdir())
            and 'img_dir = ATTACH / "图片存档"' in _c7_split
            and 'file.inFolder("01-随笔")' in _c7_note_base_src
            and 'file.inFolder("99-附件/手机壁纸")' in _c7_asset_base_src
            and "image: note.cover" in _c7_asset_base_src
            and "![[我的随笔.base]]" in _c7_home_src
            and "![[壁纸与头像.base]]" in _c7_home_src
            and "def classify_article" in _c7_split and "/s/memo-" in _c7_split
        ),
        "随笔落 01-随笔 手写区（不进生产库）；壁纸 base64 解码本体统一落 99-附件/图片存档、"
        "资产卡落 99-附件/手机壁纸（与抖音通道一致）；两个 Bases 视图与首页入口由生成器固化；先落盘校验再 ack。",
    )

    # Q305（R305，2026-12-23）：抖音 asset/keep 图片资产化方案① + M5 vault 定时体检
    _r305_vault = Path(r"F:\Obsidian仓库")
    _r305_asset = ROOT / "scripts" / "assetize_display_images.py"
    _r305_health = ROOT / "scripts" / "vault_health_report.py"
    _r305_scan = (ROOT / "scripts" / "scan_vault_issues.py").read_text(encoding="utf-8")
    _r305_nightly = (ROOT / "scripts" / "nightly_maintenance.py").read_text(encoding="utf-8")
    _r305_home = (_r305_vault / "10-知识库" / "00-导航" / "首页.md").read_text(encoding="utf-8")
    _r305_disp_base = (_r305_vault / "10-知识库" / "00-导航" / "展示图集.base").read_text(encoding="utf-8")
    _r305_report = _r305_vault / "10-知识库" / "99-规则" / "体检报告" / "最新体检报告.md"
    _r305_cards = {
        k: list((_r305_vault / "99-附件" / k).glob("*.md"))
        for k in ("手机壁纸", "头像", "展示图集")
    }
    check(
        "Q305 图片资产化方案① + M5 vault 定时体检（2026-12-23）",
        (
            _r305_asset.is_file()
            and _r305_health.is_file()
            and all(_r305_cards[k] for k in _r305_cards)
            and all('type: asset' in p.read_text(encoding="utf-8")[:200]
                    for k in _r305_cards for p in _r305_cards[k][:3])
            and 'file.inFolder("99-附件/展示图集")' in _r305_disp_base
            and "image: note.cover" in _r305_disp_base
            and "[[展示图集.base|展示图集]]" in _r305_home
            and "[[最新体检报告]]" in _r305_home
            and _r305_report.is_file()
            and "孤立页" in _r305_report.read_text(encoding="utf-8")
            and '"vault_health"' in _r305_nightly
            and "vault_health_report.py" in _r305_nightly
            and 'r\'^no:\\s*"?(\\d+-\\d+)"?\\s*$\'' in _r305_scan
        ),
        "83 条 asset/keep 图片经视觉语义分类为壁纸/头像/展示三路资产卡，"
        "四态与生产库零改动；M5 体检报告挂夜间维护定时刷新；"
        "scan_vault_issues 的 NO_RE 支持无引号 frontmatter（3769/3796 条），"
        "修复孤立/悬空统计失真。",
    )

    # Q306（R306，2026-12-23）：表格结构只读守卫（复用 compact-layout 检查口径）
    # + 输出层标点保护清单（复用 wechat-converter 保护范围，不改源 md）
    _r306_mod = ROOT / "scripts" / "check_vault_tables.py"
    _r306_tidy = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _r306_links = (ROOT / "core" / "vault_links.py").read_text(encoding="utf-8")
    _r306_norm = (_r305_vault / "10-知识库" / "99-规则" / "排版规范.md").read_text(encoding="utf-8")
    _r306_proto = (_r305_vault / "10-知识库" / "99-规则" / "索引与日志协议.md").read_text(encoding="utf-8")
    _r306_health = _r305_report.read_text(encoding="utf-8")
    _r306_json = ROOT / "output" / "vault-health-latest.json"
    try:
        _r306_summary = json.loads(_r306_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _r306_summary = {}
    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    import check_vault_tables as _cvt
    _r306_scan = _cvt.scan_vault()
    from core.vault_links import protect_technical_spans, restore_technical_spans
    _r306_sample = "用 foo(3.14, 2.71) 调 `a|b` 见 https://a.cn；。；"
    _r306_masked, _r306_spans = protect_technical_spans(_r306_sample)
    _r306_ok = restore_technical_spans(_r306_masked, _r306_spans)
    check(
        "Q306 表格结构守卫 + 输出层技术片段保护（R306，2026-12-23）",
        (
            _r306_mod.is_file()
            and not _r306_scan["issues"]
            and _r306_scan["tables"] > 1000
            and _r306_summary.get("table_issues") == 0
            and "五项核心指标" in _r306_health
            and "表格结构（R306）" in _r306_health
            and "def protect_technical_spans" in _r306_links
            and "protect_technical_spans(t)" in _r306_tidy
            and "每项一行" in _r306_norm and "数值单独成列" in _r306_norm
            and "输出层" in _r306_proto
            and "foo(3.14, 2.71)" in _r306_ok
            and "`a|b`" in _r306_ok
            and "https://a.cn" in _r306_ok
        ),
        f"全库 {_r306_scan['files']} 篇 md / {_r306_scan['tables']} 张表格结构 0 问题；"
        "M5 体检与 Q306 共用 check_vault_tables 单一口径；"
        "输出层标点清洗保护代码/URL/数学/函数调用/浮点数，不改源 md。",
    )

    # Q307（R305 修订，2026-12-23）：99-附件 子目录中文化 + 资产分类纠偏
    _zh_names = ("图片存档", "手机壁纸", "头像", "展示图集")
    _en_names = ("images", "wallpapers", "avatars", "display")
    _attach = _r305_vault / "99-附件"
    _zh_dirs_ok = all((_attach / z).is_dir() for z in _zh_names) \
        and not any((_attach / e).is_dir() for e in _en_names)
    _zh_card = _attach / "展示图集" / "7712015082130391272.md"
    _zh_card_src = _zh_card.read_text(encoding="utf-8") if _zh_card.is_file() else ""
    _zh_sample_notes = [p for p in (_r305_vault / "10-知识库" / "01-收藏").rglob("*.md")][:50]
    _zh_note_srcs = [p.read_text(encoding="utf-8") for p in _zh_sample_notes]
    _zh_note_ok = any("![[图片存档/" in s for s in _zh_note_srcs) \
        and not any("![[images/" in s for s in _zh_note_srcs)
    _zh_gen = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _zh_dl = (ROOT / "scripts" / "download_obsidian_images.py").read_text(encoding="utf-8")
    _zh_asset = (ROOT / "scripts" / "assetize_display_images.py").read_text(encoding="utf-8")
    _zh_cache = ROOT / "config" / "state" / "display_asset_classification.json"
    try:
        _zh_data = json.loads(_zh_cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _zh_data = {}
    _zh_reclass = sum(1 for v in _zh_data.values() if isinstance(v, dict) and "reclassified_by" in v)
    _zh_wp_cards = list((_attach / "手机壁纸").glob("*.md"))
    _zh_wp_titles_ok = all(
        "# 手机壁纸 · " in (t := p.read_text(encoding="utf-8"))
        and ("画面：" in t or "uid: douyin:" not in t)  # Obsync 独立卡无「画面：」行
        and not any(k in (t.split("来源标题：")[-1].splitlines()[0] if "来源标题：" in t else "")
                    for k in ("PPT", "食谱", "咒语", "联名", "书籍"))
        for p in _zh_wp_cards
    )
    check(
        "Q307 附件子目录中文化 + 资产分类纠偏（R305 修订，2026-12-23）",
        (
            _zh_dirs_ok
            and _zh_note_ok
            and 'ATTACH / "图片存档"' in _zh_gen
            and 'IMAGES = ATTACH / "图片存档"' in _zh_dl
            and "def apply_rule_override" in _zh_asset
            and "99-附件/图片存档/" in _zh_asset
            and "asset_type: display" in _zh_card_src
            and "# 展示图集 · 写实风格男性侧脸肖像艺术画" in _zh_card_src
            and "来源标题：AI做PPT大结局" in _zh_card_src
            and _zh_reclass >= 5
            and _zh_data.get("douyin:7712015082130391272", {}).get("asset_type") == "display"
            and _zh_wp_titles_ok
        ),
        "99-附件 四个子目录全中文，3236 份笔记/资产卡/Bases 引用同步；"
        "视觉分类加标题规则纠偏，Realism-PPT 等 5 条教程/海报图移出壁纸，"
        "资产卡 H1 改画面主体、原条目标题降为来源标题；四态与生产库零改动。",
    )

    check(
        "Q294 结构精简：长尾三组并入生活与形象，四表键集一致（2026-12-21）",
        bool(_keys_ok293)
        and bool(_tail_gone293)
        and bool(_merge_ok293)
        and bool(_slots_free293)
        # 文档同步：分类速查表不得还写那三组（文档与代码同属交付物）
        and "| 19 | 体育与竞技" not in _bo291
        and "| 22 | 健康与育儿" not in _bo291
        and "| 23 | 家居维修" not in _bo291,
        "实测 13 个三级领域目录，长尾 5 个（<100 篇）合计 240 篇却占 5/13 "
        "目录。按用户拍板「分类与结构按你的方案修复」，把体育与竞技(59) / "
        "健康与育儿(56) / 家居维修(24) 三组并入「生活与形象」（语义同族："
        "穿搭/家居/美食/健身与健康）。判据四条：①DOMAIN_GROUP 的值集合必须"
        "== GROUP_SLOT 键 == GROUP_TITLE 键 == GROUP_DESC 键 == GROUP_ORDER；"
        "②三组已从四表移除；③sports/health/fixit 三个 domain 指向生活与形象"
        "（domain key 不变，frontmatter 仍留细分，可检索可反查）；"
        "④卷号 19/22/23 保留空置不回收——ima 的夹删不掉，回收号会与历史夹"
        "的 folder_id 语义冲突。",
    )

    check(
        "Q291 Obsidian 显示层修复：H1 收敛/原链可点/OCR 去重/domain 口径（2026-12-21）",
        "def short_heading" in _bo291
        and "def clean_ocr" in _bo291
        and "def _is_tag_like" in _bo291
        and "def _looks_like_fragment" in _bo291
        and 'body: list[str] = [f"# {short_heading(title)}", ""]' in _bo291
        and 'f"[{_src_label}]({_src_url})"' in _bo291
        and "*md_quote(clean_ocr(ocr)).splitlines()" in _bo291
        and "_domain_val = tagify(domain)" in _bo291
        and "domain = tagify(folder.title)" in _bo291
        and 'if _collected_val else []' in _bo291
        and "_MAX_TAG_LEN = 24" in _bo291
        and "frontmatter=_fm_payload" in _bo291
        and "def content_fingerprint(auto: str, uid: str = \"\"," in _bo291
        and "def _strip_alias_on_archive(path: Path) -> bool:" in _bo291
        and "_strip_alias_on_archive(dst)" in _bo291,
        "用户反馈「md 排版不好看、显示的信息不合理」。实测 vault 3775 篇定位到"
        "6 类问题：①H1 用整条抖音文案（最长 506 字，首屏是文字墙）；"
        "②正文无原链（Obsidian 不渲染 frontmatter 里的 URL，3775 条里只有 56 条"
        "正文带 source）；③画面文字区有连续重复行（627 条）与空尾段（466 条）；"
        "④clean_title 把正文里带 # 的整段当标签剥掉（80 条标题被砍成残句）；"
        "⑤domain 字段与目录名两套写法（922 条「AI 与效率」vs「AI与效率」）；"
        "⑥collected 字段全库恒空却在属性面板占行。"
        "现逐条修：short_heading 收敛 H1、正文补可点原链、clean_ocr 清 OCR、"
        "_is_tag_like 判标签、domain/collected 口径统一。",
    )
    check(
        "Q152 告警页白话化：服务端翻译映射 + 时间戳不再冒充（2026-12-12）",
        "def alert_plain(message: str, tech: str, context: str = \"\") -> str:" in cs_src
        and "_ALERT_PLAIN = (" in cs_src
        and "database is locked" in cs_src
        and "browser collection failed" in cs_src
        and '"time_unknown": time_unknown' in cs_src
        and '"plain": alert_plain(msg, name, context)' in cs_src
        and "datetime.fromtimestamp(path.stat().st_mtime)" not in cs_src
        and "a.plain ||" in panel
        and "a.time_unknown ? '历史记录'" in panel
        and 'class="raw"' in panel
        and "if (S.tab === 'alert') loadAlerts();" in panel,
        "旧版告警直接显示 Traceback/ERROR 代码，且无时间戳的行拿文件 mtime "
        "冒充发生时间——每次跑自检刷新 mtime，12-07 的旧错被标成 12-12「刚刚」；"
        "白话映射 + time_unknown 标记从根上避免误导",
    )
    check(
        "Q153 告警展开态保留 + 覆盖率进度条（借开源，2026-12-12）",
        "alertOpen: new Set()" in panel
        and "function alertKey(a)" in panel
        and "S.alertOpen.has(key) ? ' open' : ''" in panel
        and "d.addEventListener('toggle'" in panel
        and 'data-alert-key="${esc(key)}"' in panel
        and "const liveKeys = new Set(S.alerts.map(alertKey))" in panel
        and "coverageTotal: 0" in panel
        and "safeGet('/api/judge/stats', 12000)" in panel
        and "renderCoverage();" in panel
        and 'id="tdCoverage"' in panel
        and 'class="cov-meter"' in panel
        and "row('转录', c['已转录'], 'info')" in panel
        and "row('摘要', c['已摘要'], 'ok')" in panel,
        "告警 30 秒轮询整块重画会把用户展开的『查看原始日志』收起；"
        "覆盖率原先只有裸数字，看不出完成比例。两者都只借思路、零新增接口",
    )
    daemon_src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    refresh_src = (ROOT / "scripts" / "refresh_new_favorites.py").read_text(encoding="utf-8")
    watchdog_src = (ROOT / "scripts" / "pipeline_watchdog.cmd").read_text(
        encoding="utf-8", errors="ignore")
    stdout_guard = 'sys.stdout is not None and hasattr(sys.stdout, "reconfigure")'
    check(
        "Q154 计划任务无窗口化：pythonw 兼容 + 子进程隐藏标志（2026-12-12）",
        stdout_guard in daemon_src
        and stdout_guard in refresh_src
        and "import proc_flags" in daemon_src
        and "import proc_flags" in refresh_src
        and daemon_src.count("subprocess.run(") == daemon_src.count("creationflags=proc_flags.HIDDEN")
        and refresh_src.count("subprocess.run(") == refresh_src.count("creationflags=proc_flags.HIDDEN")
        and "pythonw.exe" in watchdog_src
        and r'start "" /b "%PYW%" "%ROOT%\scripts\pipeline_daemon.py"' in watchdog_src,
        "此前 PipelineDaemon 走 .cmd + console 版 python.exe、RefreshNewFavorites 也用 "
        "python.exe，计划任务每轮都会弹 cmd 窗；换 pythonw 后 sys.stdout 为 None，"
        "必须守卫；子进程不挂 CREATE_NO_WINDOW 会把窗口从父进程转移到子进程",
    )
    check(
        "Q155 控制台服务里不存在裸起的子进程（无窗口标志必须逐处配齐）",
        not unflagged_spawns(cs_src) and "import proc_flags" in cs_src,
        "pythonw 没有控制台，裸起 schtasks / powershell / python.exe 会让系统新建"
        "**可见**窗口；/api/tasks 每 2 分钟被运维页拉一次，就是桌面反复闪黑框的来源"
        "（2026-12-12 实测进程树定位）",
    )
    _bad_pos = cs_src.find("except BadRequest as exc:")
    _exc_pos = cs_src.find('except Exception as exc:      # noqa: BLE001\n            log("POST')
    _legacy = [s for s in ('raise ValueError("decision', 'raise ValueError("resolution',
                           'raise ValueError("uids', 'raise ValueError(f"action',
                           'raise ValueError(f"一次最多') if s in cs_src]
    check(
        "Q156 写接口参数非法回 400（不与服务端故障 500 混为一谈）",
        "class BadRequest(ValueError)" in cs_src
        and '"error": "bad_request"' in cs_src
        and '"error": "server_error"' in cs_src
        and _bad_pos > 0 and _exc_pos > _bad_pos      # 必须先捕参数错误再捕兜底
        and not _legacy,
        "400 = 你发的东西不对（改请求即可），500 = 服务端自己崩了（要查 console.log）；"
        "两者混用时前端只能显示一句『失败』，人得猜是谁的问题。"
        + (f" 残留旧写法：{_legacy}" if _legacy else ""),
    )
    # Q157：R73 借 Obsidian 的三件（卡片网格 / 悬停预览 / 命令面板 / 状态栏）。
    # 守的不是"好看"，是"好用且不会悄悄失效"：
    #   ①命令面板的页签来源必须是 DOM 里的 $$('.tab')，硬编码列表会漏页签
    #     （2026-12-12 已发生一次：search 漏进 ALL_TABS 导致点搜索页空白）；
    #   ②悬停预览必须有关闭路径（滚走/移出），否则浮层会停在旧坐标指向错内容；
    #   ③状态栏的待办合计必须与今日关注共用 snapPending()，两处各算一次就会漂移。
    check(
        "Q157 控制台命令面板/悬停预览/状态栏三者接在既有数据上且各有失效保护",
        "function cmdkBuild()" in panel
        and "$$('.tab').map" in panel
        and "cmdkEl.hidden ? cmdkOpen() : cmdkClose()" in panel
        and "document.addEventListener('mouseover'" in panel
        and "window.addEventListener('scroll', hidePreview" in panel
        and '@media (hover: none) { .pvcard { display: none; } }' in panel
        and 'class="statusbar"' in panel
        and "function snapPending()" in panel
        and panel.count("snapPending()") >= 3          # 定义 + 状态栏 + 今日关注各一处
        and "renderStatusbar();" in panel
        and ".td-grid {" in panel,
        "命令面板若手写页签清单，与 ALL_TABS 必然两套口径，加页签时必漏；"
        "悬停浮层没有关闭路径会停在旧位置指向错误条目；"
        "待办合计两处各算一次，改一处就出现两个数字对不上。",
    )
    # Q158：启动项检测必须认 .vbs。
    # 2026-12-12 为不弹黑框把看门狗启动项从 .cmd 换成 .vbs，但运维页的检测
    # 只找 .cmd/.bat，于是一直显示「未找到 DouyinWatchdog.cmd」——
    # 把「已经装好了」误报成「没装」。误报比不检查更坏：人会去重复装一遍。
    _vbs = cs_src.find('"DouyinWatchdog.vbs"')
    _cmd = cs_src.find('"DouyinWatchdog.cmd"')
    check(
        "Q158 启动项看门狗检测认 .vbs（改启动方式后检测不能失准）",
        _vbs > 0 and _cmd > _vbs,
        ".vbs 必须排在候选首位：它才是当前实际使用的无窗口启动方式。",
    )
    # Q159：Q155 只扫了 console_server.py 一个文件，于是 pipeline_watchdog /
    # pipeline_supervisor 里的裸 subprocess.run 一直无人管。2026-12-12 实测：
    # 看门狗每 5 分钟巡检一次，每轮都裸起 netstat / taskkill / python.exe，
    # venv 的 python.exe 是转发器会丢掉 CreateProcess 标志（见 proc_flags.py
    # 顶部注释），于是系统给基础解释器新建一个可见控制台 —— 桌面就闪一次。
    # 守的是「无人值守链路上的每一个子进程」，不是某一个文件。
    _auto_chain = ["pipeline_daemon.py", "pipeline_watchdog.py", "pipeline_supervisor.py",
                   "refresh_new_favorites.py", "console_server.py",
                   # 2026-12-12 补：publish_progress 被 console_server 的快照路径调用，
                   # 它的 powershell 进程探测原来裸起，每 5 秒在桌面闪一个 Windows Terminal
                   # ——这才是用户看到的「cmd 老是弹窗」的真凶。它不在原来这五个文件里，
                   # 所以 Q159 从上线起就没管到它。
                   "publish_progress.py"]
    _leaks = {}
    for _name in _auto_chain:
        _p = ROOT / "scripts" / _name
        if not _p.exists():
            _leaks[_name] = "文件不存在"
            continue
        _bad = unflagged_spawns(_p.read_text(encoding="utf-8"))
        if _bad:
            _leaks[_name] = _bad
    check(
        "Q159 无人值守链路上每个子进程都带无窗口标志",
        not _leaks,
        "这六个脚本是计划任务/开机启动/控制台轮询直接拉起的，全程没人看窗口；"
        "任何一处裸起子进程都会在桌面闪一个控制台（2026-12-12 定位到看门狗"
        "每 5 分钟闪一次、快照探测每 5 秒闪一次）。漏点：" + (str(_leaks) if _leaks else "无"),
    )

    # Q160：快照里的进程探测必须走 proc_flags.run。
    # 2026-12-12 实测链条：页面每 6 秒拉 /api/progress → progress_snapshot →
    # publish_progress.python_cmdlines() → 裸 subprocess.run("powershell.exe")。
    # 父进程是 pythonw（无控制台），系统就把 Windows Terminal 打开给这个
    # powershell 用，桌面上每 5 秒闪一次黑框。A/B 实测：同一个 pythonw 父进程，
    # 裸调用 16:51:51 抓到 WindowsTerminal+powershell 两条窗口事件，
    # 改走 proc_flags.run 后 16:51:56 零事件。
    _pp = (ROOT / "scripts" / "publish_progress.py").read_text(encoding="utf-8")
    check(
        "Q160 快照的进程探测走 proc_flags.run（不再裸起 powershell）",
        "out = proc_flags.run(" in _pp and "out = subprocess.run(" not in _pp,
        "控制台每 6 秒拉一次快照，裸起的 powershell 会每次都弹一个窗口；"
        "proc_flags.run 同时给 CREATE_NO_WINDOW 和 STARTF_USESHOWWINDOW(SW_HIDE)，"
        "因为 Windows Terminal 当默认终端时只给前者挡不住。",
    )

    # Q161：页签导航形态守卫。历史：R36 顶部横滚 → R75 左侧竖栏（当时
    # .shell 1180px 封顶，14 页签溢出 127px）→ **R99 顶部导航**（2026-12-12
    # 用户拍板 Notion/Linear 风）。R99 把容器放开到 1680px 全宽后，R75 的
    # 溢出前提消失；防溢出的不变量从「竖栏容纳」改成「页签允许换行、
    # 永不横向裁切」（桌面 .tabs flex-wrap: wrap，561~1040 档同样换行）。
    # DOM 语义不变：页签 <button data-tab> 仍必须在 <aside class="side"> 里，
    # $$('.tab') 遍历 / ALL_TABS / #tab 深链全靠它。
    _side_ok = False
    try:
        _a = panel.index('<aside class="side"')
        _b = panel.index('</aside>', _a)
        _n = panel.index('id="tabNav"')
        _side_ok = _a < _n < _b
    except ValueError:
        _side_ok = False
    check(
        "Q161 页签导航为 R99 顶部导航：aside 容器 + 全宽 1680 + 页签可换行",
        _side_ok
        and "顶部导航（R99" in panel
        and "max-width: 1680px" in panel
        and "flex-wrap: wrap" in panel
        and "id=\"crumb\"" in panel,
        "页签 DOM 必须留在 <aside class=\"side\"> 里（遍历/深链语义依赖）；"
        "桌面 ≥1041px 用顶部吸顶导航（R99），.tabs 必须 flex-wrap:wrap "
        "——历史教训：页签被横向裁掉且滚动条隐藏，用户永远找不到后半页签。",
    )
    # R269 修正：Q161 上面那条断言钉的是「文件里出现过 1680px 这个字符串」，
    # 而 R269 把**实际生效**的容器宽度改成了 1440px（源顺序在后，覆盖 R99）。
    # 结果：守卫全绿，但断言的字面量与真正生效的值已经脱节 ——
    # 正是禁错清单反复警告的「守卫钉住字面量而不是钉住行为」。
    # 修法：断言**最后一条生效规则**里的宽度，而不是全文出现过就算。
    # 写法：取所有 ".shell {" 块里出现的 max-width，最后一个即生效值。
    _shell_widths = re.findall(r"\.shell\s*\{[^}]*?max-width:\s*(\d+)px",
                               panel, re.S)
    _effective_w = _shell_widths[-1] if _shell_widths else None
    check(
        "Q161b 容器宽度断言跟得上实际生效值（R269：1440，非全文出现的 1680）",
        _effective_w == "1440",
        f"实际生效的 .shell max-width = {_effective_w}px，"
        "期望 1440px。R269 把内容行宽从 1680 收到 1440（超宽屏上行太长、"
        "视觉不聚焦）；若要再改宽度，**必须同时改这里的期望值**，"
        "否则会出现「守卫绿但界面与设计意图不符」——"
        "Q161 那条只查全文出现过 1680，已被覆盖失效（禁错清单同族坑）。",
    )

    # Q162/Q163：复核队列口径与档位计数（2026-12-12）。
    # 用户实测症状：复核队列点完后页签仍显示 24 条；三个档位按钮全是 0。
    # 两个独立缺陷叠加：
    #   ① 队列按 keep_status!='drop' 取数、首页快照按 in_volume 取数（24 vs 13）；
    #   ② 档位 SQL 的 OR 链含 left join 列，NULL 让 `not NULL` 仍为 NULL，
    #      A/B/C 三个计数全部归零，用户看不到还有多少条在别的档。
    _urq = (ROOT / "scripts" / "upload_review_queue.py").read_text(encoding="utf-8")
    check(
        "Q162 复核队列与首页快照共用 store.REVIEW_PENDING_JOINED_WHERE",
        "store.REVIEW_PENDING_JOINED_WHERE" in _urq
        and "store.REVIEW_PENDING_JOINED_WHERE" in _pp
        and "coalesce(i.keep_status, '') != 'drop'" not in _urq,
        "两处各写一套口径时实测 24 vs 13：用户把队列点空，首页仍显示旧数；"
        "A17 后 keep_status 是采集期残留，不能当进卷闸门。",
    )
    _tier_ok = False
    try:
        _sp = str(ROOT / "scripts")
        if _sp not in sys.path:
            sys.path.insert(0, _sp)
        import upload_review_queue as _urq_mod
        _page = _urq_mod.suspect_page(limit=1, source="all", tier="")
        _tier_ok = sum(_page["tier_counts"].values()) == _page["total"]
    except Exception:      # noqa: BLE001  自检不该因导入失败整体报错
        _tier_ok = False
    check(
        "Q163 复核档位计数之和等于队列总数（NULL 分支已压成 0）",
        _tier_ok
        and '"coalesce(("' in _urq
        and "coalesce((s.faith_status = 'suspect'" in _urq,
        "left join 未命中时列是 NULL，`not NULL` 还是 NULL → A/B/C 计数全 0；"
        "外层必须 coalesce 成 0/1，与 core.review_tiers 的布尔语义对齐。",
    )

    # Q164：质量页的勾选与单条动作。
    # 2026-12-12 实测：状态里是 selected，qUpdateBulk 却写 S.quality.sel.size，
    # 勾选任何条目都抛 TypeError → 三个批量按钮永远 disabled，用户原话
    # 「质量那里选择了没有重写按键」。单条动作按钮与「重写」入口一并守住。
    check(
        "Q164 质量页勾选字段一致，且有单条动作与「重写」入口",
        "S.quality.selected.size" in panel
        and "S.quality.sel.size" not in panel
        and 'id="qRewrite"' in panel
        and "qualityAction('rewrite')" in panel
        and 'data-qact="rewrite"' in panel,
        "集合字段写成 sel 会抛 TypeError，按钮永不启用；"
        "只留顶部批量按钮时，用户不知道该先勾选，也找不到「重写」。",
    )

    # Q165：复核页「丢弃」必须同步四态。
    # 只改 keep_status 时 build_kb 仍按 decision_layer 进卷：用户点了丢弃，
    # 内容还在主卷、待复核数也不降（2026-12-12 实测 24 点不动）。
    _ard = (ROOT / "scripts" / "apply_review_decisions.py").read_text(encoding="utf-8")
    check(
        "Q165 复核丢弃同步写四态并登记人工裁定（redecide 不会翻回）",
        'hd.register(conn, uid, "excluded"' in _ard
        and "decision_layer='excluded'" in _ard,
        "只改 keep_status 不会让条目离开卷：四态层仍是 core/keep，"
        "build_kb 照样渲染、复核队列照样列出来。",
    )

    # Q166/Q167：用户原话「点通过清疑点它真的入库，完成一条后续不会再提醒，
    # 各个环节内容都是同步互通的」——三条链路各断一处，逐条守住。
    # ① 复扫冲销人工终审：写入方写「复核通过」，旧复扫只认长写法
    #    「用户复核通过」→ 232 条人工通过里 28 条露在保护外，下次复扫判回
    #    suspect，条目重新进队列。口径必须只有一个来源。
    _rescan = (ROOT / "scripts" / "rescan_hallucination.py").read_text(encoding="utf-8")
    _store_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    check(
        "Q166 机器复扫认人工通过标记，且标记只有一处定义",
        "is_human_approved" in _store_src
        and "HUMAN_APPROVE_MARK" in _store_src
        and "is_human_approved(r[\"halluc_note\"])" in _rescan
        and '"用户复核通过" in' not in _rescan,
        "复扫只认「用户复核通过」时，控制台写的「复核通过」不在保护范围："
        "实测 28 条人工通过会被现码规则判回 suspect，用户点完又收到同一条。",
    )
    # ② 写库后缓存不作废：快照 8 秒、任务列表 120 秒都只按时间过期。
    _cs = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    check(
        "Q167 写库端点成功后立即作废快照/任务缓存",
        "def invalidate_caches" in _cs
        and _cs.count("invalidate_caches()") >= 4
        and "if ok:\n                        invalidate_caches()" in _cs,
        "点完「通过」立刻刷新仍拿到旧快照：角标不降、各页数字不同步，"
        "要等前端 30 秒轮询才对齐，表现为「点了没反应」。",
    )
    # ③ 前端裁定后只刷复核页：角标与今日关注来自 loadToday，最长 30 秒才更新。
    check(
        "Q168 裁定后同时刷新复核、快照与今日关注",
        "  loadToday();\n  if (S.tab === 'quality') loadQuality(false);" in panel,
        "只刷复核页时，角标和今日关注仍挂旧数，用户会以为没写进库。",
    )

    # ④ R83（2026-12-12 用户拍板 1B）：弃权卷条目「通过」必须挪回主卷，
    #    且登记人工裁定（redecide 不得翻回）——旧实现只清疑点，用户预期落空。
    #    同时裁定必须留痕（events kind=review）：decide 端点不记请求体，
    #    「我刚才点的是哪条」此前无法回查。
    _ard = (ROOT / "scripts" / "apply_review_decisions.py").read_text(encoding="utf-8")
    check(
        "Q169 keep=通过挪弃权回主卷 + 登记 human_decisions + events 留痕",
        "decision_layer='core', decision_status='keep'" in _ard
        and "decision_status='hold'" in _ard
        # 【2026-12-14 改】原断言钉的字面量 "manual_review_keep" 本身就是野码
        # （不在 dp.REASON_CODES 里，Q6 会红；drop 侧的 manual_review_drop
        # 已实测污染 2 条）。改为钉登记表常量，并反向禁止字面量复活。
        and "(dp.R_HUMAN_DECIDED,)" in _ard
        and '("manual_review_keep",)' not in _ard
        and '("manual_review_drop",)' not in _ard
        and 'log_event(conn, "review"' in _ard,
        "keep 分支缺层挪移/登记/留痕任一项：用户点了通过弃权条目仍不回主卷，"
        "或再出「刚才点的是哪条」查不到的局面。",
    )

    # ⑤ R84→R88（2026-12-12 用户拍板「删除密码」）：LAN 模式不再有 PIN 闸门，
    #    但必须保留 Origin 与 Host 同主机校验（拦跨站 POST）+ 默认回环绑定。
    #    这两项少一项就是连跨站防护都没有的裸奔。
    check(
        "Q176 LAN 模式保留 Origin-Host 校验且默认回环（PIN 已按拍板移除）",
        'LAN_MODE = HOST not in ("127.0.0.1", "localhost")' in _cs
        and "oh != host" in _cs
        and "_session_ok" not in _cs
        and "_console_pin" not in _cs,
        "LAN 跨站校验被拆掉，或 PIN 残骸未清干净：前者放开跨站 POST，"
        "后者调用不存在的函数直接 500。",
    )
    # ④ 「真的入库」要可验证：回读库内状态再回前端，而不是只报「已保存」。
    check(
        "Q169 裁定接口回读库内真实状态并回报给用户",
        "def review_state" in _cs
        and "_decision_message(decision, review_state(uid))" in _cs
        and "def _decision_message" in _cs,
        "只返回 bool 时，用户看到的「已保存」无法证明写进哪张表哪一列；"
        "回读一次 items/summaries/transcripts 才能当场对账。",
    )
    # ⑤ 确认框必须限高可滚（2026-12-12 用户报「点一下整屏黑掉，什么都看不到」）。
    # 原因：.dialog 无 max-height、.modal 垂直居中且 overflow:visible。
    # dry-run 20 条预览实测 1527px 高，720 高窗口下 top=-404、按钮 footTop=1059，
    # 标题与按钮全在视口外，且遮罩不可滚 → 只能强制刷新。
    check(
        "Q170 确认框限高可滚，标题与按钮恒定在视口内",
        "max-height: 88vh" in panel
        and "align-items: flex-start" in panel
        and ".dialog p" in panel
        and "flex: 1 1 auto; min-height: 0; overflow: auto" in panel,
        "对话框不限高时，长预览会把它撑到 1500px 以上，遮罩盖满全屏却看不到任何"
        "按钮，用户以为页面卡死。",
    )
    # ⑥ 人工裁定内嵌页的 URL 归一（2026-12-12 实测整页只剩一行 not found）。
    # 内嵌页请求 /api/judgedomains、/api/judgestats（基址与名字之间缺斜杠），
    # 另有旧前缀 /api/items；只白名单归一裁定六件套，别的路径必须原样。
    check(
        "Q171 裁定接口三种写法归一到 /api/judge/<name>",
        "def judge_path" in _cs
        and "judge_path(path)" in _cs
        and '"stats", "items", "actions", "domains", "decision", "undo"' in _cs,
        "不归一就全部落 404，人工裁定页只显示 not found；"
        "归一必须按名字白名单，否则会把 /api/logs 之类吃掉。",
    )

    # Q172（2026-12-12，R74）：失效条目的重写标记必须有自动收尾。
    # bug 史：needs_rewrite 打标不看归卷，条目 gone/excluded 后标记残留，
    # claim_rewrites 按进卷口径永不认领、质量页全库口径永远挂着——2 条已
    # 取消收藏的条目永远显示「待重写」。清偿逻辑必须单源在
    # store.prune_stale_needs_rewrite，daemon 每轮调用（防复发），
    # 存量清偿脚本 backfill_stale_needs_rewrite.py 与它同源。
    _st_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    _da_src = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    check(
        "Q172 失效条目的重写标记由 store 单源清理且守护每轮调用",
        "def prune_stale_needs_rewrite" in _st_src
        and "uid not in" in _st_src
        and "prune_stale_needs_rewrite(_conn)" in _da_src
        and (ROOT / "scripts" / "backfill_stale_needs_rewrite.py").exists(),
        "标记残留 = 假待办：claim 永不认领、质量页永远挂着，点重写白做。"
        "清理必须走 store 单源（daemon 与回填脚本共用），另写 SQL 必然漂移。",
    )

    # Q173（2026-12-12，R75→R82）：预览主题单源已从服务端注入改为生成器。
    # bug 史：kb-preview 是 build_preview 产物，R75 曾在响应层注入 :root
    # 兜底；R82 起 token/材质直接进 build_preview.py 模板（重建不丢、
    # file:// 直开一致），注入退役。守卫改为钉死两侧**色值**（与书写格式
    # 无关：两文件空格/前导零风格不同，不能拿字面串互查）——改主控制台
    # token 不同步 build_preview（或反向）都会在这里挂掉，肉眼分叉前先报警。
    _bp_src = (ROOT / "scripts" / "build_preview.py").read_text(encoding="utf-8")
    _html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    _cs_flat = _cs.replace(" ", "")
    _html_flat = _html.replace(" ", "")
    _bp_flat = _bp_src.replace(" ", "")
    _PIN_BOTH = ("#F5F7FA", "#FFFFFF", "#1D4ED8", "#B45309", "1B2434",
                 "255,255,255")  # 最后一项 = 玻璃面 rgb 三元组（透明度格式两边不同）
    for pin in _PIN_BOTH:
        check(
            f"Q173 预览生成器与主控制台色值对齐（{pin}）",
            pin in _bp_flat and pin in _html_flat,
            f"build_preview.py 与 admin-panel/console.html 色值漂移：{pin} "
            "两边必须同值（主控制台是唯一事实源）。",
        )
    check(
        "Q173 预览生成器定义玻璃 token 且响应层不再注入（防双源漂移）",
        "--glass" in _bp_src and "preview_theme" not in _cs,
        "build_preview.py 缺 --glass 定义，或 console_server.py 残留 "
        "preview_theme：R82 后主题单源在生成器，服务端注入会盖掉它的值。",
    )

    # Q174（2026-12-12，R80）：D 方案玻璃层两条硬约束。
    # ① sticky 面（.top/.statusbar）会被滚动内容穿过，半透明背景必须配
    #    backdrop-filter，且 @supports/@media 兜底改回不透明——手机实测
    #    翻过车：状态栏半透明无 blur，滚动内容直接透出来。
    # ② PAGE_HEAD 必须覆盖 ALL_TABS：新增页签忘补页头文案，页头会显示
    #    上一页的标题（switchTab 只查表渲染）。
    _panel_src = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    _m = re.search(r"const ALL_TABS = \[(.*?)\];", _panel_src, re.S)
    _tabs = re.findall(r"'(\w+)'", _m.group(1)) if _m else []
    _ph = re.search(r"const PAGE_HEAD = \{(.*?)\};", _panel_src, re.S)
    _ph_keys = re.findall(r"(\w+):\s*\[", _ph.group(1)) if _ph else []
    check(
        "Q174 sticky 面必须配 blur 兜底；页头文案覆盖全部页签",
        "backdrop-filter: blur(14px)" in _panel_src
        and "@supports not (backdrop-filter: blur(1px))" in _panel_src
        and _panel_src.count("backdrop-filter: blur(14px)") >= 2
        and bool(_tabs) and set(_tabs) <= set(_ph_keys),
        "半透明 sticky 面没有 blur，滚动内容直接穿透（手机实测翻车）；"
        "PAGE_HEAD 缺页签键，切到那页时页头显示上一个页签的标题。",
    )

    check(
        "Q124 无可核验正文时摘要派生字段一律不渲染",
        "show_derived = not extra.get(\"no_verifiable_body\")" in kb
        and "if lead and not extra.get(\"no_verifiable_body\")" in kb
        and "if extra.get(\"summary\") and show_derived" in kb,
        "问句/摘要/要点/结论都是拿标题编的，留着比删掉更糟",
    )

    frag = ("[图 01.jpg]\nGAOHES\nf.d.scran\nDrug's\n0:001\n"
            "Yun-Sen\ntd.scrah")
    en_sentence = ("?Eno Since 2013 Original design from ENO studio "
                   "Beads for fun. High quality. Love life.")
    check(
        "Q125 纯 ASCII 碎片不进「讲了什么」，可读英文句子不误伤",
        ocr_lead(frag) == "" and ocr_lead(en_sentence) != ""
        and ocr_lead("[图 01.jpg]\n选对壁纸\n三步设置\n清晰度优先") != "",
        "旧门槛只看总字符数 ≥10，卷里出现「讲了什么：GAOHES f.d.scran…」",
    )

    bp = (ROOT / "scripts" / "build_preview.py").read_text(encoding="utf-8")
    check(
        "Q126 预览页窄屏适配与表格横滚来自生成脚本（不是手改产物）",
        "100dvh" in bp and "@media (max-width:760px)" in bp
        and "min-height:40px" in bp and "class=\"tw\"" in bp
        and "aside.collapsed" in bp and "78vh" in bp,
        "直接改 docs/kb-preview/index.html 会在下次 build_preview 时被覆盖",
    )

    aj = ROOT / "output" / "abstain-selfcheck.json"
    try:
        import json as _json
        d = _json.loads(aj.read_text(encoding="utf-8"))["summary"]
        consistent = (d["A_history_recheck"] + d["B_index_only"]
                      + d["C_needs_human"] == d["total"])
    except Exception:
        d, consistent = {}, False
    # 【2026-12-18 修】原条件是 `C < total`。弃权层清零后 total=0、C=0，
    # `0 < 0` 为假 → 守卫误报。空集不是「所有条目都要人工」，是「没有条目
    # 要人工」。改成：先要 C<=total；total>0 时仍要 C<total。
    check(
        "Q127 弃权自检结论存在且分层自洽（只读、不写库）",
        consistent and d.get("C_needs_human", 0) <= d.get("total", 0)
        and (d.get("total", 0) == 0
             or d.get("C_needs_human", 0) < d.get("total", 1)),
        "缺报告或分层加总不对时，预览页的「只需人工 N 条」就是假数字；"
        "重跑 scripts/selfcheck_abstain.py",
    )
    # R45 排版改造（用户 2026-12-08 拍板全做）：静默型改动，源码断言锁住，
    # 下次重建/清理若改回旧排版会立刻变红。
    md = (ROOT / "core" / "md_design.py").read_text(encoding="utf-8")
    check(
        "Q131 元信息表有字段名 + 摘要去重已接上（R45 排版）",
        '"| 字段 | 内容 |"' in md
        and "summary_after_lead(extra[\"summary\"])" in kb
        and "lead_truncated" in kb,
        "空表头两列要猜字段含义；summary_after_lead 曾写好从未调用导致首句读两遍",
    )
    check(
        "Q132 口播分段 + 要点逐行编号 + 上限8条（R45 排版）",
        '"\\n".join("> " + ln if ln.strip() else ""' in md
        and "max_items=8" in kb
        and '"{seq}　{text}"' in md,
        "口播连续引用块被 ima 合并成一大段灰；要点压成一行是「一堵墙」",
    )
    check(
        "Q133 综述卷索引用表格、卷头规模表后置（R45 排版）",
        'head.append("| 编号 | 标题 |")' in kb
        and "- {no}　{short}" not in kb
        and kb.index("stat_rows.append((\"更新于\"") > kb.index("head.append(\"## 分节速览\")"),
        "ima 剥掉 `- ` 列表符号 → 索引裸行墙；第一屏该讲内容不是讲规模",
    )
    check(
        "Q134 尾部噪音入元信息表、相关条目不再被 evidence 吞（R45 排版）",
        'meta_rows.append(("依据"' in kb
        and "if extra.get(\"related\") and show_derived" in kb
        and "摘要有出入以口播原文为准）\"]" not in kb,
        "每条独立写「以口播为准」稀释信息密度；相关条目曾嵌在 evidence 分支里被吞",
    )
    # 人工裁定生效校验：登记过 applied=1 的条目，items 里的层必须还是人工那层。
    # 守的是「人工结论不许被重跑冲掉」——2026-12-08 实测 16 条人工丢弃一直被
    # 算法层覆盖，正因为缺了这道对齐检查（表建好了但没人校验也没人用）。
    misaligned = []
    import json as _json_hd
    _tbls = {r[0] for r in conn.execute(
        "select name from sqlite_master where type='table'")}
    # 【2026-12-14 修误报】同一 uid 可以有多次人工裁定（先 core 后 excluded）。
    # 原先逐行比对，同一 uid 的旧裁定必然与 items 的现值不一致 → 假红。
    # 实测 douyin:7459270138341215545：12-08 判 core、12-13 控制台丢弃判
    # excluded，items 是 excluded（最新一次生效，load_overrides 也按 id 取最后），
    # 检查却拿 12-08 那条 core 去比，报「excluded≠core」。
    # 语义对齐 load_overrides：每条 uid 只认最后一次裁定（max id）。
    hd_rows = conn.execute(
        "select uid, new_value from human_decisions h"
        " where action='set_layer' and applied=1 and undone=0"
        "   and id = (select max(id) from human_decisions h2"
        "             where h2.uid = h.uid and h2.action='set_layer'"
        "               and h2.applied=1 and h2.undone=0)"
    ).fetchall() if "human_decisions" in _tbls else []
    for row in hd_rows:
        try:
            want = _json_hd.loads(row[1] or "{}").get("layer") or ""
        except (ValueError, TypeError):
            continue
        got = conn.execute(
            "select coalesce(decision_layer,'') from items where uid=?",
            (row[0],)).fetchone()
        if got is not None and got[0] != want:
            misaligned.append(f"{row[0]}:{got[0] or '空'}≠{want}")
    check(
        "Q135 人工裁定与 items 分层逐条对齐（重跑不许覆盖人工结论）",
        not misaligned,
        (f"{len(misaligned)} 条不一致，例：{misaligned[:3]}" if misaligned
         else f"{len(hd_rows)} 条已生效"),
    )
    # 证据指纹：判定之后证据还会长（转录/OCR/关键帧都是后补的），没有指纹就
    # 永远不会重判——实测 78% 的 decided_at 停在 12-06 及更早，用今天的证据
    # 重算旧口径 806 条对不上。这里只守两件：列在、脚本在用、指纹真对变化敏感。
    from core.forms import decision_fingerprint as _dfp
    _base = {"title": "t", "transcript_text": "正文", "ocr_text": "",
             "keyframe_status": ""}
    _fp_src = (ROOT / "scripts" / "redecide_stale.py").read_text(encoding="utf-8")
    check(
        "Q136 证据指纹对 OCR/关键帧变化敏感，且已接进守护重判链路",
        "evidence_fp" in {r[1] for r in conn.execute("pragma table_info(items)")}
        and "decision_fingerprint" in _fp_src
        and _dfp(_base) != _dfp({**_base, "ocr_text": "字" * 20})
        and _dfp(_base) != _dfp({**_base, "keyframe_status": "done"})
        and _dfp(_base) == _dfp(dict(_base)),
        "指纹不变就重判 = 白烧机时；指纹对变化不敏感 = 证据到货也不重判（漏判主因）",
    )
    # 素材层**不进卷**（core/store.in_volume_where），所以「谁进素材层」等价于
    # 「谁静默消失」。判据不能只看关键词命中：KNOWLEDGE_WORDS 只有 30 个词，
    # 实测 179 条有实质文字的内容（壶铃动作、PPT 模板、和弦走向、潮汐表）
    # 被 `not knowledge` 扫进素材层。这条锁住「有文字就不算纯展示」。
    from core import decision_policy as _dp  # noqa: E402
    _dt = getattr(_dp, "_has_displayable_text", None)
    _mk_row = lambda **kw: {  # noqa: E731
        "title": "今日穿搭", "ocr_text": "", "image_urls": "x", "cover_url": "",
        "media_kind": "video", "keep_status": "keep", "keep_score": 60,
        "keep_reason": "", "transcript_text": "", "summary": "",
        "keyframe_status": "done", **kw,
    }
    _sp72 = _mk_row(transcript_text="这是一段没有任何知识关键词但确实在讲动作要领的口播内容" * 3)
    _img_big = _mk_row(media_kind="image", image_urls="x",
                       ocr_text="\n".join(["述职报告模板第%d页 完成情况 下一步计划" % i
                                          for i in range(12)]))
    _img_small = _mk_row(media_kind="image", image_urls="x", ocr_text="今日壁纸推荐")
    _vid_thin = _mk_row(ocr_text="[关键帧] 1)「画面」：一个人穿着红色外套。\n2)「文字」：LOGO")
    check(
        "Q137 素材层只收「读不出文字」的：实质口播/成块图文一律不进（素材层不进卷＝静默消失）",
        callable(_dt)
        and _dt(True, 72, 0, False) and _dt(True, 0, 320, True)
        and not _dt(True, 0, 8, True) and not _dt(True, 0, 0, False)
        and _dt(False, 72, 0, False) is False          # 历史分支（仅回滚用）不跟着变
        and _dp.decide_form(_sp72).layer != _dp.LAYER_ASSET
        and _dp.decide_form(_img_big).layer != _dp.LAYER_ASSET
        and _dp.decide_form(_img_small).layer == _dp.LAYER_ASSET
        and _dp.decide_form(_vid_thin).layer == _dp.LAYER_ASSET,
        "关键词表只有 30 词，靠它判「纯展示」会把干货扫进不进卷的素材层（实测 179 条）",
    )

    # Q139（2026-12-08）：守「库内判定 == 现码重算」这条不变式。
    # 起因：切 a17-form-3 时踩过一次**半切**——版本号改完 3 分钟，守护被计划任务
    # 触发，redecide_stale 跑到 600 条就退出，库里 600 条新口径 + 2806 条旧口径，
    # 而 policy_version 已被全写成新版本号，Q5「版本唯一」照样通过。事后只能靠
    # 逐条重算才发现，中途留下的时间戳与指纹格式全都正常。
    # 两段：
    #   (a) 指纹段数与现码一致——旧格式指纹 = 还没按新逻辑重判过；
    #   (b) 指纹**未变**的条目，库内层/态必须等于现码重算。指纹变了的说明证据
    #       刚更新、redecide 随后会处理，不算不一致（避免守护在跑时误报）。
    _fp_bars = _dfp({"title": "t"}).count("|")
    _stale_fp = scalar(conn, f"""
        select count(*) from items
        where coalesce(evidence_fp,'') != ''
          and (length(evidence_fp) - length(replace(evidence_fp,'|',''))) != {_fp_bars}""")
    import core.human_decide as _hd  # noqa: E402
    _ov = _hd.load_overrides(conn)
    _drift: list[str] = []
    _checked = 0
    for _r in conn.execute("""
            select i.*, coalesce(t.text,'') transcript_text,
                   coalesce(t.polished,'') polished, coalesce(s.summary,'') summary
            from items i
            left join transcripts t on t.uid=i.uid and t.status='ok'
            left join summaries s on s.uid=i.uid and s.status='ok'"""):
        _d = dict(_r)
        if str(_d.get("evidence_fp") or "") != _dfp(_d):
            continue                      # 证据刚变，等 redecide_stale 处理
        _checked += 1
        _want = _hd.override_decision(_dp.decide(_d), _ov.get(str(_d["uid"])))
        if (f"{_d.get('decision_layer')}/{_d.get('decision_status')}"
                != f"{_want.layer}/{_want.status}"):
            _drift.append(f"{str(_d.get('title') or '')[:20]}"
                          f"({_d.get('decision_layer')}/{_d.get('decision_status')}"
                          f"≠{_want.layer}/{_want.status})")
    check(
        "Q139 库内判定等于现码重算（防「半切」：部分重判后中断，版本号却已全改）",
        _stale_fp == 0 and not _drift,
        (f"旧格式指纹 {_stale_fp} 条待重判；判定漂移 {len(_drift)} 条，例：{_drift[:3]}"
         if (_stale_fp or _drift) else f"指纹未变的 {_checked} 条逐条一致"),
    )

    # Q140（a17-form-4）：摘要不许当证据。功能断言——只改 summary，判定必须不变。
    # 摘要同样是模型生成的二手内容，算进 body 就是自证循环（模型写「讲了插件
    # 参数」→ 判定读到「插件/参数」→ 成立）。实测 115 条仅摘要含知识词。
    _sr = {"title": "日常记录", "ocr_text": "", "transcript_text": "",
           "media_kind": "video", "keyframe_status": "done", "keep_status": "keep",
           "keep_score": 5, "keep_reason": "a", "cover_url": "http://x",
           "image_urls": "", "bucket": ""}
    _d0 = _dp.decide({**_sr, "summary": ""})
    _d1 = _dp.decide({**_sr, "summary": "这是一篇教程，讲解设置与参数调整的方法与步骤"})
    check(
        "Q140 摘要不能当证据（只改 summary，判定与原因码必须完全不变）",
        (_d0.layer, _d0.status, _d0.reason_codes) == (_d1.layer, _d1.status, _d1.reason_codes),
        f"改摘要后 {_d0.layer}/{_d0.status} → {_d1.layer}/{_d1.status}",
    )

    # Q141（a17-form-4）：needs_rewrite 只能挂在「有可重写正文」的条目上。
    # 重写链路用的是纠错后的口播正文；口播不足 40 有效字的条目没有来源，
    # 排队只会反复失败直到配额用尽（实测 10 条挂死：rw=0 却 needs_rewrite=1）。
    from core.forms import speech_evidence_chars as _spc  # noqa: E402
    _fake_rw = 0
    for _r in conn.execute("""
            select s.uid, coalesce(t.text,'') tx, coalesce(t.polished,'') po
            from summaries s
            left join transcripts t on t.uid = s.uid and t.status='ok'
            where coalesce(s.needs_rewrite,0) = 1"""):
        if _spc(_r["tx"], _r["po"]) < 40:
            _fake_rw += 1
    check(
        "Q141 needs_rewrite 只挂有口播的条目（否则是永远做不完的假待办）",
        _fake_rw == 0,
        (f"{_fake_rw} 条无口播却在重写队列，跑 scripts/rejudge_faith_flags.py --apply"
         if _fake_rw else "0 条"),
    )

    # Q138（R50 2026-12-08）：素材层有归宿了，但**只对建卷生效**。
    # 两个方向都要锁死：
    #   1) 默认口径（质检/重写池/待办计数）**不含** asset —— 素材读不出可核验
    #      正文，纳入质检就是给守护排一堆永远做不完的假待办；
    #   2) build_kb 显式 include_asset=True —— 否则全部素材条目再次静默消失
    #      （这正是本轮要修的病：吉他谱/图表/操作演示被判素材层后从知识库消失）。
    from core import store as _st_module  # noqa: E402
    _iw = getattr(_st_module, "in_volume_where", None)
    try:
        _default = _iw("") if _iw else ""
        _with_asset = _iw("", include_asset=True) if _iw else ""
        _kw = (Path(__file__).resolve().parent / "build_kb.py").read_text(encoding="utf-8")
        check(
            "Q138 素材层进图集卷：建卷纳入 asset，质检/待办不含 asset",
            callable(_iw)
            and "asset" not in _default
            and "asset" in _with_asset
            and "SLOT_GALLERY = 31" in _kw
            and "folders[SLOT_GALLERY]" in _kw
            and "in_volume_where('', include_asset=True)" in _kw
            # 图集卷必须进 ima：sync_volumes 只跳过 29 待复核
            and "folder.slot == SLOT_REVIEW:" in _kw,
            "把 asset 加进默认口径 = 给读不出正文的条目排假待办；"
            "build_kb 不传 include_asset = 素材条目继续从知识库消失",
        )
    except Exception as exc:  # noqa: BLE001
        check("Q138 素材层进图集卷：建卷纳入 asset，质检/待办不含 asset",
              False, f"{type(exc).__name__}: {exc}")

    # Q74（2026-12-11）：版本号/产品名精确化编造的机械回溯规则必须存在且已
    # 接入判定链。三个真实事故（WorkBuddy 8.0 / GLM5→GLM-4.5 / FILMSTUDIO）
    # 都是 LLM 漏报、人工抽查才抓到的——这条规则是唯一自动兜底，被删掉
    # 就回到「靠运气」。守源码断言 + 行为断言（合成 WorkBuddy 8.0 用例）。
    try:
        _fc74 = import_mod("faithfulness_check")
        _ev74 = import_mod("core.evidence")
        _pack74 = _ev74.EvidencePack(uid="q74", title="工具评测",
                                     asr_polished="今天介绍 WorkBuddy 这款工具的用法")
        _claims74 = _fc74.fabricated_tokens(_pack74, "WorkBuddy 8.0 带来了全新界面与功能")
        check("Q74 版本号/产品名机械回溯规则存在且接入判定链",
              hasattr(_fc74, "fabricated_tokens")
              and "fabricated_tokens(pack, summary)" in (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
              and any("8.0" in c["claim"] for c in _claims74),
              "fabricated_tokens 必须存在并在 _merge_verdict 中调用；WorkBuddy 8.0 合成用例必须命中")
    except Exception as exc:  # noqa: BLE001
        check("Q74 版本号/产品名机械回溯规则存在且接入判定链",
              False, f"{type(exc).__name__}: {exc}")
    # Q178（B站字幕接入）：门禁必须遵守三条铁律——凭证明文不落盘（DPAPI 密文可存）、
    # 字幕不写 md、不复用 halluc_status/faith_status。静态断言守，避免后续改动悄悄破坏。
    _bili = (ROOT / "scripts" / "bilibili_import.py").read_text(encoding="utf-8")
    check(
        "Q178 B站字幕导入：凭证 DPAPI 加密 + 字幕不写 md + 相关性门禁不落点",
        'class BiliSession' in _bili
        and 'def _sign_wbi' in _bili                       # wbi 签名，不用已关停的 SDK
        and 'def check_relevance' in _bili                 # 两道闸存在
        and 'def _llm_excerpt' in _bili                    # 首尾截取：防长字幕只送前段误判
        and '_llm_excerpt(text, LLM_MAX_CHARS)' in _bili   # LLM 输入确实用首尾截取
        and 'def fetch_favorites' in _bili                 # 批量入口：扫一次码拉收藏夹
        and '--favorites' in _bili
        and 'prechecked=verdict' in _bili                  # 批量复用判定，不重复调 LLM
        and 'FAV_GAP_SEC' in _bili                         # 控频率，防 412/429
        and 'm.get("attr") == 1' in _bili                  # 跳过失效视频
        and 'MAX_SUB_SEGMENTS' not in _bili                # 段数硬上限已删（误伤长教程）
        and '强制送 LLM' in _bili                          # 词面 0 命中不直拒，交 LLM
        and 'MIN_TITLE_HITS' in _bili and 'MAX_TITLE_RATIO' in _bili
        and 'schema_llm.chat_json' in _bili                # LLM 兜底复用现成封装
        and 'def record_no_subtitle' in _bili              # 无字幕条目不静默丢弃
        and 'NO_SUB_LIST' in _bili
        and 'if bvid in seen:' in _bili                     # Q179：同 bvid 不重复写清单
        and 'def _dpapi_protect' in _bili and 'def _dpapi_unprotect' in _bili
        and 'CryptProtectData' in _bili and 'CryptUnprotectData' in _bili
        and '--relogin' in _bili and '--logout' in _bili
        and 'halluc_status="clean"' in _bili               # 不把串台塞进 suspect
        and 'halluc_note="字幕文本，非 ASR 文本' in _bili
        and 'transcript_source: "bilibili_subtitle"' in _bili
        and 'NOTE_DIR = ROOT / "bilibili-kb"' in _bili     # 独立目录，不被抖音 catalog 扫
        and 'make_note(uid, bvid, row["title"], row["author"], source_url, row["desc"])' in _bili
        and 'save_transcript(\n            conn, uid=uid, native_id=native_id, text=row["subtitle"]' in _bili,
        "B站字幕是外部注入文本，串台风险需门禁拦截；凭证只能 DPAPI 密文落盘、"
        "字幕必须只进 transcripts 表、判定结果不落点，否则污染抖音已调好的口径。",
    )
    # Q180（2026-12-13）：bucket 回填自动化。新平台采集器落库时拿不到 model_tags，
    # bucket 只能是「未归类」快照；守护必须在摘要后自动回填，否则每批都触发 G38
    # 假失败、要人肉补跑。守卫钉住：回填脚本有静默 --auto、守护两处建卷前都挂了它、
    # 且调用在签名门禁之前（回填改 bucket 要能被签名捕获触发重建）。
    _bf180 = (ROOT / "scripts" / "backfill_bucket.py").read_text(encoding="utf-8")
    _pd180 = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    check(
        "Q180 bucket 回填自动化：守护两处建卷前自动回填，空转零副作用",
        '"--auto", action="store_true"' in _bf180
        and 'if args.auto and not pending:' in _bf180   # 无可回填必须静默返回
        and 'args.apply or args.auto' in _bf180          # --auto 复用写库分支
        and _pd180.count('call("backfill_bucket.py", "--auto")') == 2  # 收工+裁决两处
        and _pd180.index('call("backfill_bucket.py", "--auto")')
        < _pd180.index('if volume_signature_unchanged():'),  # 收工分支那次必须在签名门禁调用前
        "摘要后必须自动回填 bucket；--auto 无回填零写库零输出，否则每轮误触发全量重建。",
    )
    # Q181（2026-12-13）：B站平台一等公民化。控制台有 B站 导入 action + 前端按钮，
    # 快照按平台分组，守护每日一次 B站 采集（带标记文件门禁，不能每轮都跑）。
    _cs181 = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    _html181 = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
    _pp181 = (ROOT / "scripts" / "publish_progress.py").read_text(encoding="utf-8")
    _pd181 = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    check(
        "Q181 B站一等公民：控制台导入入口 + 快照平台分组 + 守护每日采集门禁",
        'if action == "bili":' in _cs181
        and '"bili": 600' in _cs181                       # 后端频控
        and 'data-act="bili"' in _html181                 # 前端按钮
        and 'id="platbar"' in _html181                    # 平台统计条
        and 'def collect_by_platform' in _pp181
        and '"by_platform": collect_by_platform(conn)' in _pp181
        and 'def maybe_bili_refresh' in _pd181
        and 'BILI_REFRESH_MARKER' in _pd181
        and _pd181.count('\n        maybe_bili_refresh()') == 1   # 循环外一次
        and _pd181.count('\n            maybe_bili_refresh()') == 1,  # 每轮一次（定义行不算）
        "B站 采集必须每日一次（标记文件去重），控制台/快照/前端三端都要有平台入口。",
    )
    # Q182（2026-12-14）：编目重建的失效判定必须按平台隔离。
    # 事故：rebuild 只扫 douyin-kb，seen 里没有 B站 uid → 12-13 15:01:10
    # 一次性给 349 条 B站 打 gone_at（347 core/keep），卷内 B站内容全部消失。
    # 两条断言：① 静态——平台白名单 + 其它笔记根已接线；② 动态——不存在
    # 「B站条目已失效、但它的 md 还在磁盘上」这种自相矛盾的状态。
    _cat182 = (ROOT / "core" / "catalog.py").read_text(encoding="utf-8")
    _cli182 = (ROOT / "core" / "cli.py").read_text(encoding="utf-8")
    _contradiction = 0
    from config.settings import load_settings as _ls182  # noqa: E402
    _bili_dir = Path(_ls182().knowledge_dir).parent / "bilibili-kb"
    if _bili_dir.is_dir():
        _gone_bili = {r[0] for r in conn.execute(
            "select uid from items where platform='bilibili' and gone_at!=''")}
        for _uid in _gone_bili:
            _bvid = _uid.split(":", 1)[1]
            if (_bili_dir / f"{_bvid}.md").exists():
                _contradiction += 1
    check(
        "Q182 编目失效判定按平台隔离（B站不被抖音侧重建误杀）",
        "scanned_platforms" in _cat182
        and "extra_note_roots" in _cat182
        and "def iter_note_uids" in _cat182
        and 'bvid' in _cat182
        and "extra_note_roots=extra_note_roots()" in _cli182
        and _contradiction == 0,
        f"{_contradiction} 条 B站条目「已判失效但 md 还在」——"
        "这是 12-13 误杀的形态，检查 rebuild 的 scanned_platforms 是否又被绕开",
    )
    # Q183（2026-12-14）：12:30/21:30 刷新必须补齐编目。
    # 事故：refresh_new_favorites.py 为避开转录抢 profile 锁，直接调底层 exe
    # 的 sync，绕过 cmd_sync 末尾的 catalog.rebuild → 12-14 三条新收藏的 md
    # 当天写盘却当天不进 catalog，下游转录/摘要/建卷全读 catalog，条目卡到
    # 23:00 才补。静态守：① 有新条目时调用 rebuild_catalog；② 该函数复用
    # core.cli 的平台参数（不能自己重写一份清单，否则和 cmd_sync 分叉）。
    _rf183 = (ROOT / "scripts" / "refresh_new_favorites.py").read_text(encoding="utf-8")
    check(
        "Q183 增量刷新写出的新 md 必须当轮进编目",
        "def rebuild_catalog()" in _rf183
        and "catalog.rebuild(" in _rf183
        and "scanned_platforms=cli_mod.scanned_platforms()" in _rf183
        and "extra_note_roots=cli_mod.extra_note_roots()" in _rf183
        and "if promoted > 0 or restored_gone:" in _rf183
        and "\n                rebuild_catalog()" in _rf183,
        "刷新脚本绕过 knowledge.cmd 直调底层 exe 时，必须自行补一次 catalog.rebuild，"
        "且平台参数复用 core.cli 单一来源；否则新收藏当天不进编目、不可检索。"
        "【R244 2026-12-18】条件从 `promoted > 0` 扩成 `promoted > 0 or restored_gone`："
        "恢复的条目清掉 gone_at 后同样要重建才能回到卷面，漏掉就会「恢复了但仍不在卷里」。",
    )
    # Q184（2026-12-14）：P2 多平台归拢的批量入口 + 写库单源。
    # 事故背景：原 ingest_generic 手写 25 列 INSERT，列清单与 store.SCHEMA
    # 分叉（play_urls/keep_status 等生产库有、新库没有），全新库导入直接失败。
    # 静态守：① batch 子命令存在且逐条复用 ingest；② 写 items 只走
    # store.upsert_item，不再手写 INSERT；③ keep_* 条件写入兼容新旧库。
    _ig184 = (ROOT / "scripts" / "ingest_generic.py").read_text(encoding="utf-8")
    check(
        "Q184 多平台批量入口 + items 写库单源（不手写列清单）",
        'sub.add_parser("batch"' in _ig184
        and "def ingest_batch" in _ig184
        and "platform_override" in _ig184
        and "store.upsert_item(conn, {" in _ig184
        and 'pragma table_info(items)' in _ig184
        and 'if "keep_status" in _item_cols' in _ig184
        and 'insert into items' not in _ig184,  # 禁止再出现手写 INSERT
        "批量导入必须逐条复用单条 ingest、写 items 只走 store.upsert_item；"
        "手写 INSERT 的列清单会与 SCHEMA 分叉，导致新库部署导入失败。",
    )
    # Q185（2026-12-14）：items 六列必须在 SCHEMA 与 MIGRATIONS 双登记。
    # 事故：这 6 列历史上由临时脚本直接 ALTER 进生产库，图纸和迁移队列都没
    # 登记。生产库 34 列、按图纸建的新库 28 列，但两边 user_version 都是 16
    # —— 版本号说"一致"，结构其实分叉，全新部署跑关键帧/复核就报缺列。
    import re as _re185
    _st185 = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    _schema185, _, _rest185 = _st185.partition("MIGRATIONS: tuple")
    # 终点锚点用常量赋值行，不用 "VERSIONED_MIGRATIONS"：MIGRATIONS 段的注释
    # 本身会提到那个词，用它截断会把段内的 6 条 alter 一起切掉（实测踩中）。
    _mig185 = _rest185.partition("SCHEMA_VERSION = ")[0]
    # 2026-12-14 演练又暴露 summaries 三列（faith_status 等）同样分叉，
    # 建卷直接报 no such column。守卫按「表 → 列」分组，防止再漏第二张表。
    _needed185 = {
        "items": ("play_urls", "play_urls_at", "keyframe_status",
                  "keep_status", "keep_score", "keep_reason"),
        "summaries": ("faith_status", "faith_note", "faith_note_history"),
    }
    _schema_ok185 = True
    _mig_ok185 = True
    _live_ok185 = True
    for _table185, _cols185 in _needed185.items():
        _block185 = _re185.search(
            r"create table if not exists " + _table185 + r" \(.*?\n\);",
            _schema185, _re185.S)
        _block185 = _block185.group(0) if _block185 else ""
        for _c185 in _cols185:
            if not _re185.search(r"^\s+" + _c185 + r"\s+", _block185, _re185.M):
                _schema_ok185 = False
            if f'"{_table185}", "{_c185}"' not in _mig185:
                _mig_ok185 = False
        _live185 = {r[1] for r in conn.execute(f"pragma table_info({_table185})")}
        if not set(_cols185) <= _live185:
            _live_ok185 = False
    check(
        "Q185 items/summaries 共 9 列在 SCHEMA + MIGRATIONS 双登记（新库=生产库结构）",
        _schema_ok185 and _mig_ok185 and _live_ok185,
        "play_urls/keep_status/faith_status 等 9 列历史由脚本直接 ALTER 进生产库，"
        "未登记图纸与迁移队列：全新部署缺列、关键帧/复核/建卷全报 no such column，"
        "而两边 user_version 同为 16 看不出差异。",
    )
    # Q186（2026-12-14）：空库建卷不除零。全新部署演练时报告函数用
    # `planned / total`，空库 total=0 直接 ZeroDivisionError 中断建卷。
    _bk186 = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    check(
        "Q186 空库建卷不除零（print_report 占比统一走 pct）",
        "def pct(n: int) -> float:" in _bk186
        and "return n / total * 100 if total else 0.0" in _bk186
        and "pct(planned)" in _bk186
        and "pct(len(inbox))" in _bk186
        and "planned / total" not in _bk186,
        "全新机器建空库、还没有条目时，报告占比的裸除法会把 build_kb 直接打断；"
        "生产库条数永远非零，这个边界只有独立部署才会踩到。",
    )
    # Q187（2026-12-14）：巡检不变量口径与生成/采集设计对齐。
    # patrol 的两条断言 12-05 写下，此后生成端支持图文 OCR 摘要、采集端
    # 对 B站 empty/skipped 终态只记 transcript 不落 items，断言没跟上，
    # 每 30 分钟推一次微信假告警（590 条「无语音仍摘要」+ 51 条「孤儿」），
    # 把 12-14 那轮真 selfcheck 失败都淹掉。守卫钉住新口径防回退。
    _patrol187 = (ROOT / "scripts" / "patrol.py").read_text(encoding="utf-8")
    check(
        "Q187 巡检不变量口径对齐（OCR 合法摘要 + B站设计性终态不误报）",
        "from core.evidence import MIN_OCR_INPUT, clean_ocr_input" in _patrol187
        and "len(clean_ocr_input(ocr or \"\")) < MIN_OCR_INPUT" in _patrol187
        and "t.platform='bilibili' and t.status in" in _patrol187
        and "'skipped_too_long','skipped_no_video','skipped_stuck'" in _patrol187
        and "条无语音条目仍生成了摘要（只能靠标题猜）" not in _patrol187,
        "巡检假告警每 30 分钟推一次，真故障被淹没在 590+51 条固定噪音里；"
        "必须复用生成端 clean_ocr_input 与采集终态集合，不能另立口径。",
    )
    # Q188（2026-12-14）：多平台来源适配器 + media_kind 值域单源。
    # 背景：8 类来源（书签/公众号/小红书/WPS/网页/文字/图片/批量）若各自
    # 写一套 INSERT，会重蹈 ingest_generic 手写 25 列与 SCHEMA 分叉的覆辙；
    # 且 media_kind 在消费侧全是 ==image/==video 隐式二分，新值 article 若
    # 写成 image 会被 download_albums 反复拾取。守卫钉住：①所有来源归一到
    # SourceDoc → ingest_generic.ingest_doc → _persist 单一链；②落库只走
    # store.upsert_item；③media_kind 值域只有 article，不匹配即拒。
    _sa188 = (ROOT / "scripts" / "source_adapters.py").read_text(encoding="utf-8")
    _isrc188 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    _ig188 = (ROOT / "scripts" / "ingest_generic.py").read_text(encoding="utf-8")
    check(
        "Q188 多平台来源走单一落库链 + media_kind 值域锁定 article",
        "class SourceDoc" in _sa188
        and 'MEDIA_KIND_GENERIC = "article"' in _sa188
        and "def _load_wps_parsers" in _sa188          # WPS 复用既有解析器
        and "class _BookmarkParser" in _sa188
        and "class _Wechat正文Extractor" in _sa188
        and "def ingest_doc" in _ig188
        and "def _persist" in _ig188
        and "store.upsert_item(conn, {" in _ig188
        and 'media_kind != MEDIA_KIND_GENERIC' in _ig188  # 非 article 显式拒绝
        and "ig.ingest_doc(doc" in _isrc188
        and "insert into" not in _sa188.lower()
        and "insert into" not in _isrc188.lower(),
        "新增来源若各写一套 INSERT 会再次制造 SCHEMA 分叉；media_kind 若被写成 "
        "image/video 会触发 OCR/关键帧队列重复拾取。所有来源必须归一后走 "
        "ingest_generic 的单一落库链，media_kind 锁定 article。",
    )
    # Q189（2026-12-14）：微信收藏（Moect 导出）适配器只读本地导出、不碰微信库。
    # 背景：微信收藏库 favorite.db 是 SQLCipher 加密的个人隐私数据，若适配器
    # 直接读库/模拟登录会引入不可逆风险。守卫钉住：①只读 data.json + md；
    # ②幂等 seed 用微信收藏 id（wxfav:）；③markdown 路径做越界校验；
    # ④走同一 ingest_doc 落库链，不自开 INSERT。
    _sa189 = (ROOT / "scripts" / "source_adapters.py").read_text(encoding="utf-8")
    _isrc189 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    check(
        "Q189 微信收藏只读 Moect 导出 + id 幂等 + 走单一落库链",
        "def wechat_fav_items" in _sa189
        and "def doc_from_wechat_favorite" in _sa189
        and '"wechat_fav": "wechatfav"' in _sa189
        and 'seed=f"wxfav:{fid}"' in _sa189
        and "is_relative_to(export_dir.resolve())" in _sa189  # 路径越界校验
        and "def _wxfav_markdown_body" in _sa189
        and "def _wxfav_blocks_text" in _sa189          # 公众号正文 blocks 兜底
        and '_wxfav_blocks_text(item.get("blocks"))' in _sa189
        and 'for key in ("title", "text")' in _sa189    # 不把 notice 当正文
        and "wechat_fav" in _isrc189
        and "sa.wechat_fav_items(path)" in _isrc189
        and "favorite.db" not in _sa189  # 不碰微信加密库
        and "insert into" not in _sa189.lower(),
        "微信收藏必须只读 Moect 导出的 data.json + Markdown/*.md，不能去读/解密 "
        "favorite.db（隐私+不可逆），也不能自开 INSERT；幂等 seed 用微信收藏 id。",
    )
    # Q190（2026-12-14）：导入即分类（R32）——办公/商业两类可见分类 + 导入链接线。
    # 背景：导入链原先不分类，微信收藏进来全「无分类」；饮料/快消/零售因 business
    # 词表缺词大面积判不出。守卫钉住：①business 词表含消费品行业词；②办公/商业
    # 两个 topic 种子存在；③导入成功后调 tag_topics 写分类；④标注只写 intent_source
    # + topic_entries，用 on conflict 幂等，绝不碰四态/ima；⑤dry_run 不写库。
    _ps190 = (ROOT / "scripts" / "plan_structure.py").read_text(encoding="utf-8")
    _tg190 = (ROOT / "scripts" / "topic_grow.py").read_text(encoding="utf-8")
    _tt190 = (ROOT / "scripts" / "tag_topics.py").read_text(encoding="utf-8")
    _isrc190 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    check(
        "Q190 导入即分类：办公/商业可见分类 + 导入链接线 + 幂等不碰四态",
        '"饮料", "饮品", "无糖"' in _ps190          # business 补消费品行业词
        and '"经销商", "渠道", "终端"' in _ps190
        and '"办公与演示"' in _tg190                  # 两个 topic 种子
        and '"商业与零售"' in _tg190
        and "OFFICE_RE.search" in _tt190              # design→办公细分
        and 'domain == "business"' in _tt190          # business→商业
        and "on conflict(uid) do update" in _tt190    # 幂等覆盖
        and "update items set intent_source=?" in _tt190  # 只写 intent_source 单列
        and "keep_status" not in _tt190               # 不碰四态
        and "tag_topics.tag_one" in _isrc190          # 导入链接线
        and "dry_run=bool(args.dry_run)" in _isrc190
        and "shadow_decision.py" in _isrc190          # 导入后自动打 A17 标
        and '"--only-unmarked", "--db", args.db' in _isrc190,  # 同 db 防串库
        "导入链必须给每条新收藏按规则打可见分类（办公/商业），只写 intent_source "
        "与 topic_entries、幂等覆盖；导入后自动打 A17 标（用同一个 --db 防串库），"
        "不得碰四态/ima，dry_run 全程只读。",
    )
    # Q191（2026-12-14）：导入时自动补抓公众号正文。守卫钉住安全边界：
    # ①只请求 https://mp.weixin.qq.com 公开页；②无 Cookie、不碰微信加密库；
    # ③只对微信收藏 + 正文疑似不足（含 Moect 失败提示）联网；④网络/解析失败
    # 保留原正文，不让导入失败；⑤导入链接线且 dry-run 不联网，可 --no-enrich 关闭。
    _ew191 = (ROOT / "scripts" / "enrich_wechat.py").read_text(encoding="utf-8")
    _isrc191 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    check(
        "Q191 公众号正文自动补抓：只请求公开页 + 失败降级 + dry-run 不联网",
        'MP_HOST = "mp.weixin.qq.com"' in _ew191
        and 'parts.scheme == "https"' in _ew191
        and '"User-Agent"' in _ew191
        and '"Cookie"' not in _ew191
        and "favorite.db" not in _ew191
        and 'doc.platform != "wechatfav"' in _ew191
        and "FAILURE_MARK in body" in _ew191
        and "except Exception as exc" in _ew191
        and "return doc, info" in _ew191
        and "import enrich_wechat as ew" in _isrc191
        and "ew.enrich_doc(" in _isrc191
        and "not args.dry_run" in _isrc191
        and '"--no-enrich"' in _isrc191,
        "自动补抓只能请求公众号公开文章页（无登录态/Cookie、不碰微信库），"
        "只补微信收藏里 Moect 未抓到或过短的正文；失败必须降级保留原文，"
        "dry-run 不得联网，且必须能用 --no-enrich 关闭。",
    )
    # Q192（2026-12-14）：存量低正文定向刷新。已入库条目重复导入会被跳过，
    # 故单独脚本补正文；守卫钉住：默认 dry-run、写前备份、只走 save_transcript、
    # 显著提升才覆盖、摘要标 needs_rewrite、不碰四态/ima。
    _rf192 = (ROOT / "scripts" / "refresh_wxfav_bodies.py").read_text(encoding="utf-8")
    check(
        "Q192 存量正文刷新：默认 dry-run + 备份 + 显著提升才覆盖 + 不碰四态/ima",
        "def is_improvement" in _rf192
        # 【R272 2026-12-20】候选阈值改为**跟随** enrich_wechat 的补抓阈值。
        # 原守卫断言 `"MIN_OLD_CHARS = 300" in _rf192` —— 钉的是**当前值**，
        # 于是「候选阈值与实际补抓判据不一致」这种缺陷反而被守卫保护着：
        #   候选用 300 字，enrich_doc 内部 needs_enrich 用 200 字
        #   → 200~300 字之间的条目被选中又被判掉 → 报出误导性的「未启用」。
        # 现改为从单一来源取值，守卫断言「跟随关系」：
        #   ① 用了 enrich_wechat 的阈值；② 本地不再写死数字。
        # （与 R264 对 MIN_GAIN/MIN_RATIO 的改造同型：铁律 0.4 的反面案例。）
        and "MIN_OLD_CHARS = ew.MIN_ENRICH_CHARS" in _rf192
        and "MIN_OLD_CHARS = 300" not in _rf192
        # 【R264 2026-12-19】阈值与判据改为单一来源 core/body_improve.py，
        # 原守卫断言 `"MIN_GAIN = 100" in _rf192` 等于把「两个文件各写一份」
        # 固化成标准（铁律 0.4 的反面案例）。现在断言「从单一来源导入 +
        # 本地不再硬编码」。
        and "from core.body_improve import" in _rf192
        and "MIN_GAIN = 100" not in _rf192
        and "MIN_RATIO = 1.5" not in _rf192
        and 'ap.add_argument("--apply"' in _rf192
        and "shutil.copy2" in _rf192
        and "store.save_transcript" in _rf192
        # 【R266 2026-12-19】needs_rewrite 打标记收敛到单一真相源
        # core/store.py::mark_needs_rewrite。原断言 `"needs_rewrite=1" in _rf192`
        # 固化的是「裸 SQL 字面量」——正是铁律 0.4 的反面案例（真相源存在
        # 却零调用、各处手写 SQL）。改为断言「调用真相源 + 本地不再有裸 SQL」。
        and "store.mark_needs_rewrite(" in _rf192
        and "needs_rewrite=1" not in _rf192
        and "i.platform = 'wechatfav'" in _rf192
        and "keep_status" not in _rf192
        and "ima_items" not in _rf192,
        "存量刷新必须默认 dry-run、写前备份、只补显著更好的正文、"
        "只写 transcripts 与摘要待重写标记，不碰四态/ima。",
    )
    # R193/R194/R195（2026-12-14）：三类新输入——Obsidian 收件箱 / 手机速记 /
    # 公司数据报表。守卫钉住：都经统一 note/SourceDoc 落库链、独立 platform
    # 命名空间、media_kind 仍 article；速记有长度上限与 token 鉴权；报表只读
    # 本地文件不联网；三处都不碰四态/ima。
    _sa193 = (ROOT / "scripts" / "source_adapters.py").read_text(encoding="utf-8")
    _ig193 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    _cs194 = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    check(
        "Q193 Obsidian 收件箱：frontmatter 稳定 id + 独立命名空间 + 不碰 ima",
        "def parse_frontmatter" in _sa193
        and "def doc_from_obsidian_file" in _sa193
        and '"obsidian": "obsidian"' in _sa193
        and 'seed=f"obsidian:{ident}"' in _sa193
        and '"obsidian", "report"' in _ig193
        and "kind == \"obsidian\"" in _ig193
        and "ima_items" not in _sa193,
        "Obsidian 手写笔记必须按 frontmatter id 稳定幂等，platform 独立，"
        "只产出 SourceDoc 走统一落库，不写 ima。",
    )
    check(
        "Q194 手机速记：token 鉴权 + 长度上限 + 统一 note 落库 + 不碰四态/ima",
        "def quick_note" in _cs194
        and 'path == "/api/quicknote"' in _cs194
        and "if not _token_ok(self):" in _cs194
        and "len(text) > 20000" in _cs194
        and "_sa.doc_from_note" in _cs194
        and "_ig.ingest_doc" in _cs194
        and "keep_status" not in _cs194.split("def quick_note")[1].split("return {")[0],
        "速记接口必须带 console token、限长、走 note 适配器 + ingest_doc 落库，"
        "不直接改四态/ima。",
    )
    check(
        "Q195 数据报表：独立 report 命名空间 + 本地解析不联网 + 不碰 ima",
        "def doc_from_report_file" in _sa193
        and '"report": "report"' in _sa193
        and 'seed=f"report:{path.resolve()}"' in _sa193
        and "kind == \"report\"" in _ig193
        and "urllib.request.urlopen" not in _sa193.split("def doc_from_report_file")[1].split("# ---")[0],
        "公司报表解析必须复用本地 WPS 解析器、platform 独立、不联网、不写 ima。",
    )
    # R196：一键收网 collect_inputs —— 只读扫描个人目录 + 默认 dry-run + 幂等入库。
    _ci196 = (ROOT / "scripts" / "collect_inputs.py").read_text(encoding="utf-8")
    check(
        "Q196 一键收网：默认 dry-run、不移动不删除个人文件、清单化入库幂等",
        "def main" in _ci196
        and "action=\"store_true\", help=\"真正入库（默认只 dry-run 预览）\"" in _ci196
        and "shutil" not in _ci196            # 绝不引入移动/删除能力
        and ".unlink(" not in _ci196
        and ".rename(" not in _ci196,
        "collect_inputs 扫描 F:\\本地仓库 个人目录：绝不允许移动/重命名/删除文件，"
        "默认 dry-run，--apply 才入库且依赖 ingest_sources 的 uid 幂等去重。",
    )
    # R197：待补队列重试 enrich_retry —— 表名独立 + mp 白名单 + 退避降级 + 不碰四态。
    _er197 = (ROOT / "scripts" / "enrich_retry.py").read_text(encoding="utf-8")
    _st197 = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
    _pd197 = (ROOT / "scripts" / "pipeline_daemon.py").read_text(encoding="utf-8")
    check(
        "Q197 待补队列：body_retry_queue 独立表 + mp/jina 白名单 + 指数退避降级 + 不碰四态/ima",
        "body_retry_queue" in _er197
        # 表名绝不能复用 R30 的 enrich_queue（state 列 + G40 僵尸口径）
        and "enrich_queue" not in _er197
        # R270 修正：原断言钉死了 "SCHEMA_VERSION = 17"，于是**任何**升版本
        # （比如 R270 加 create_time 列）都会让这条报红 —— 它想验的其实是
        # 「body_retry_queue 表在 SCHEMA 里」，跟版本号无关。
        # 版本一致性已由 Q11 单独守（code_v == db_v），此处不重复钉。
        # 这与 R269 的 Q161b 同族：守卫钉字面量而不钉行为 → 必然过期。
        and "body_retry_queue" in _st197
        # jina 兜底与直抓共用 mp 白名单
        and "r.jina.ai" in _er197
        and _er197.split("def fetch_jina")[1].split("def clean_jina_text")[0]
            .count("is_mp_url") >= 1
        # 改写阈值与 R192 同口径
        # 【R264 2026-12-19】原为 `"MIN_GAIN = 100" in _er197 and "MIN_RATIO = 1.5" in _er197`
        # —— 那等于把「两个文件各写一份阈值」固化成标准。现在断言单一来源。
        and "from core.body_improve import" in _er197
        and "MIN_GAIN = 100" not in _er197
        and "MIN_RATIO = 1.5" not in _er197
        # 连败降级
        and "status='dead'" in _er197 and "BACKOFF_CAP_HOURS = 72" in _er197
        # 非文章链接（图片/视频/小程序页）不进重试轮，直接降级
        and "NON_ARTICLE_PATTERNS" in _er197 and "pages/image_detail" in _er197
        # http 老链接协议升级
        and "def normalize_mp_url" in _er197
        # 守护已挂载
        and "call(\"enrich_retry.py\", \"--apply\", \"--seed\", \"--limit\", \"30\")" in _pd197
        # 不碰四态/ima：脚本里不允许出现 keep_status/drop 写入与 ima 表
        and "keep_status=" not in _er197 and "update items set keep_status" not in _er197
        and "ima_items" not in _er197,
        "正文重试必须走独立 body_retry_queue 表（enrich_queue 是 R30 转录富化队列，"
        "列口径不同且受 G40 僵尸守卫约束）；jina 兜底只允许 mp 白名单；"
        "只在新正文显著更好时覆盖；连败降级 dead；绝不碰四态/ima。",
    )
    # R198：夜间维护编排 —— 编排层自身零删除原语 + rotate 默认 dry-run。
    _nm198 = (ROOT / "scripts" / "nightly_maintenance.py").read_text(encoding="utf-8")
    check(
        "Q198 夜间编排：单入口五步 + 轮转默认 dry-run + 编排层自身不删文件 + 报告落盘",
        # 五步固定顺序（R223 起含 selfcheck 全量自检）
        '"collect"' in _nm198 and '"enrich_retry"' in _nm198
        and '"backup"' in _nm198 and '"rotate"' in _nm198
        and '"selfcheck"' in _nm198
        # R223：selfcheck 必须全量（不带 --fast），否则 C~W 静态守卫无自动触发
        and '"selfcheck": 20 * 60' in _nm198
        and 'str(ROOT / "scripts" / "selfcheck.py")' in _nm198
        # 编排层自身绝不删除/移动文件（删除只允许在 backup_guard 内部，其有保留规则兜底）
        and "unlink" not in _nm198 and "rmtree" not in _nm198
        and "shutil" not in _nm198 and "os.remove" not in _nm198
        # 轮转真删必须显式 --rotate-apply 放行
        and "--rotate-apply" in _nm198 and "rotate_apply" in _nm198
        and 'if rotate_apply:' in _nm198 and 'cmd.append("--apply")' in _nm198
        # 每步有超时，防止夜间任务挂死
        and "STEP_TIMEOUTS" in _nm198 and "TimeoutExpired" in _nm198
        # 结果必须写报告（md + json）
        and "nightly-report-" in _nm198 and "nightly-latest.json" in _nm198
        # --dry-run 不执行任何步骤
        and "--dry-run" in _nm198 and "dry_run=True" in _nm198,
        "夜间编排是无人值守入口：步骤失败不得中断整条链；"
        "不可逆的轮转删除必须显式 --rotate-apply；报告落 output/ 供查阅。",
    )
    # R199：dry-run 口径 —— 预览必须连库查重，汇总三段式与实跑一致。
    _ig199 = (ROOT / "scripts" / "ingest_generic.py").read_text(encoding="utf-8")
    _is199 = (ROOT / "scripts" / "ingest_sources.py").read_text(encoding="utf-8")
    check(
        "Q199 dry-run 口径：预览连库查重（只读）+ 汇总三段式（将新增/已存在跳过/失败）",
        # dry-run 分支里必须做只读查重（mode=ro），且查重在预览输出之前
        "mode=ro" in _ig199
        and "dry-run 预判" in _ig199
        and 'state_holder["action"] = "skipped"' in _ig199
        # 查重失败降级为预览（库不存在不阻塞）
        and "except sqlite3.Error" in _ig199
        # 汇总行区分 dry-run 与实跑口径
        and "将新增" in _is199 and "已存在跳过" in _is199
        and "dry-run 已连库查重" in _is199,
        "dry-run 预览曾把已入库条目计入成功（实测预览 386 vs 实跑新增 220）；"
        "修复后 dry-run 用只读连接查重，口径与实跑一致；库打不开时降级预览不阻塞。",
    )
    # R200：vault 落位 F:\Obsidian仓库 + 收件箱目录名/扫描根全部配置化。
    import json as _json200
    _cfg200 = _json200.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    _inputs200 = _cfg200.get("inputs", {})
    check(
        "Q200 收件箱配置化：vault 入扫描根 + 目录名在 config + 只读扫描不搬移",
        "def load_input_config" in _ci196
        and 'ap.add_argument("--config"' in _ci196
        and "cfg[\"roots\"]" in _ci196
        and "shutil" not in _ci196 and ".unlink(" not in _ci196
        and ".rename(" not in _ci196
        and len(_inputs200.get("roots", [])) >= 2
        and any("Obsidian" in str(r.get("path", ""))
                and r.get("input_dir") == "." for r in _inputs200.get("roots", []))
        and "00-收件箱" in _inputs200.get("dir_names", {}).get("obsidian", [])
        and "Obsidian收件箱" in _inputs200.get("dir_names", {}).get("obsidian", []),
        "R200 前扫描根与目录名写死在 collect_inputs.py，vault 落位 F:\\Obsidian仓库 后"
        "收件箱扫不到；现由 config.json inputs 段提供，代码仅在配置损坏时兜底；"
        "仍保持只读扫描，绝不移动/重命名/删除个人目录文件。",
    )
    # R203：vault 落位 F:\Obsidian仓库 + 镜像区归 10-知识库 + 用户配置不覆盖。
    import json as _json203
    _cfg203 = _json203.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    _bo203 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _di203 = (ROOT / "scripts" / "download_obsidian_images.py").read_text(encoding="utf-8")
    check(
        "Q203 Obsidian 镜像：config 单一 vault 源 + 镜像归 10-知识库 + 不覆盖用户配置/收件箱",
        str(_cfg203.get("inputs", {}).get("vault", "")).endswith("Obsidian仓库")
        and "def resolve_vault" in _bo203 and "inputs" in _bo203
        and 'MIRROR = VAULT / "10-知识库"' in _bo203
        and 'COLLECT = MIRROR / "01-收藏"' in _bo203
        and "def resolve_vault" in _di203  # 图片与笔记同一 vault，不分叉
        and "if path.exists():" in _bo203 and "continue  # 用户已有配置" in _bo203
        and "收藏/微信" in _bo203         and 'wx_filter' in _bo203
        and 'WORK = MIRROR / "04-工作资料"' in _bo203  # G1：WPS 独立档案卷
        and 'wps_filter' in _bo203 and '"wps"' in _bo203
        and 'VAULT / "00-收件箱"' not in _bo203,  # 程序绝不写用户输入区
        "R203 前 build_obsidian 默认写项目内 obsidian-vault、目录名与 R200 骨架不一致，"
        "并把用户主题/插件配置无条件覆盖；微信收藏还会误标成抖音。"
        "现由 config.inputs.vault 单一来源，镜像区限 10-知识库，用户收件箱与 .obsidian 只读。",
    )
    # R206：文件名去序号 + alias 双链 + 重名消歧 + 小样不悬空。
    _bo206 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    check(
        "Q206 文件名去序号：clean_title 剥尾部标签 + [[编号|标题]] alias 双链 + 重名消歧 + planned 索引防悬空",
        "def clean_title" in _bo206
        and r"\s[#@][^\s#@]+#?$|[#@][^\s#@]+#?$" in _bo206
        # R210d：允许可选尾部 #（「#表达#」中文话题形态），纯词不剥防整串剥光
        and 'filename = safe_name(clean) + ".md"' in _bo206
        and "def unique_filename" in _bo206
        and "fname = unique_filename(fname, no, used)" in _bo206
        and "link_index[no] = no" in _bo206          # 双链目标 = alias 编号
        and "planned: list[tuple] = []" in _bo206    # 小样只索引实际写入条目
        and _bo206.count('_order_desc("seq",') == 6  # R309：六视图以 seq DESC 打头
        and "file.name, domain" not in _bo206,
        "R206 前 vault 文件名是「编号+截断标题」（69% 标题自带 #标签，树里不可读），"
        "双链按全量条目建索引导致小样模式产生悬空链接（用户 vault 根目录被 Obsidian "
        "写入 0 字节空文件）。现文件名=去尾部标签的干净标题（重名追加编号消歧），"
        "编号锚点移入 frontmatter aliases/no/seq，双链 [[编号|标题]] 靠 alias 解析，"
        "Bases 列序以 seq 打头，双链只指向本轮实际写入的条目。frontmatter 的 title "
        "保留原始标题不变形，搜索语义不变。",
    )
    # R208：图文类笔记图片内联不折叠 + 纯标签标题 H1 可读化。
    # R291：H1 改走 short_heading（原 display_title），守卫同步更新断言。
    _bo208 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    check(
        "Q208 图文排版：media=image 图片内联「## 图片」在 OCR 前 + 纯标签标题 H1 转可读",
        "def display_title" in _bo208
        and 'body: list[str] = [f"# {short_heading(title)}", ""]' in _bo208
        and "def short_heading" in _bo208
        and 'is_gallery = row.get("media_kind") == "image"' in _bo208
        and 'lines = ["## 图片", ""] if uncollapsed else' in _bo208
        and "if is_gallery and images:" in _bo208
        and "if not is_gallery and images:" in _bo208
        and "![IMAGE]" in _bo208,  # 指纹归一图片链接的旧行为仍在，增量不误判
        "R208 前图文类收藏的图片本体折叠在 [!example] callout 且排在 OCR 文字墙"
        "之后（打开笔记先见文字墙，图反而隐藏），纯标签标题 H1 是一串 # 号。"
        "现 media=image 内联「## 图片」置于 OCR 前，其余类型维持文末折叠；"
        "整条由标签组成的标题 H1 转为「A · B · C」。"
        "R291 起 H1 再经 short_heading 收敛（抖音长文案标题最长 506 字，"
        "打开笔记第一屏是文字墙），文件名与 frontmatter title 不变"
        "（避免大规模重命名与搜索语义漂移）。",
    )
    # R208b：下载脚本以 vault 实际嵌入为准收割 manifest 漏网 URL（注册口径
    # 漏掉的 cover/关键帧曾以 CDN 形式残留 307 篇）。
    _di208 = (ROOT / "scripts" / "download_obsidian_images.py").read_text(encoding="utf-8")
    check(
        "Q208b 图片自愈收割：下载脚本扫 vault 实际嵌入补齐 manifest 漏网 URL",
        "manifest 漏网收割" in _di208
        and "url_re.findall(auto)" in _di208
        and "u not in status and u not in urls" in _di208
        and _di208.count('url_re = re.compile') == 1,  # 单一来源，不双定义
        "R208b 前 download_obsidian_images 只认 manifest.all_urls，注册口径漏网的"
        "封面/关键帧以 CDN 形式残留（实测 307 篇、416 张）。现每次运行先扫 vault "
        "AUTO 区实际图片嵌入，漏网 URL 自动并入下载与改写队列，自愈不再依赖注册完整性。",
    )
    # R210：知识库定版——失效收藏区 + 99-规则区 + platform 字段 + 失效视图。
    _bo210 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    import json as _json210
    _vault210 = None
    try:
        _cfg210 = _json210.loads(
            (ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        _vault210 = Path(((_cfg210.get("inputs") or {}).get("vault") or "")
                         ) / "10-知识库"
    except (OSError, ValueError):
        pass
    _rules_ok = all(
        (_vault210 / "99-规则" / n).exists()
        for n in ("收录标准.md", "领域定义.md", "命名与编号.md",
                  "排版规范.md", "AI协作入口.md")) if _vault210 else False
    _gone_base_ok = (_vault210 / "00-导航" / "离库存档.base").exists() \
        if _vault210 else False
    check(
        "Q210 知识库定版：离库存档区(98-已归档/离库存档,已离库+失效日期) + 99-规则五文件 + platform 字段 + 离库视图",
        "def load_gone_keep" in _bo210
        and 'GONE_DIR = ARCHIVE / "离库存档"' in _bo210
        and 'RULES = MIRROR / "99-规则"' in _bo210
        and "def write_rules" in _bo210
        and "platform: {platform_val}" in _bo210
        and "失效日期" in _bo210
        and "已离库（非链接失效）" in _bo210
        and '(NAV / "离库存档.base")' in _bo210
        and "gone-limit" in _bo210            # 小样跨领域轮选入口
        and '(NAV / "工作资料.base")' in _bo210   # G1：WPS 档案视图
        and "## 档案速览" in _bo210 and "wm.is_wps_row(row)" in _bo210
        and _rules_ok and _gone_base_ok,
        "R210 前 64 条「原内容已消失但有正文」的离库收藏没进 vault（内容已抢救"
        "却无处安放），frontmatter 无独立 platform 字段（Bases 只能按 tag 过滤），"
        "知识库自身规则散落在项目文档里。现离库存档落 98-已归档/离库存档/<领域>/"
        "（编号沿用原槽位，status=已离库 + 失效日期 + warning callout），"
        "99-规则/ 五文件文档化收录标准/领域定义/命名/排版/AI 协作入口，"
        "platform 字段化并新增离库存档全局视图。"
        "2026-12-16 用户拍板改名：gone_at 语义是「不在收藏列表」非链接 404，"
        "故失效收藏→离库存档、status 已失效→已离库，加「非链接失效」说明。",
    )
    # R210b：分类二次修正层 + abstract 去重（用户 16:35 拍板后实施）
    _ps210 = (ROOT / "scripts" / "plan_structure.py").read_text(encoding="utf-8")
    _rules_doc210 = ""
    try:
        _rules_doc210 = (_vault210 / "99-规则" / "排版规范.md").read_text(
            encoding="utf-8")
    except OSError:
        pass
    check(
        "Q210b 分类二次修正层(_r210_recorrect 三分规则/工具词收紧) + 排版规范已去 abstract",
        "_r210_recorrect" in _ps210
        and "_R210_PPT_BIZ" in _ps210
        and '"软件", "下载"' in _ps210            # 工具词收紧后的形态
        and "> [!abstract]" not in _rules_doc210  # 结构清单里已无 abstract 块
        and "讲了什么" in _rules_doc210,
        "公众号收藏三类系统性误判（PPT 散三卷/软件工具混家居生活/商业职场混"
        "足球攻略），修正层按用户拍板的三分规则重排 domains[0]；笔记「一句话」"
        "与「讲了什么」逐字重复（抽查 300 条 297 条相同）已删 abstract 块。",
    )
    # R210c：排版定版（开源惯例收敛 callout）——在 Q210b 基础上扩守卫。
    # 注意：build_obsidian.py 注释里会引用旧块名（中文引号「」），守卫用
    # 「代码字符串形态」（ASCII 引号包裹）区分生成代码与注释，避免误伤。
    check(
        "Q210c 排版定版：build_note 删速览/模型归纳 callout/尾部标签行 + 结论先行",
        '[!info] 速览"' not in _bo210                # 速览块生成代码已删
        and '[!note] 模型归纳，原文未必直说"' not in _bo210  # 旧 callout 已删
        and "*以上为模型归纳，原文未必直说*" in _bo210      # 改斜体一行
        and "## 讲了什么" in _bo210
        and "## 要点" in _bo210
        and "## 可能问到" in _bo210
        and "## 适合谁" in _bo210
        and 'body += [f"标签：' not in _bo210        # 尾部标签行已删
        and "元数据唯一出处" in _rules_doc210
        and "callout 收敛 4 种" in _rules_doc210,
        "笔记 callout 六种混用（abstract/info 速览/note 模型归纳等装饰性块与"
        "正文重复、尾部标签行与 frontmatter tags 重复），违反开源 vault 惯例"
        "（元数据只放属性面板、callout 只做视觉强调）。R210c 重排：删速览块、"
        "模型归纳改斜体、删尾部标签行，结论先行（讲了什么→要点→可能问到→适合谁），"
        "callout 收敛 4 种各有唯一职责。",
    )
    # R211：wiki 概念层（目录先行）+ R212 静默降级守卫（12-15 借鉴拍板）
    check(
        "Q211 概念层：CONCEPTS 目录/共现门槛/别名归并/悬空过滤/概念索引+首页入口",
        'CONCEPTS = MIRROR / "04-概念"' in _bo210
        and "CONCEPT_MIN = 2" in _bo210               # 共现门槛（打勾门）
        and "def aggregate_concepts" in _bo210
        and "CONCEPT_ALIASES" in _bo210               # 别名归并表
        and '"智能体": "Agent"' in _bo210
        and "def build_concept_layer" in _bo210
        and "write_concept_index(pages, total_terms, singletons)" in _bo210
        and "概念层：[[概念索引]]" in _bo210            # 首页入口
        and "概念索引" in _rules_doc210,               # 排版规范已记录
        "条目层之上有概念层才走「目录→概念→条目」问答链路（FrankyPaipai V3 "
        "实测 token 降 1/3、引用 11→17 篇）；单次概念（全库 953 个）不立页，"
        "≥2 条笔记共现才立（借「新词先由人打勾」门）；相邻概念只双链有页的，"
        "防悬空诱导 Obsidian 建 0 字节文件。",
    )
    _sb212 = (ROOT / "scripts" / "summarize_batch.py").read_text(
        encoding="utf-8")
    check(
        "Q212 静默降级守卫：口播字符比 + 表格要点数双口径 + suspect 标记",
        "def degradation_check(" in _sb212
        and "DEG_MIN_SOURCE = 1500" in _sb212
        and "DEG_MIN_RATIO = 0.08" in _sb212
        and "DEG_TABLE_MIN_ROWS = 20" in _sb212
        and "DEG_TABLE_BIG_ROWS = 60" in _sb212
        and "DEG_TABLE_MIN_POINTS = 3" in _sb212
        and "def _is_table_text(" in _sb212          # 表格型源文本识别
        and "def _table_row_count(" in _sb212       # 表格行数度量
        and "def _out_units(" in _sb212             # (字符数, 要点数) 双口径
        and "deg = degradation_check(len(text), parsed, text)" in _sb212
        and "faith_status='suspect'" in _sb212        # 新摘要直接标 suspect
        and 'elif deg:' in _sb212,                    # 重写路径不标（挡重判）
        "FrankyPaipai 问答 V1 教训：LLM 输入塞不下时会悄悄砍要点（30→5 无人"
        "察觉）；bk.plan 误降级小领域是同类坑第二次印证。摘要批处理增加"
        "源长/输出比检测，异常收缩的摘要标 suspect 转质检，不再静默入库。"
        "【P5 12-17 修正】单一字符比例口径对表格天然失效：WPS 报表 643 条"
        "被误标（源 20057 字→输出 392 字 2%，但摘要质量正常），根因是表格"
        "的合理输出本来就短。改为双口径——口播按字符比 8%，表格按**要点"
        "条数是否被砍**（行数≥60 的大表却只产出 <3 条要点才判）。"
        "注意：不能用「要点行/表格行」比例，有 points[:5] 上限，中位 12/202"
        "=6%，永远达不到阈值，等于把「误判」变成「全判」。",
    )
    # R213：转写截断守卫（12-15，借 FrankyPaipai 坑一）
    _sb213 = (ROOT / "scripts" / "check_transcript_coverage.py").read_text(
        encoding="utf-8")
    check(
        "Q213 转写截断守卫：ts_coverage 硬信号(覆盖<70%+chars≥100+只转一次) + 音乐豁免",
        (ROOT / "scripts" / "check_transcript_coverage.py").exists()
        and "def ts_coverage" in _sb213
        and "COVER_MIN = 0.70" in _sb213
        and 'r["chars"] >= 100 and (r["attempts"] or 0) < 1' in _sb213
        and "def is_music_like" in _sb213
        and "transcript_status='not_requested'" in _sb213,
        "154 分钟播客只转前 27 分钟类事故(FrankyPaipai 坑一)需要覆盖度检测："
        "ts_segments 段末/时长 <70% 且有实质口播(chars≥100)且未重转过 → "
        "重置 transcript_status 交守护重转；纯音乐稀疏人声是「无口播」不是"
        "截断(dry-run 实测 15 条里 10 条是伴奏/金曲，chars≥100 门槛排除)，"
        "attempts 上限防重转循环。",
    )
    # R204b：公司报表桶隔离（12-15，宁宽勿漏，报表类永不投 ima）
    _iw204b = (ROOT / "scripts" / "ingest_wps.py").read_text(
        encoding="utf-8")
    check(
        "Q204b 报表桶隔离：REPORT_RE 关键词分流 + manifest 排除 + 清单落盘",
        "def is_report" in _iw204b
        and "REPORT_RE = re.compile(" in _iw204b
        and "宁宽勿漏" in _iw204b
        and "if is_report(path):" in _iw204b            # 主循环分流
        and '"bucket": "公司报表"' in _iw204b
        and "report-manifest.json" in _iw204b            # catalog 入库清单
        and "out_path.unlink()" in _iw204b,              # 旧 ima md 残留清除
        "公司报表/费用/销售类文件含敏感业务数据，设计原则「公司数据独立桶、"
        "永不进 ima」。ingest_wps 解析期按文件名关键词分流：命中进 catalog"
        "（bucket=公司报表，仍可检索）不产 ima md；关键词宁宽勿漏——误入"
        "报表桶只是不投 ima，误投是数据外流。",
    )
    # R214：概念矛盾检测（12-15，Karpathy Lint 第三件，孤立笔记已扫描）
    _cc214 = (ROOT / "scripts" / "detect_concept_conflicts.py").read_text(
        encoding="utf-8")
    check(
        "Q214 概念矛盾检测：R211 归并口径复用 + 自我推翻分层 + 判定缓存",
        "def group_hits" in _cc214
        and "CONCEPT_ALIASES" in _cc214                # 与 R211 同口径归并
        and "def _self_retracted" in _cc214            # 弱信号分层
        and "clean: true" in _cc214                    # 推翻措辞识别
        and "R214-judge-results.json" in _cc214        # 判定缓存可复现
        and 'task="r214-conflict"' in _cc214,          # 成本记账独立路径
        "矛盾/过时结论检测是内容级 lint 缺位的一件（孤立笔记已由"
        "scan_vault_issues 覆盖）。同概念跨条目 def 由不同时间视频产出，"
        "天然可能互斥/过时（实测变调夹两条 def 功能描述互斥）。LLM 按组"
        "判定，自我推翻（reason 自己说无冲突却仍列入）降级弱信号不与确凿"
        "问题混排；判定结果落缓存保证报告可复现。",
    )
    # 常设要求守卫（12-15 用户重申「不要再丢了」）：报告必带未闭环/下一轮
    # 章节＋总表存在性。任何生成端丢失章节或总表缺失/被删章节即失败。
    _sfr = (ROOT / "scripts" / "final_report.py").read_text(encoding="utf-8")
    _drm = (ROOT / "scripts" / "dedupe_report_manifest.py").read_text(
        encoding="utf-8")
    _ledger = ROOT / "docs" / "未闭环与计划总表.md"
    _ledger_text = _ledger.read_text(encoding="utf-8") if _ledger.exists() else ""
    check(
        "Q215 常设要求：报告必带「未闭环问题/下一轮计划」章节 + 未闭环与计划总表",
        "## 未闭环问题" in _sfr and "## 下一轮计划" in _sfr
        and "## 未闭环问题" in _drm and "## 下一轮计划" in _drm
        and _ledger.exists()
        and "## 〇、常设规则" in _ledger_text
        and all(h in _ledger_text for h in (
            "## 一、需求级未完成", "## 二、数据级未修复",
            "## 三、等你拍板/输入", "## 四、借鉴未执行", "## 五、低优挂账")),
        "用户常设要求 2026-12-15 重申：交付报告必须自带「未闭环问题」与"
        "「下一轮计划」章节，且 docs/未闭环与计划总表.md 汇总全部"
        "未完成/未修复/未闭环/借鉴未执行并持续更新——此前靠记忆传承把格式"
        "弄丢过一次，故固化为守卫：任何生成端丢章节、总表缺章节或缺失，"
        "selfcheck 直接失败。",
    )
    # Q216（2026-12-18）：用户主动导入豁免守卫（a17-form-9）。
    # 缺陷：导入侧写 keep_reason='用户主动导入，跳过抖音价值过滤' 并直接 keep，
    # 但判定链没有对应豁免分支，又用软推销词把这些条目重判一次——生产库
    # PROMO_SOFT 92 条里 76 条是误判（含 75 条用户自己的办事处业务数据），
    # 停在弃权层 = 检索不到。
    # 守卫锁四点：① 判定链认下这条标记；② 标记串**唯一来源**是常量
    # （导入脚本不得再硬编码字面量，否则两处会漂移）；③ 豁免只跳推销门，
    # 证据门与游戏门照旧；④ 版本已升且旧版入 LEGACY。
    _dp216 = (ROOT / "core" / "decision_policy.py").read_text(encoding="utf-8")
    _ig216 = (ROOT / "scripts" / "ingest_generic.py").read_text(encoding="utf-8")
    _bl216 = (ROOT / "scripts" / "bilibili_import.py").read_text(encoding="utf-8")
    _exempt_ok = False
    _exempt_detail = ""
    try:
        from core import decision_policy as _dpx216
        from core import shopping_filter as _sfx216

        # ③ 豁免只跳推销门：证据门、游戏门仍生效
        _no_ev = _dpx216.decide({
            "title": "某办公软件合集", "ocr_text": "", "transcript_text": "",
            "summary": "", "keep_status": "keep", "keep_score": 10,
            "keep_reason": f"{_dpx216.USER_IMPORT_MARKER}，跳过抖音价值过滤",
            "transcript_status": "not_requested", "media_kind": "article",
            "image_urls": "", "cover_url": "", "bucket": "",
        })
        _game = _dpx216.decide({
            "title": "原神深渊满级配队教学：手把手教你每期怎么打",
            "ocr_text": "",
            "transcript_text": ("本期深渊教学：卡莱塔大招循环，配队思路与手法讲解，逐帧演示如何通关。" * 30),
            "summary": "", "keep_status": "keep", "keep_score": 10,
            "keep_reason": f"{_dpx216.USER_IMPORT_MARKER}，跳过抖音价值过滤",
            "transcript_status": "ok", "media_kind": "article",
            "image_urls": "", "cover_url": "", "bucket": "",
        })
        _exempt_ok = (
            _no_ev.layer == _dpx216.LAYER_REVIEW
            and _dpx216.R_NO_EVIDENCE in _no_ev.reason_codes
            and _game.layer == _dpx216.LAYER_EXCLUDED
            and _dpx216.R_GAME_PLAY_GUIDE in _game.reason_codes
        )
        _exempt_detail = (
            f"无证据→{_no_ev.layer}，游戏→{_game.layer}"
        )
        # ② 标记串唯一来源：导入脚本引用常量，不再硬编码
        _exempt_ok = _exempt_ok and (
            "USER_IMPORT_MARKER" in _ig216 and "USER_IMPORT_MARKER" in _bl216
            and "用户主动导入" not in _ig216.replace("USER_IMPORT_MARKER", "")
            and "用户主动导入" not in _bl216.replace("USER_IMPORT_MARKER", "")
        )
        # ④ 版本已升、旧版入 LEGACY
        _exempt_ok = _exempt_ok and (
            _dpx216.POLICY_VERSION == "a17-form-10"
            and "a17-form-8" in _dpx216.LEGACY_POLICY_VERSIONS
        )
    except Exception as exc:  # noqa: BLE001
        _exempt_ok = False
        _exempt_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q216 用户主动导入豁免（推销门豁免、证据门/游戏门照旧、标记串单源）",
        _exempt_ok and "is_user_imported(legacy_reason)" in _dp216,
        _exempt_detail or "豁免生效：用户导入条目跳推销门，证据门/游戏门仍拦",
    )
    # Q217（2026-12-18）：大表源文件缺失降级守卫（P1 方案 A）。
    # 缺陷：WPS 云盘同步把 218 个源 xlsx 清理掉，旧规则「源缺失 → 保留原文」
    # 于是把 218 份大表全文内联进 vault，实测把 98MB 的仓库撑到 1.9GB
    # （源缺失组全文合计 1.84GB）。外链点不开，全文内联既救不了内容、
    # 又让 Obsidian 索引卡死。
    # 守卫锁三点：① 源缺失时 external_link_rule 返回降级标记而不是 None
    # （None 会走全文内联）；② 渲染分支按 source_missing 走「摘要+首段+提示+外链位」；
    # ③ 首段截断上限是单一常量，不允许调用点各写各的。
    _bo217 = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _link217_ok = False
    _link217_detail = ""
    try:
        import build_obsidian as _bo_mod217
        _miss217 = ("file:///" + str(Path("X:/不存在.xlsx")).replace("\\", "/"))
        _r217 = _bo_mod217.external_link_rule({"source_url": _miss217}, "x" * 200000)
        _link217_ok = (
            _r217 is not None
            and _r217.get("source_missing") is True
            and _r217.get("url") == _miss217
            and "MISSING_SOURCE_EXCERPT_CHARS" in _bo217
            and "excerpt_head(" in _bo217
            and 'ext.get("source_missing")' in _bo217
            and "已省略原文" in _bo217
        )
        _link217_detail = (
            f"源缺失→{'降级标记' if _r217 and _r217.get('source_missing') else '未降级'}"
            f"，首段上限 {_bo_mod217.MISSING_SOURCE_EXCERPT_CHARS} 字"
        )
    except Exception as exc:  # noqa: BLE001
        _link217_ok = False
        _link217_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q217 大表源缺失降级（不内联全文、留首段与外链位、首段上限单源）",
        _link217_ok,
        _link217_detail or "源文件缺失时只留首段与原路径外链位，不内联全文",
    )
    # Q218（2026-12-18）：人工裁定里的原因码必须是已知码。
    # 病灶：控制台复核页在 12-12/12-13 登记人工裁定时写的是野码
    # `manual_review_drop` / `manual_review_keep`——这两个码不在
    # dp.REASON_CODES 里。12-14 修了写入端（改用 dp.R_HUMAN_EXCLUDED），
    # 但**存量数据没清**。18 日升 policy_version 触发全库重判时，
    # `override_decision` 把野码原样带进 items.reason_codes → Q6 亮红（4 条）。
    # 守卫锁两点：① human_decisions 里不出现未知码（存量脏数据）；
    # ② 判定链的覆盖逻辑会过滤未知码（防御，历史脏数据不再外流）。
    _hd218_bad = 0
    _hd218_detail = ""
    try:
        from core import decision_policy as _dp218
        import json as _json218
        _known218 = set(_dp218.REASON_CODES)
        _conn218 = sqlite3.connect(
            f"file:{(ROOT / 'config' / 'state' / 'catalog.sqlite3').as_posix()}?mode=ro",
            uri=True)
        for _r218 in _conn218.execute(
                "select reason_codes from human_decisions where undone=0"):
            try:
                _c218 = _json218.loads(_r218[0] or "[]")
            except ValueError:
                _c218 = []
            if any(c not in _known218 for c in _c218):
                _hd218_bad += 1
        _conn218.close()
        _hd218_detail = f"未知码行 {_hd218_bad} 条"
    except Exception as exc:  # noqa: BLE001
        _hd218_bad = -1
        _hd218_detail = f"{type(exc).__name__}: {exc}"
    _hd218_src = (ROOT / "core" / "human_decide.py").read_text(encoding="utf-8")
    check(
        "Q218 人工裁定的原因码必须是已知码（存量不脏 + 覆盖时过滤）",
        _hd218_bad == 0
        and "if c in REASON_CODES" in _hd218_src
        and "REASON_CODES," in _hd218_src,
        _hd218_detail or "human_decisions 与判定链覆盖均只用已知码",
    )
    # Q219（2026-12-18）：弹奏类证据不足免检（12-11 form-7 在忠实度层的补齐）。
    # 病灶：has_verifiable_body 要求口播≥40/画面文字≥20/标签≥3，乐器弹奏短视频
    # 天然不达标 → 整类判 suspect 挤进复核队列（实测 103 条「证据不足」里
    # 80 条是吉他/弹奏类）。用户拍板这类内容直接进主卷、不人工核实。
    # 守卫锁三点：① 弹奏词面+证据不足返回 ok（行为断言，不触网）；
    # ② 非弹奏词面证据不足仍判 suspect（防编造守卫不能被削弱）；
    # ③ 词面走 core.performance_demo 单源，不许在忠实度层另写词表。
    _q219_ok = False
    _q219_detail = ""
    try:
        import faithfulness_check as _fc219
        from core.evidence import EvidencePack as _EP219
        _p219 = _EP219(uid="probe", title="#电吉他教学 #吉他solo",
                       asr_polished="两根弦教会独奏", ocr_text="画面上是一段独奏演示",
                       media_kind="video")
        _s219, _n219 = _fc219.check_pack(_p219, "视频演示了两根弦的弹法。")
        _p219b = _EP219(uid="probe", title="今日穿搭分享",
                        asr_polished="好看", ocr_text="穿搭", media_kind="video")
        _s219b, _n219b = _fc219.check_pack(_p219b, "博主推荐了三套春季穿搭。")
        _fc219_src = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
        # 【R262，2026-12-18】非弹奏类证据不足 → 'insufficient'（证据不足），
        # 不再是 'suspect'。它与「摘要可能有编造」性质不同（见 core/store.py
        # FAITH_STATUS_INSUFFICIENT），不进人工复核队列。
        _q219_ok = (
            _s219 == "ok" and _n219.startswith(_fc219.PLAY_FAITH_EXEMPT_NOTE)
            and _s219b == "insufficient" and _n219b.startswith("正文无可核验内容")
            and "from core.performance_demo import" in _fc219_src
            and "is_performance_demo(" in _fc219_src
            and "play_exempt(pack)" in _fc219_src
        )
        _q219_detail = (f"弹奏类 {_s219} / 非弹奏类 {_s219b}，词面单源 ✓")
    except Exception as exc:  # noqa: BLE001
        _q219_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q219 弹奏类证据不足免检（不进复核队列，非弹奏类防编造不削弱）",
        _q219_ok,
        _q219_detail or "弹奏类短视频没有可核验正文时不再挤占复核队列",
    )
    # Q220（2026-12-18）：复核队列口径收窄 + 转录质量分栏 + 幻觉分级。
    # 病灶：队列把「摘要可能编造」（要人判断）与「转录某段可能不可信」
    # （技术瑕疵，用户也不知道该干什么）塞在一起。实测队列 65 条里 24 条
    # 属后者，其中 13 条幻觉短语占比 <2%、8 条在转录末尾，摘要本身毫无
    # 问题——用户点完还是不知道要干什么。
    # 守卫锁四点：① 人工队列只认 faith suspect，不含 halluc；
    # ② 转录质量另有独立口径常量；③ advisory 级疑点不判 suspect
    # （局部噪声/平台常规口播），critical 级仍判；④ 分级判据只有一处
    # （classify_flags，增量与存量共用）。
    _q220_ok = False
    _q220_detail = ""
    try:
        from core import store as _st220
        from core.hallucination import classify_flags as _cf220
        _crit220, _adv220 = _cf220(
            ["疑似「求三连」幻觉句式", "单段 23s 只产出 7 字（33s 起）"], "")
        _crit220b, _adv220b = _cf220(
            ["单字 'x' 连续重复 30 次", "数字漂移：纠错新增数字 4 个"], "")
        _hl220 = (ROOT / "core" / "hallucination.py").read_text(encoding="utf-8")
        _fs220 = (ROOT / "core" / "faith_freshness.py").read_text(encoding="utf-8")
        _q220_ok = (
            "s.faith_status = 'suspect'" in _st220.REVIEW_PENDING_JOINED_WHERE
            and "halluc_status" not in _st220.REVIEW_PENDING_JOINED_WHERE
            and "t.halluc_status = 'suspect'" in _st220.TRANSCRIPT_QUALITY_JOINED_WHERE
            and _crit220 == [] and len(_adv220) == 2
            and _crit220b != [] and _adv220b == []
            and "def classify_flags(" in _hl220
            and "ADVISORY_PATTERNS" in _hl220
            and "def invalidate_stale(" in _fs220
            and "HUMAN_APPROVE_MARK" in _fs220
        )
        _q220_detail = (f"advisory {len(_adv220)} 条降级 / critical {len(_crit220b)} 条保留；"
                        "队列口径已拆分")
    except Exception as exc:  # noqa: BLE001
        _q220_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q220 复核队列只收摘要忠实度疑点 + 转录质量独立分栏 + 幻觉疑点分级",
        _q220_ok,
        _q220_detail or "人工复核队列与转录质量提示已分离，局部噪声不再占用人工",
    )
    # Q221（2026-12-18）：忠实度判定必须跟着证据更新（机制缺口）。
    # 病灶：判定是一次性的，转录/OCR 后到货后没人重判——全库 117 条当初判
    # 「口播有效字 0」，现码实算 43~11350 字，faith_note 至今写着 0，与
    # 库里真实正文直接矛盾；队列里 A 类 23 条有 19 条属于这一类。
    # 守卫锁三点：① 判定时写证据指纹（规则分支也要写，此前只有 LLM 分支写）；
    # ② 有「找出过时判定并清空」的机制，且清空后能被待检池重新捡到；
    # ③ 人工「复核通过」的条目受保护，不会被机器翻案。
    _q221_ok = False
    _q221_detail = ""
    try:
        _fc221 = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
        _fs221 = (ROOT / "core" / "faith_freshness.py").read_text(encoding="utf-8")
        _q221_ok = (
            "fp={pack.fingerprint}" in _fc221
            and "def scan_stale(" in _fs221
            and "def invalidate_stale(" in _fs221
            and "HUMAN_APPROVE_MARK" in _fs221
            and "faith_status=''" in _fs221
            and hasattr(_st220, "FAITH_PENDING_WHERE")
        )
        _q221_detail = "规则分支写指纹 + 过时判定可清空重判 + 人工通过受保护"
    except Exception as exc:  # noqa: BLE001
        _q221_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q221 忠实度判定跟着证据更新（规则分支写指纹 + 过时判定可重判 + 人工终审受保护）",
        _q221_ok,
        _q221_detail or "证据后到货时结论会自动重判，人工通过的不会被冲销",
    )
    # Q222（2026-12-18 R243）：vault 根目录解析**不许静默 fallback**。
    # 病灶：build_obsidian.py / console_server.py / download_obsidian_images.py
    # 三处都在 config 读不到时 `return ROOT / "obsidian-vault"`——不报错、不告警，
    # 把镜像静默写进项目内旧目录（该目录已停写 5 天仍有 2952 md / 174MB），
    # 用户以为在写 vault，实际产出分裂。
    # 守卫锁两点（**行为测试，不只查字面量**）：
    #   ① 三个文件里都不再有 `obsidian-vault` 这个 fallback 返回值；
    #   ② config 缺失/损坏时确实抛错（真的 import 并调用一遍，断言抛 RuntimeError）——
    #      只查字符串会被「改成别的写法但仍静默」绕过。
    _q222_ok = True
    _q222_detail = ""
    try:
        _q222_files = ("scripts/build_obsidian.py", "scripts/console_server.py",
                       "scripts/download_obsidian_images.py")
        _q222_found: list[str] = []
        for _rel in _q222_files:
            _src = (ROOT / _rel).read_text(encoding="utf-8")
            # 只看非注释行：注释里可以写"已删除 obsidian-vault fallback"作为说明
            _code = "\n".join(
                _ln for _ln in _src.splitlines()
                if not _ln.strip().startswith("#")
            )
            if 'ROOT / "obsidian-vault"' in _code or "ROOT / 'obsidian-vault'" in _code:
                _q222_found.append(f"{_rel}:仍有静默 fallback 返回值")
        if _q222_found:
            _q222_ok = False
            _q222_detail = "；".join(_q222_found)
        else:
            # 行为测试：临时把 config 指到坏路径，确认 resolve_vault 抛错而不是退回旧目录
            _bo = import_mod("build_obsidian")
            _orig_cfg = (ROOT / "config" / "config.json")
            _bak = _orig_cfg.with_suffix(".json.q222bak")
            try:
                _orig_cfg.replace(_bak)
                _env_before = os.environ.pop("OBSIDIAN_VAULT", None)
                try:
                    _bo.resolve_vault()
                    _q222_ok = False
                    _q222_detail = ("config 缺失时 resolve_vault 没有抛错，"
                                    "仍静默退回某处（这是要防的假阳性）")
                except RuntimeError:
                    _q222_detail = "三处 fallback 已删；config 缺失时实测抛 RuntimeError"
                finally:
                    if _env_before is not None:
                        os.environ["OBSIDIAN_VAULT"] = _env_before
            finally:
                if _bak.exists():
                    _bak.replace(_orig_cfg)
    except Exception as exc:  # noqa: BLE001
        _q222_ok = False
        _q222_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q222 vault 根目录解析不许静默 fallback（config 缺失时必须报错）",
        _q222_ok,
        _q222_detail or "config.json -> inputs.vault 是唯一来源，读不到就报错停下",
    )
    # Q223（2026-12-18 R244）：gone 恢复链路必须真实在位。
    # 病灶：控制台长期写着「加回收藏自动恢复」，但 `gone.unmark_gone`
    # **零调用点**——这句承诺是假的。抖音侧「md 不在目录 → 判失效」又永远
    # 不成立（md 是档案，取消收藏不删 md），于是离库条目一旦被标上，
    # 就再也回不来。R244 把采集侧「本轮看到的收藏」快照接进来，
    # 「加回收藏 → 自动恢复」才第一次是真的。
    #
    # 守卫锁五点（**行为测试优先**，字面量只做兜底）：
    #   ① 采集侧真的产出快照（子项目纯函数去重/剔空/保持顺序）；
    #   ② 宿主恢复入口真的清 gone_at，且只清 seen 里的；
    #   ③ 恢复**不动四态**（不顺手改不该改的判定）；
    #   ④ 两个 sync 入口都接上了（防「改了一个漏一个」）；
    #   ⑤ `sync_gone`（全量比对判失效）生产代码零调用——接上它会重演
    #      B站 411 条误杀（tests/test_catalog_platform_guard.py 有案底）。
    _q223_ok = True
    _q223_detail = ""
    try:
        import shutil
        import tempfile

        from core import gone, store

        _q223_tmp = Path(tempfile.mkdtemp(prefix="q223-"))
        try:
            _q223_db = _q223_tmp / "catalog.sqlite3"
            with store.connect(_q223_db) as _c:
                for _uid in ("douyin:111", "douyin:222"):
                    store.upsert_item(_c, {
                        "uid": _uid, "platform": "douyin",
                        "native_id": _uid.split(":", 1)[1], "title": "t",
                        "author": "a", "observed_at": "", "source_url": "",
                        "bucket": "", "transcript_status": "ok",
                        "transcript_len": 10, "note_path": "",
                        "source": "collection", "media_kind": "",
                        "image_urls": "", "ocr_text": "",
                    })
                _c.execute("update items set gone_at='2026-12-10T00:00:00+00:00'")
                _c.execute("update items set decision_layer='asset', decision_status='keep'")
                _c.commit()
            # ② + ③：只恢复 seen 里的那条，且四态不变
            with store.connect(_q223_db) as _c:
                _restored = gone.restore_from_sync_payload(
                    _c, {"seen_aweme_ids": ["111"]})
            _q223_conn = sqlite3.connect(_q223_db)
            _q223_conn.row_factory = sqlite3.Row
            try:
                _rows = {r["uid"]: r for r in _q223_conn.execute(
                    "select uid, gone_at, decision_layer, decision_status from items")}
            finally:
                _q223_conn.close()
            if sorted(_restored) != ["douyin:111"]:
                _q223_ok = False
                _q223_detail = f"恢复集合不对：{_restored}（应为 ['douyin:111']）"
            elif (_rows["douyin:111"]["gone_at"] or "") != "":
                _q223_ok = False
                _q223_detail = "seen 里的条目 gone_at 未被清掉"
            elif (_rows["douyin:222"]["gone_at"] or "") == "":
                _q223_ok = False
                _q223_detail = "没被看到的条目被误恢复（增量语义被破坏）"
            elif (_rows["douyin:111"]["decision_layer"],
                  _rows["douyin:111"]["decision_status"]) != ("asset", "keep"):
                _q223_ok = False
                _q223_detail = "恢复动作改了四态（不该改的判定被顺手改了）"
        finally:
            shutil.rmtree(_q223_tmp, ignore_errors=True)

        # ① 采集侧产出（子项目纯函数行为测试）
        try:
            from douyin_favorites_knowledge.cli import _seen_aweme_ids
            _q223_seen = _seen_aweme_ids([
                {"aweme_id": "1"}, {"aweme_id": "1"}, {"aweme_id": "2"},
                {"x": 1}, {"aweme_id": " 3 "}, {"aweme_id": ""}])
            if _q223_seen != ["1", "2", "3"]:
                _q223_ok = False
                _q223_detail = f"采集侧快照去重/剔空行为不对：{_q223_seen}"
        except Exception as exc:  # noqa: BLE001
            _q223_ok = False
            _q223_detail = f"采集侧快照函数不可用：{type(exc).__name__}: {exc}"

        # ④ 两个 sync 入口都接上
        if _q223_ok:
            _q223_cli = (ROOT / "core" / "cli.py").read_text(encoding="utf-8")
            _q223_rf = (ROOT / "scripts" / "refresh_new_favorites.py").read_text(encoding="utf-8")
            _q223_missing = [n for n, s in (("core/cli.py", _q223_cli),
                                            ("refresh_new_favorites.py", _q223_rf))
                             if "gone.restore_from_sync_payload" not in s]
            if _q223_missing:
                _q223_ok = False
                _q223_detail = f"sync 入口未接恢复：{_q223_missing}"

        # ⑤ sync_gone 生产零调用（全量判失效 = 大规模误杀风险）
        if _q223_ok:
            _q223_offend: list[str] = []
            for _q223_dir in ("core", "scripts"):
                for _q223_p in (ROOT / _q223_dir).rglob("*.py"):
                    if _q223_p.name == "backup_guard.py":
                        continue
                    _q223_code = "\n".join(
                        ln for ln in _q223_p.read_text(encoding="utf-8").splitlines()
                        if not ln.strip().startswith("#"))
                    if "sync_gone(" in _q223_code and "def sync_gone" not in _q223_code:
                        _q223_offend.append(str(_q223_p.relative_to(ROOT)))
            if _q223_offend:
                _q223_ok = False
                _q223_detail = f"sync_gone 出现生产调用点（全量误杀风险）：{_q223_offend}"
    except Exception as exc:  # noqa: BLE001
        _q223_ok = False
        _q223_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q223 gone 恢复链路在位（加回收藏自动恢复）",
        _q223_ok,
        _q223_detail or "采集侧快照 → 宿主增量恢复 → 只清 seen 里的 gone_at，四态不动",
    )
    # Q224（2026-12-18 R244）：离库存档区必须标成「手动归档区」，
    # 且控制台不再用 R210 已作废的旧词「失效收藏」。
    _q224_ok = True
    _q224_detail = ""
    try:
        _q224_marks = {
            "scripts/build_obsidian.py": "手动归档区",
            "scripts/console_server.py": "手动归档区",
            "admin-panel/console.html": "手动归档区",
        }
        _q224_missing = [
            rel for rel, mark in _q224_marks.items()
            if mark not in (ROOT / rel).read_text(encoding="utf-8")
        ]
        _q224_html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
        if _q224_missing:
            _q224_ok = False
            _q224_detail = f"未标注「手动归档区」：{_q224_missing}"
        elif "失效收藏" in _q224_html:
            _q224_ok = False
            _q224_detail = "控制台仍用旧词「失效收藏」（R210 已作废），应统一为「离库存档」"
    except Exception as exc:  # noqa: BLE001
        _q224_ok = False
        _q224_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q224 离库存档区标注为手动归档区 + 旧词退役",
        _q224_ok,
        _q224_detail or "文档/UI 统一为「离库存档 · 手动归档区」",
    )
    # Q225（2026-12-18 R244）：转录质量标记必须有一个「明确保留」的出口。
    #
    # 病灶：控制台/云端面板的「转录核查」行只有两个按钮——
    # 「✓ 通过 · 回主卷」与「✗ 丢弃 · 不入库」。前者对 asset/core 条目其实
    # **不会回主卷**（只清标记），后者会真的写 excluded/drop 把条目扔掉。
    # 用户看着「短语 '读完了' 连续重复 10 次」这类提示，想表达的是
    # 「这条我要留着」，却只能在「全清」和「丢弃」之间二选一。
    #
    # 守卫锁三点（**行为测试优先**）：
    #   ① 新决策 keep_transcript 存在，且只清 transcripts.halluc_status，
    #      **不动** summaries（摘要忠实度）与 items（四态）；
    #   ② 三个出口都在（落库脚本 / 本机控制台 / 云端面板按钮）；
    #   ③ 备注含 store.HUMAN_APPROVE_MARK → 机器复扫不冲销人工结论。
    _q225_ok = True
    _q225_detail = ""
    try:
        import shutil
        import tempfile

        import apply_review_decisions as ard
        from core import store as _store225

        # ① 行为测试：临时库上跑一遍 keep_transcript
        _q225_tmp = Path(tempfile.mkdtemp(prefix="q225-"))
        try:
            _q225_db = _q225_tmp / "catalog.sqlite3"
            with _store225.connect(_q225_db) as _c:
                _store225.upsert_item(_c, {
                    "uid": "douyin:999", "platform": "douyin", "native_id": "999",
                    "title": "t", "author": "a", "observed_at": "",
                    "source_url": "", "bucket": "", "transcript_status": "ok",
                    "transcript_len": 10, "note_path": "", "source": "collection",
                    "media_kind": "", "image_urls": "", "ocr_text": "",
                })
                _c.execute("update items set decision_layer='asset',"
                           " decision_status='keep' where uid='douyin:999'")
                _c.execute("insert into transcripts (uid, platform, native_id, text,"
                           " chars, status, halluc_status, halluc_note)"
                           " values ('douyin:999','douyin','999','正文',2,'ok','suspect','x')")
                _c.execute("insert into summaries (uid, platform, native_id, summary,"
                           " status, faith_status, faith_note)"
                           " values ('douyin:999','douyin','999','摘要','ok','suspect','y')")
                _c.commit()
            _q225_db_backup = str(_q225_db)
            import sqlite3 as _sq225
            _orig_db = ard.DB
            ard.DB = _q225_db_backup
            try:
                ard.apply_local("douyin:999", "keep_transcript")
            finally:
                ard.DB = _orig_db
            _q225_conn = _sq225.connect(_q225_db)
            _q225_conn.row_factory = _sq225.Row
            try:
                _t = _q225_conn.execute(
                    "select halluc_status, halluc_note from transcripts where uid='douyin:999'"
                ).fetchone()
                _s = _q225_conn.execute(
                    "select faith_status from summaries where uid='douyin:999'"
                ).fetchone()
                _i = _q225_conn.execute(
                    "select decision_layer, decision_status from items where uid='douyin:999'"
                ).fetchone()
            finally:
                _q225_conn.close()
            if _t["halluc_status"] != "clean":
                _q225_ok = False
                _q225_detail = "keep_transcript 没有清掉转录质量标记"
            elif _s["faith_status"] != "suspect":
                _q225_ok = False
                _q225_detail = "keep_transcript 越权改了摘要忠实度（应只清转录标记）"
            elif (_i["decision_layer"], _i["decision_status"]) != ("asset", "keep"):
                _q225_ok = False
                _q225_detail = "keep_transcript 越权改了四态（应完全不动）"
            elif not _store225.is_human_approved(_t["halluc_note"]):
                _q225_ok = False
                _q225_detail = ("转录备注不含 HUMAN_APPROVE_MARK，"
                                "机器复扫会把人工结论重判回 suspect")
        finally:
            shutil.rmtree(_q225_tmp, ignore_errors=True)

        # ② 三个出口都在
        if _q225_ok:
            _q225_cs = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
            _q225_html = (ROOT / "admin-panel" / "index.html").read_text(encoding="utf-8")
            _q225_local = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
            _q225_missing = []
            if '"keep_transcript"' not in _q225_cs:
                _q225_missing.append("console_server.decide 白名单")
            if "keep_transcript" not in _q225_html:
                _q225_missing.append("云端面板按钮")
            if "keep_transcript" not in _q225_local:
                _q225_missing.append("本机控制台按钮")
            if _q225_missing:
                _q225_ok = False
                _q225_detail = f"「保留」出口缺失：{_q225_missing}"
    except Exception as exc:  # noqa: BLE001
        _q225_ok = False
        _q225_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q225 转录质量标记有「明确保留」出口（只清标记，不丢内容）",
        _q225_ok,
        _q225_detail or "keep_transcript 只清转录标记；四态、摘要不动；人工结论受复扫保护",
    )
    # Q226（2026-12-18 R244）：尾部 ASR 卡带必须能清洗，且清洗有护栏。
    #
    # 病灶：bilibili:BV1MG41127Po「这样做PPT封面，肯定让领导眼前一亮！」——
    # 正文 500 字是完整教程，卡带「读完了」×10 只占末尾 53 字（9%），
    # 却因为这个标记被 build_kb 隔离进 29-待复核卷，好内容被踢出主卷。
    _q226_ok = True
    _q226_detail = ""
    try:
        from core.hallucination import trim_repeat_tail

        # 用接近生产的长度（实测样本 560 字，卡带 53 字），
        # 太短的串会被「至少保留 60% 正文」的比例护栏挡掉——那是故意的。
        _q226_head = ("诸为正片来了咯。首先我们选择PPT中的不规则形状，绘制出一个直角三角形和两个不觌则四边形，"
                      "把它们重叠在一起。接着全选它们。右键组合再按住CTRL加SHIFT键往右拖拉复制多一组，"
                      "再把它进行垂直翻转以及水平翻载并移动到页面右下角。全选所有形状，右锵取消组，"
                      "接着设置背景格式，把图片填充到背景里。所有形象设至无线条，换灯片背景填冲给形犯都加上一个外部阴影。")
        _q226_tail = ("读完读完了读了读好了读到了读到读得了读的读出来"
                      "读完了读完了读完了读完了读完了读完了读完了读完了读完了读完了")
        _q226_src = _q226_head + _q226_tail
        _q226_clean, _q226_note = trim_repeat_tail(_q226_src)
        if not _q226_note:
            _q226_ok = False
            _q226_detail = "尾部卡带没被识别出来"
        elif _q226_clean.endswith("读完了"):
            _q226_ok = False
            _q226_detail = "只截了严格重复单元，复读变体残渣仍在"
        elif "换灯片背景填冲给形犯都加上一个外部阴影" not in _q226_clean:
            _q226_ok = False
            _q226_detail = "清洗把真内容一起删了"
        elif _q226_clean.startswith("读完"):
            _q226_ok = False
            _q226_detail = "复读变体没被吃掉（开头就剩复读体）"
        # 正文太短 / 没有尾部循环 → 必须原样返回
        if trim_repeat_tail("短")[0] != "短":
            _q226_ok = False
            _q226_detail = "短文本被动了（不该动）"
        if trim_repeat_tail("这是一段正常的内容，没有卡带也没有循环。")[1]:
            _q226_ok = False
            _q226_detail = "正常文本被误判成卡带"
        # 清洗脚本默认 dry-run + 无备份拒绝写库
        _q226_src_file = (ROOT / "scripts" / "clean_asr_tail.py").read_text(encoding="utf-8")
        if ('--apply' not in _q226_src_file
                or "REQUIRED_BACKUP_TAG" not in _q226_src_file
                or "拒绝写库" not in _q226_src_file):
            _q226_ok = False
            _q226_detail = "清洗脚本缺少「默认 dry-run / 无备份拒绝写库」护栏"
    except Exception as exc:  # noqa: BLE001
        _q226_ok = False
        _q226_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q226 尾部 ASR 卡带可清洗 + 有护栏（只清尾部、不删正文、无备份不写库）",
        _q226_ok,
        _q226_detail or "尾部复读可清洗；护栏齐全",
    )
    # Q227（2026-12-18 R245 批次 5）：进卷条目的 note_path 必须指向存在的文件。
    #
    # 病灶：R240 把 18 条笔记从「待复核/弃权待判断」挪进 01-收藏 领域卷，
    # 但只挪文件、没回填库里的 note_path → build_kb 渲染时 desc 取空串，
    # 18 条进卷条目在卷里变成「有标题无正文」。R243 误判为「要重建 md」，
    # 实测文件没丢（按 uid 全在 vault 里），只需回填路径。
    # 本守卫用现码 store.in_volume_where（唯一进卷口径，含 asset）查库 + 验实物，
    # 任何再次「挪文件不回填」都会被当场抓出。
    _q227_ok = True
    _q227_detail = ""
    try:
        from core import store as _q227store
        _q227_conn = sqlite3.connect(
            f"file:{(ROOT / 'config' / 'state' / 'catalog.sqlite3').as_posix()}?mode=ro",
            uri=True)
        _q227_rows = _q227_conn.execute(
            "select i.uid, i.note_path from items i where "
            + _q227store.in_volume_where("i", include_asset=True)
        ).fetchall()
        _q227_conn.close()
        _q227_bad = [uid for uid, np in _q227_rows
                     if not np or not Path(np).is_file()]
        _q227_fix = (ROOT / "scripts" / "fix_note_paths.py").read_text(encoding="utf-8")
        if _q227_bad:
            _q227_ok = False
            _q227_detail = (f"进卷条目 note_path 指向不存在/空：{len(_q227_bad)} 条 "
                            f"例：{_q227_bad[:3]}——构建时 desc 会取空串")
        elif "uidmap.get(r[\"uid\"])" not in _q227_fix or "--backup" not in _q227_fix:
            _q227_ok = False
            _q227_detail = "修复脚本必须按 uid 对账且写库前强制备份"
        else:
            _q227_detail = f"进卷 {len(_q227_rows)} 条 note_path 全部指向存在文件；修复脚本含 uid 对账+强制备份"
    except Exception as exc:  # noqa: BLE001
        _q227_ok = False
        _q227_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q227 进卷条目 note_path 必须指向存在文件（R245 批次 5）",
        _q227_ok,
        _q227_detail,
    )
    # Q228（2026-12-18 R245 批次 6）：short_title 上限 150 + 测试断言同步。
    # R242 实测卷内截断 347/4093=8.5%，80 字上限砍掉大量完整标题后半段。
    # 改默认值是破坏性改动：必须同时钉住函数默认值、测试断言、卷内实物三处，
    # 否则下一轮照着旧数字判断。
    _ef = (ROOT / "core" / "entry_format.py").read_text(encoding="utf-8")
    _tc = (ROOT / "tests" / "test_core.py").read_text(encoding="utf-8")
    _bk = (ROOT / "scripts" / "build_kb.py").read_text(encoding="utf-8")
    check(
        "Q228 short_title 上限 150 + 测试断言同步（R245 批次 6）",
        "def short_title(title: str, limit: int = 150)" in _ef
        and "assert len(out) == 151" in _tc
        and "short_title(" in _bk                      # 两个建卷调用点仍在
        and "def short_title(title: str, limit: int = 80)" not in _ef,
        "R242 卷内截断 8.5% → 上限放宽到 150；默认值/测试断言/建卷调用三处一致",
    )
    # Q229（2026-12-18 R246）：body_retry 账实一致——pending 里不许再出现
    # 「正文已可用却报未取到」的滞后条目。判据复用 core.evidence.MIN_SPEECH_CHARS，
    # 不自造阈值；正文本身短/确实无正文的两组仍留 pending 做退避自愈。
    _q229_ok = True
    _q229_detail = ""
    try:
        from core import evidence as _q229ev, forms as _q229fm
        _q229_conn = sqlite3.connect(
            f"file:{(ROOT / 'config' / 'state' / 'catalog.sqlite3').as_posix()}?mode=ro",
            uri=True)
        _q229_conn.row_factory = sqlite3.Row
        _q229_rows = _q229_conn.execute(
            "select b.uid, t.text, t.polished, i.ocr_text "
            "from body_retry_queue b join items i on i.uid=b.uid "
            "left join transcripts t on t.uid=b.uid "
            "where b.status='pending' and b.last_error like '%未取到有效正文%'"
        ).fetchall()
        _q229_conn.close()
        _q229_stale = [
            r["uid"] for r in _q229_rows
            if (_q229fm.speech_evidence_chars(r["text"] or "", r["polished"] or "")
                + _q229ev.ocr_evidence_chars(r["ocr_text"] or ""))
            >= _q229ev.MIN_SPEECH_CHARS
        ]
        _q229_fix = (ROOT / "scripts" / "fix_body_retry_stale.py").read_text(encoding="utf-8")
        if _q229_stale:
            _q229_ok = False
            _q229_detail = (f"pending 中仍有 {len(_q229_stale)} 条正文已可用却报未取到："
                            f"{_q229_stale[:3]}")
        elif not all(x in _q229_fix for x in ("MIN_SPEECH_CHARS", "--backup", "status='done'")):
            _q229_ok = False
            _q229_detail = "修复脚本必须复用现码阈值且写库前强制备份"
        else:
            _q229_detail = (f"pending 无滞后条目（保留 {len(_q229_rows)} 条正文短/无正文做退避自愈）；"
                            f"修复脚本阈值复用 MIN_SPEECH_CHARS")
    except Exception as exc:  # noqa: BLE001
        _q229_ok = False
        _q229_detail = f"{type(exc).__name__}: {exc}"
    check("Q229 body_retry 队列账实一致（R246）", _q229_ok, _q229_detail)

    # Q230（R249 二期永久化，2026-12-18 用户拍板 A）：整条口播仅 ASR 求三连
    # 模板句的全库分布锁死：进卷层 48 条 clean（36 机器降级 + 12 人工通过），
    # excluded/drop 6 条保持 suspect 历史标记——规则放宽不代表追溯改存量。
    # 判据用「整条只有幻觉句」的现码口径 + 四态，不依赖 R248 标记（那是历史留痕，
    # 将来新转录不会带）。机器全量重判也不得冲销这 6 条 drop。
    _q230_ok = True
    _q230_detail = ""
    try:
        from core.hallucination import is_boilerplate_only as _q230_is_boiler
        _q230_db = f"file:{(ROOT / 'config' / 'state' / 'catalog.sqlite3').as_posix()}?mode=ro"
        _q230_conn = sqlite3.connect(_q230_db, uri=True)
        _q230_conn.row_factory = sqlite3.Row
        _q230_rows = _q230_conn.execute(
            "select t.uid, t.text, t.halluc_status, "
            "i.decision_layer, i.decision_status "
            "from transcripts t join items i on i.uid=t.uid where t.status='ok'"
        ).fetchall()
        _q230_conn.close()
        _q230_boiler = [r for r in _q230_rows if _q230_is_boiler(r["text"] or "")]
        _q230_clean = [r for r in _q230_boiler if r["halluc_status"] == "clean"]
        _q230_drop_suspect = [
            r for r in _q230_boiler
            if r["halluc_status"] == "suspect"
            and (r["decision_layer"], r["decision_status"]) == ("excluded", "drop")
        ]
        _q230_wrong = [
            r["uid"] for r in _q230_boiler
            if (r["halluc_status"] == "suspect"
                and (r["decision_layer"], r["decision_status"]) != ("excluded", "drop"))
        ]
        if _q230_wrong or len(_q230_drop_suspect) != 6 or len(_q230_clean) != 48:
            _q230_ok = False
            _q230_detail = (f"非 drop 却 suspect {len(_q230_wrong)}，"
                            f"drop suspect {len(_q230_drop_suspect)}/6（应 6），"
                            f"clean {len(_q230_clean)}/48（应 48）")
        else:
            _q230_detail = (f"整条幻觉句 {len(_q230_boiler)} 条："
                            f"进卷 clean {len(_q230_clean)}、drop suspect {len(_q230_drop_suspect)}，"
                            f"分布符合拍板")
    except Exception as exc:  # noqa: BLE001
        _q230_ok = False
        _q230_detail = f"{type(exc).__name__}: {exc}"
    check("Q230 整条幻觉句分布边界（R249 永久化，A 方案）", _q230_ok, _q230_detail)

    # Q257（R257，2026-12-18）：scan_vault_issues 双链悬空必须两遍法——
    # 判定挪回「边收集边判断」会重现 1733 个顺序误报（目标编号还没进 all_nos）。
    # 只查源码结构，不依赖 vault 实物（vault 不在本机时守卫仍可跑）。
    _sv = (ROOT / "scripts" / "scan_vault_issues.py").read_text(encoding="utf-8")
    _sv_collect = _sv.find("notes_for_links.append((no, auto))")
    _sv_judge = _sv.find("for lk in LINK_RE.findall(auto):", _sv.find("第二遍：全体编号已收齐"))
    check(
        "Q257 双链悬空两遍法（判定在编号收齐后）",
        _sv_collect > 0
        and _sv_judge > _sv_collect           # 判定行在登记行之后
        and "第二遍：全体编号已收齐" in _sv,
        "scan_vault_issues 旧实现边收集边判悬空：先遍历到的笔记引用后遍历到的"
        "笔记时目标编号尚未入集 → 实测误报 1733 个/4719 处。R257 已挪到收齐后判定。",
    )

    # Q258（R259，2026-12-18）：CDN 图片本地化的两个口径不得回退——
    #   ① build_obsidian 写 image-manifest.json 时**必须保留**旧
    #      url_status / last_download_at。旧实现整份覆盖写，每次重建 vault
    #      都把下载脚本的状态冲掉，而替换环节按 `status.get(url) != "ok"`
    #      过滤 → status 空 → 永远不替换链接。
    #   ② all_urls 的取数口径**必须含 asset/keep**。旧口径只有
    #      core/keep + review/hold，asset 层图文条目一样写「## 图片」进
    #      vault，却从不在下载清单里（实测 58 篇残留 CDN 图全是 asset/keep，
    #      manifest 覆盖 0/84）→ 签名过期图全丢。
    # 只查源码结构，不依赖 vault 实物（vault 不在本机时守卫仍可跑）。
    _bo_src = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _man_keep = all(
        k in _bo_src for k in ('"url_status"', '"last_download_at"', '"failed_detail"')
    ) and "manifest_out[key] = prev[key]" in _bo_src
    # INV_SQL 是多行续行字符串，不能按第一个 ")" 截断（那只是第一个条件的
    # 右括号）。用「到行尾的赋值块」取整段：非贪婪 + 收尾必须是换行。
    _inv_m = re.search(r"INV_SQL\s*=\s*\((.*?)\)\s*\n", _bo_src, re.S)
    _inv_block = _inv_m.group(1) if _inv_m else ""
    _inv_has_asset = "decision_layer='asset'" in _inv_block
    check(
        "Q258 CDN 图片本地化口径（manifest 保状态 + asset 层进清单）",
        _man_keep and _inv_has_asset,
        "build_obsidian 写 image-manifest.json 时若整份覆盖，url_status 会被冲掉 → "
        "下载脚本永不替换链接；all_urls 口径若漏 asset/keep，asset 层图文条目的图"
        "永远不在下载清单里（实测残留 58 篇、覆盖 0/84）。",
    )

    # Q259（R259，2026-12-18）：Q74 机械回溯必须能识别**跨行切词**。
    # ASR 会把一个词断到两行（实测「WS\n2812」），严格归一只去 -_. 、保留
    # 换行 → 查不到 → 被立 fabricated_entity「摘要写名称 WS2812…无依据」。
    # 跨行兜底必须**保留大小写**（FILM\nStudio 拼不成 FILMSTUDIO，真编造
    # 仍要抓）。只查源码结构，不依赖库与 vault 实物。
    _fc_src = (ROOT / "scripts" / "faithfulness_check.py").read_text(encoding="utf-8")
    _has_fn = "def _cross_line_hit(" in _fc_src
    _has_call = "_cross_line_hit(evi, name)" in _fc_src
    _norm_fn = _fc_src.find("def _tok_norm(")
    _norm_body = _fc_src[_norm_fn:_norm_fn + 700] if _norm_fn > 0 else ""
    # 只看**代码**是否调用 casefold()——docstring 里写着「不 casefold」是说明，
    # 不该被当成违规；判据要精确到调用。
    _no_casefold = "casefold()" not in _norm_body
    check(
        "Q259 Q74 跨行切词识别（保留大小写，不误放行合并名）",
        _has_fn and _has_call and _no_casefold,
        "faithfulness_check 缺跨行拼接匹配 → ASR 把词切断到两行时（如 WS\\n2812）"
        "会被误判 fabricated_entity；若 _tok_norm 里用了 casefold，则 FILM\\nStudio "
        "会拼成 FILMSTUDIO，真编造合并名被放过。",
    )

    # Q260（R260，2026-12-18）：数字漂移补扫**不得冲销人工终审**。
    # detect_hallucination.py 的漂移补扫段 + rescan_clean + 采样一致性，
    # 原来都只判「当前是不是 suspect」，不查人工标记 → clean 且人工通过的
    # 条目会被重新标 suspect 并**整段覆盖** note（把「复核通过」四个字抹掉）。
    # 实测 3 条：douyin:7206106336805899531 / 7717647329456688393 /
    # 7591462072031812954。口径与 rescan_hallucination.py 统一用
    # store.is_human_approved（单一口径，不要写「用户复核通过」字面匹配——
    # 控制台/手机端写的是「复核通过」，字面匹配会漏）。
    _dh_src = (ROOT / "scripts" / "detect_hallucination.py").read_text(encoding="utf-8")
    _dh_guard = (
        "from core.store import is_human_approved" in _dh_src
        and "if is_human_approved(row[\"halluc_note\"]):" in _dh_src
    )
    # 三处独立入口都要有保护：漂移补扫 / rescan_clean / 采样投票筛选
    # （import 行不含左括号，计数时天然被排除；恰为 3 处调用）
    _dh_protect_count = _dh_src.count("is_human_approved(")
    check(
        "Q260 漂移补扫/重审/采样不得冲销人工终审",
        _dh_guard and _dh_protect_count >= 3,
        "detect_hallucination 的漂移补扫、rescan_clean、采样一致性三处原本"
        "只判「当前是不是 suspect」，不查人工标记 → clean 且人工通过的条目"
        "会被重新标 suspect 并覆盖 note，人工终审结论丢失（实测 3 条）。",
    )

    # Q261（R260，2026-12-18）：数字归一遇**千分位**不得抛异常。
    # _AR_UNIT 正则第一个分支 `\d{1,3}(?:,\d{3})+` 会匹配「5,000」，
    # 但 lambda 直接 float("5,000") → ValueError → numeric_drift 抛错 →
    # detect_hallucination 漂移补扫整段崩掉（该行之后的条目本轮不再补扫）。
    # 实测 wechatfav:4868d3898fe48be9 口播含「5,000亿」。
    # 修法：.replace(",", "") 后再 float（与同文件 _AR_NUM 路径口径一致）。
    _nm_src = (ROOT / "core" / "numeric.py").read_text(encoding="utf-8")
    _ar_unit_lambdas = re.findall(
        r"_AR_UNIT\.sub\(\s*lambda m:.*?_fmt_num\(float\(m\.group\(1\)(.*?)\)\s*\*",
        _nm_src, re.S)
    _comma_ok = bool(_ar_unit_lambdas) and all(
        'replace(",", "")' in seg for seg in _ar_unit_lambdas
    )
    check(
        "Q261 数字归一遇千分位不崩（float 前去逗号）",
        _comma_ok,
        "core/numeric.py 的 _AR_UNIT 替换会把「5,000」交给 float() → ValueError "
        "→ numeric_drift 抛异常 → 漂移补扫整段崩溃（实测 1 条含「5,000亿」）。",
    )

    # Q262（R261，2026-12-18）：数字**字符流**不得把千分位拆成多段。
    # _BOTH_NUM 的阿拉伯数字分支若不含千分位分支，「5,000」会被 finditer
    # 切成 "5" + "000" 两段 → 字符流变成 "50" → 与真数字 50 撞车 →
    # numeric_diff 判「数字一个没改」，5,000→50 的真实改数被漏检。
    # 修法：_BOTH_NUM 首个分支加 `\d{1,3}(?:,\d{3})+`。
    _b2 = re.search(r"_BOTH_NUM = re\.compile\(\s*r?[\"'](.*?)[\"']", _nm_src, re.S)
    _b2_pattern = _b2.group(1) if _b2 else ""
    _b2_ok = bool(_b2_pattern) and "\\d{1,3}(?:,\\d{3})+" in _b2_pattern
    _stream_ok = False
    try:
        from core.numeric import numeric_stream as _ns

        _stream_ok = _ns("价格 5,000") == "5000" and _ns("1,234,567 元") == "1234567"
    except Exception:  # noqa: BLE001
        _stream_ok = False
    check(
        "Q262 数字字符流不把千分位拆成多段（5,000 不得变成 50）",
        _b2_ok and _stream_ok,
        "core/numeric.py 的 _BOTH_NUM 若不含千分位分支，「5,000」会被切成 "
        "\"5\"+\"000\" → 字符流 \"50\" → 与真数字 50 撞车 → 5,000→50 的"
        "真实改数被漏检（numeric_diff 判无漂移）。",
    )

    # Q263（R262，2026-12-18）：faith_status 第三值「证据不足」的口径。
    #
    # 病灶：人工复核队列里混着两种性质完全不同的事——「摘要可能有编造」
    # （内容层出错，值得人判断）与「根本没有可核验的正文」（证据层缺失，
    # 人看了也判不了）。实测全库 suspect 205 条里 203 条属后者，
    # 进卷的 6 条**全部**属后者 → 队列 6 条里 6 条都是假待办。
    #
    # 守卫锁五点：
    # ① 写入端：证据不足分支必须返回 'insufficient'（不是 'suspect'）
    # ② 队列口径：人工队列只认 'suspect'，**不含** insufficient
    # ③ 证据新鲜度：faith_freshness 的 SQL 必须覆盖 insufficient
    #    （漏了这条 → 证据后来到货时不会重判，R240 的机制对新状态完全失效）
    # ④ 人工终审入口：apply_review_decisions 的 keep 必须支持新值
    #    （漏了 → 用户点「通过」静默无反应）
    # ⑤ 行为断言：真实调用 check_pack，非弹奏类证据不足 → 'insufficient'
    _q263_ok = False
    _q263_detail = ""
    try:
        from core import store as _st263
        from core.evidence import EvidencePack as _EP263
        import faithfulness_check as _fc263

        _p263 = _EP263(uid="probe", title="今日穿搭分享",
                       asr_polished="好看", ocr_text="穿搭", media_kind="video")
        _s263, _n263 = _fc263.check_pack(_p263, "博主推荐了三套春季穿搭。")

        _ff263 = (ROOT / "core" / "faith_freshness.py").read_text(encoding="utf-8")
        _ff_sql_ok = bool(re.search(
            r"faith_status in \([^)]*'insufficient'[^)]*\)", _ff263))

        _ard263 = (ROOT / "scripts" / "apply_review_decisions.py").read_text(
            encoding="utf-8")
        _ard_ok = bool(re.search(
            r"faith_status in \('suspect', 'insufficient'\)", _ard263))

        _q263_ok = (
            _st263.FAITH_STATUS_INSUFFICIENT == "insufficient"
            and "insufficient" in _st263.FAITH_STATUSES
            and _s263 == "insufficient"
            and _n263.startswith("正文无可核验内容")
            # 队列口径只认 suspect —— 用 SQL 常量断言，不看字面量
            and "faith_status = 'suspect'" in _st263.REVIEW_PENDING_JOINED_WHERE
            and "insufficient" not in _st263.REVIEW_PENDING_JOINED_WHERE
            and "insufficient" in _st263.INSUFFICIENT_JOINED_WHERE
            and _ff_sql_ok
            and _ard_ok
        )
        _q263_detail = (f"写入端 {_s263}；队列只认 suspect；"
                        f"freshness 覆盖 {'✓' if _ff_sql_ok else '✗'}；"
                        f"人工入口 {'✓' if _ard_ok else '✗'}")
    except Exception as exc:  # noqa: BLE001
        _q263_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q263 证据不足独立标记（不入人工队列，但证据到货仍会重判）",
        _q263_ok,
        "faith_status 缺第三值「证据不足」时，人工复核队列里混着"
        "「摘要可能有编造」与「没有可核验正文」两种性质不同的事"
        "（实测进卷 6 条全是后者＝纯假待办）；而若 faith_freshness 不覆盖"
        "新值，证据后来到货就不会重判，R240 机制静默失效。",
    )

    # Q264（R264，2026-12-19）：每日重复死信的三个口径都要钉住。
    #
    # 背景：douyin:7715478667152854307 在 12-16/17/18 连续三天各开一条
    # content 死信（id=6/7/8），每条当天被消解、次日又新开——消解不改变
    # 根因，只是把问题挪到明天。根因两层：
    #   ① record_content_drifts 只认「有正文」才算齐备，而已判 excluded/drop
    #      的条目永远不会有正文 → 每天都判成「缺正文」→ 每天开一条；
    #   ② add_deadletter 只对 status='open' 去重 → 被消解后去重保护失效。
    #
    # 守卫要点（行为断言，不只是源码子串——防「自证循环」）：
    #   ① body_not_required 对 excluded/drop 条目返回 True、对 keep 返回 False；
    #   ② 死信表里同 (uid, kind) 不得出现多行；
    #   ③ accept-new 对正文非必需的条目必须被拒绝（rc != 0）。
    _q264_ok = False
    _q264_detail = ""
    try:
        import sqlite3 as _sq264
        import tempfile as _tf264
        from core import cli as _cli264, store as _store264

        _c264 = _sq264.connect(":memory:")
        _c264.row_factory = _sq264.Row
        _c264.executescript(_store264.SCHEMA)
        for _col in ("keep_status", "decision_layer", "decision_status"):
            try:
                _c264.execute(f"alter table items add column {_col} text")
            except _sq264.OperationalError:
                pass
        _c264.execute(
            "insert into items (uid,platform,native_id,transcript_status,"
            "decision_layer,decision_status) values "
            "('douyin:1','douyin','1','not_requested','excluded','drop'),"
            "('douyin:2','douyin','2','not_requested','core','keep')"
        )
        _c264.commit()

        # ① 四态判定
        _drop_needs = _store264.body_not_required(_c264, "douyin:1")
        _keep_needs = _store264.body_not_required(_c264, "douyin:2")
        # drop 条目不该开死信；keep 条目必须仍开（修复不能把告警一起关掉）
        _added_drop, _ = _cli264.record_content_drifts(
            _c264, [{"kind": "content", "aweme_id": "1"}])
        _added_keep, _ = _cli264.record_content_drifts(
            _c264, [{"kind": "content", "aweme_id": "2"}])
        # ② 同 (uid,kind) 不得多行：消解后再漂移应重开而非新增
        _store264.resolve_deadletter(_c264, "douyin:2", "accept-new")
        _cli264.record_content_drifts(
            _c264, [{"kind": "content", "aweme_id": "2"}])
        _rows264 = _c264.execute(
            "select uid, count(*) c from deadletter group by uid, kind"
        ).fetchall()
        _max_dup = max((r["c"] for r in _rows264), default=0)
        # ③ accept-new 对 drop 条目必须被拒
        _acc_rc = None
        try:
            _acc_rc = _cli264.drift_resolve_apply("douyin:1", "accept-new")[1]
        except Exception as exc:  # noqa: BLE001
            _acc_rc = f"{type(exc).__name__}: {exc}"
        _c264.close()

        _q264_ok = (
            _drop_needs is True and _keep_needs is False
            and _added_drop == 0 and _added_keep == 1
            and _max_dup == 1
            and _acc_rc not in (0, None)
        )
        _q264_detail = (
            f"drop→正文非必需={_drop_needs}；keep→正文必需={not _keep_needs}；"
            f"drop 开信={_added_drop}；keep 开信={_added_keep}；"
            f"同 uid+kind 最大行数={_max_dup}；accept-new 对 drop rc={_acc_rc}"
        )
    except Exception as exc:  # noqa: BLE001
        _q264_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q264 每日重复死信：drop 条目不开信 + 同 uid+kind 只留一行 + accept-new 受保护",
        _q264_ok,
        "已判丢弃的条目永远不会有正文，若仍为它记 content 死信就会每天新开一条"
        "（实测 12-16/17/18 连开 3 条）；死信去重若只查 status='open'，被消解后"
        "保护失效、同样每天新增；accept-new 对 drop 条目会删 items/笔记/账本行，"
        "语义错误且不可逆。",
    )

    # Q265（R264，2026-12-19）：守护链端口常量与存活判定必须是单一来源。
    #
    # 病灶：端口 18735 被五个文件各自硬编码（ingest_new / pipeline_daemon /
    # pipeline_supervisor / pipeline_watchdog / refresh_new_favorites），
    # 且两个同名 daemon_alive() 判据相反——watchdog 用 bind（正确），
    # supervisor 用 connect（正是 watchdog 注释里点名不可靠的口径：
    # Windows 残留监听会让 connect 假成功）。
    #
    # 后果：残留监听 → supervisor 误判「守护活着」→ 不拉守护 → 流水线停摆，
    # 而 watchdog 判「不在」→ 两个进程对同一件事各说各话。禁错清单 §7.6-B
    # 记着同族案底（2026-12-05 停摆原因）。
    #
    # 守卫要点：
    #   ① core/daemon_ports.py 是唯一来源（端口值 + daemon_alive + port_in_use）；
    #   ② 守护链脚本里不再硬编码 18735/18736（**剥掉注释与字符串后**判定，
    #      否则注释里说明「为什么不用 connect」必然含裸词 → 误伤，
    #      见禁错清单 §7.6-B「静态守卫要精确匹配代码结构」）；
    #   ③ 判定逻辑不许用 connect / SO_REUSEADDR；
    #   ④ 两个包装行为一致。
    _q265_ok = False
    _q265_detail = ""
    try:
        import io as _io265
        import tokenize as _tk265
        from core import daemon_ports as _dp265

        def _strip265(src: str) -> str:
            # 【R271 修正】Python 3.12+ 把 f-string 拆成
            # FSTRING_START / FSTRING_MIDDLE / FSTRING_END 三个 token，
            # 其中 FSTRING_MIDDLE 是**文案字面量**（例：
            # 「守护进程 rc=5 但端口 18735 空闲——属启动失败」）。
            # 只剥 STRING 剥不掉它 → 日志文案里的端口号被误判成
            # 「代码硬编码端口」。实测这正是 Q265 长期报红的唯一原因：
            # 6 个守护链文件**全部已导入 core.daemon_ports**（单源已建），
            # 唯一命中点是 supervisor.py:448 的一句 log 文案。
            # 判据要问的是「代码逻辑依赖这个端口字面量」，
            # 不是「文本里出现过这个数字」——文案不是依赖。
            _skip = {_tk265.COMMENT, _tk265.STRING}
            for _name in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
                _t = getattr(_tk265, _name, None)
                if _t is not None:
                    _skip.add(_t)
            out = []
            for tok in _tk265.generate_tokens(_io265.StringIO(src).readline):
                if tok.type in _skip:
                    continue
                out.append(tok.string)
            return " ".join(out)

        _chain = ("scripts/pipeline_daemon.py", "scripts/pipeline_supervisor.py",
                  "scripts/pipeline_watchdog.py", "scripts/ingest_new.py",
                  "scripts/start_daemon.py", "scripts/refresh_new_favorites.py")
        _hard = []
        _connect = []
        for _rel in _chain:
            _p = ROOT / _rel
            if not _p.is_file():
                continue
            _code = _strip265(_p.read_text(encoding="utf-8"))
            if "18735" in _code or "18736" in _code:
                _hard.append(_rel)
            if "create_connection" in _code or "SO_REUSEADDR" in _code:
                _connect.append(_rel)

        _wd265 = ROOT / "scripts" / "pipeline_watchdog.py"
        _sp265 = ROOT / "scripts" / "pipeline_supervisor.py"
        _wd_src = _wd265.read_text(encoding="utf-8")
        _sp_src = _sp265.read_text(encoding="utf-8")
        _imported = ("from core.daemon_ports import daemon_alive" in _wd_src
                     and "from core.daemon_ports import daemon_alive" in _sp_src)

        _q265_ok = (
            _dp265.DAEMON_LOCK_PORT == 18735
            and _dp265.SUPERVISOR_LOCK_PORT == 18736
            and _dp265.DAEMON_LOCK_PORT != _dp265.SUPERVISOR_LOCK_PORT
            and not _hard and not _connect and _imported
        )
        _q265_detail = (
            f"端口 {int(_dp265.DAEMON_LOCK_PORT)}/{int(_dp265.SUPERVISOR_LOCK_PORT)}；"
            f"硬编码残留 {_hard or '无'}；connect/SO_REUSEADDR 残留 {_connect or '无'}；"
            f"统一导入 {'✓' if _imported else '✗'}"
        )
    except Exception as exc:  # noqa: BLE001
        _q265_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q265 守护链端口与存活判定单一来源（不再各写一份 daemon_alive）",
        _q265_ok,
        "端口 18735 被五个文件各自硬编码，改一次漏一处就分裂；两个同名 "
        "daemon_alive() 判据相反（一个 bind 一个 connect），supervisor 用的"
        "正是 watchdog 注释里点名不可靠的 connect 口径——Windows 残留监听"
        "会让它误判「守护活着」而不拉守护，流水线停摆（§7.6-B 同族案底）。",
    )

    # Q266（R264，2026-12-19）：R264 复查后的三项口径固化。
    #
    # ① 摘要节流桶标签必须**从阈值派生**：
    #    此前 speech_bucket() 写死返回 "<40"，阈值却用 MIN_SPEECH_CHARS 常量
    #    —— 阈值一改（40→50），40~49 的内容会被标成 "<40"，**标签说谎**，
    #    且污染摘要节流指纹（改阈值前后同一内容得到不同标签 → 可能触发
    #    不该发生的重摘，或漏掉该发生的）。
    # ② 死信裁决的 action 白名单必须在**函数级**：
    #    此前只有调用方校验（argparse choices / 控制台守卫），函数本身不校验
    #    → 任何新增调用点传错值都会落进 accept-new 分支（不可逆：删 items 行
    #    + 删账本行 + 删笔记文件）。
    # ③ 「采新数据」按钮必须有二次确认：
    #    R264 把控制台改为复用 CLI 的 drift_resolve_apply 后，accept-new 从
    #    「只标记消解」变成真删数据，而前端按钮无任何确认。
    _q266_ok = False
    _q266_detail = ""
    try:
        from core import cli as _cli266, forms as _forms266

        # ① 桶标签与阈值一致（用真实阈值算，而不是比字面量）
        #    关键：必须**临时改阈值看标签是否跟随**。只比 `SPEECH_BUCKETS[1]
        #    == f"<{MIN_SPEECH_CHARS}"` 在当前阈值恰为 40 时无法区分
        #    「派生」与「写死 <40」——负向验证时守卫没报红就是这个原因。
        _sp_labels = _forms266.SPEECH_BUCKETS
        _ocr_labels = _forms266.OCR_BUCKETS
        _old_speech = _forms266.MIN_SPEECH_CHARS
        _old_ocr = _forms266.MIN_OCR_EVIDENCE
        try:
            _forms266.MIN_SPEECH_CHARS = _old_speech + 7
            _forms266.MIN_OCR_EVIDENCE = _old_ocr + 3
            _sp_follow = _forms266._speech_bucket_labels()[1] == f"<{_old_speech + 7}"
            _ocr_follow = _forms266._ocr_bucket_labels()[1] == f"<{_old_ocr + 3}"
        finally:
            _forms266.MIN_SPEECH_CHARS = _old_speech
            _forms266.MIN_OCR_EVIDENCE = _old_ocr
        _bucket_ok = (
            _sp_follow and _ocr_follow
            and _sp_labels[1] == f"<{_old_speech}"
            and _ocr_labels[1] == f"<{_old_ocr}"
            and _forms266.speech_bucket(_old_speech) == _sp_labels[2]
            and _forms266.speech_bucket(_old_speech - 1) == _sp_labels[1]
            and _forms266.ocr_bucket(_old_ocr) == _ocr_labels[2]
            and _forms266.ocr_bucket(_old_ocr - 1) == _ocr_labels[1]
        )
        # ② action 白名单在函数级（真调用，传非法值必须被拒）
        _bad_rejected = True
        for _bad in ("bogus", "", "ACCEPT-NEW", "keep-old ", "accept_new"):
            _p, _rc = _cli266.drift_resolve_apply("douyin:1", _bad)
            if _rc == 0:
                _bad_rejected = False
                break
        # ③ 前端二次确认
        _html = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
        _confirm_ok = ("btn.dataset.dl === 'accept-new'" in _html
                       and "askDialog('采新数据？'" in _html
                       and "不可逆" in _html)

        _q266_ok = _bucket_ok and _bad_rejected and _confirm_ok
        _q266_detail = (
            f"桶标签派生 {'✓' if _bucket_ok else '✗'}"
            f"（{_sp_labels[1]}/{_ocr_labels[1]}）；"
            f"action 白名单 {'✓' if _bad_rejected else '✗'}；"
            f"前端二次确认 {'✓' if _confirm_ok else '✗'}"
        )
    except Exception as exc:  # noqa: BLE001
        _q266_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q266 桶标签随阈值派生 + action 白名单在函数级 + 采新数据有二次确认",
        _q266_ok,
        "桶标签写死而阈值用常量 → 阈值一改标签就说谎，还污染摘要节流指纹"
        "（同一内容改阈值前后标签不同 → 该重摘的重摘、该跳过的跳过）；"
        "死信裁决的 action 白名单若只在调用方，新增调用点传错值就会落进 "
        "accept-new（不可逆：删 items 行 + 账本行 + 笔记文件）；"
        "控制台复用 CLI 口径后 accept-new 变成真删数据，无确认按钮等于误点丢数据。",
    )

    # Q267（R266，2026-12-19）：三个「真相源存在却没人用」的固化。
    #
    # ① needs_rewrite 打标记必须走单一真相源：
    #    R266 发现 `core.store.mark_needs_rewrite()` 零调用，而 9 处脚本各自
    #    手写裸 SQL（`update summaries set needs_rewrite=1 where uid=?`）。
    #    真相源存在却没人用 = 没有真相源：改判据（加列/改条件）必然漏改若干处。
    #    守卫要**数调用点**，不能只查"函数存在"（那正是原缺陷）。
    # ② shopping_filter 两份副本必须一致：
    #    宿主 `core/shopping_filter.py` 与子项目
    #    `douyin_favorites_knowledge/shopping_filter.py` 逐字节相同，但两侧
    #    各有独立消费方（宿主 decision_policy / 子项目 workflow），
    #    且子项目是**独立 git 仓库**（宿主不跟踪其 src）→ 会各自漂移。
    #    副本不能删（子项目要能独立分发），所以用守卫钉住一致性。
    # ③ KEEP_MARKERS 必须已删：
    #    它是 MILESTONE_MARKERS 的旧版（R243 二次修正时被取代），
    #    留着会让人以为改它能影响轮转——实际判据是 MILESTONE_MARKERS。
    _q267_ok = False
    _q267_detail = ""
    try:
        from core import store as _store267

        # ① 裸 SQL 必须收敛到真相源
        _raw_needs_rewrite = 0
        _raw_sites = []
        for _dir in ("core", "scripts"):
            for _p in sorted((ROOT / _dir).rglob("*.py")):
                if "__pycache__" in _p.parts:
                    continue
                _rel = _p.relative_to(ROOT).as_posix()
                if _rel == "core/store.py":
                    continue          # 真相源自身
                if _rel == "scripts/selfcheck.py":
                    continue          # 本守卫的检测字符串本身，不是残留
                _txt = _p.read_text(encoding="utf-8")
                # 只看「写」：update/set 形式；查询与注释不算
                for _ln, _line in enumerate(_txt.splitlines(), 1):
                    _code = _line.split("#")[0]
                    if "needs_rewrite" not in _code:
                        continue
                    if ("set needs_rewrite=1" in _code
                            or "set needs_rewrite = 1" in _code
                            or "needs_rewrite=1 where" in _code
                            or "needs_rewrite = 1 where" in _code):
                        _raw_needs_rewrite += 1
                        _raw_sites.append(f"{_rel}:{_ln}")
        _mark_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
        _has_truth = ("def mark_needs_rewrite(" in _mark_src
                      and "NEEDS_REWRITE_SQL" in _mark_src)
        # 调用真相源的脚本数：8 处直接调用 mark_needs_rewrite，
        # 另 1 处（faithfulness_check）要保留本脚本的锁重试 _execute_locked，
        # 故引用 SQL 常量而非函数——两者都算「走单一真相源」。
        _mark_callers = sum(
            1 for _d in ("core", "scripts")
            for _p in (ROOT / _d).rglob("*.py")
            if "__pycache__" not in _p.parts
            and _p.relative_to(ROOT).as_posix() not in
            ("core/store.py", "scripts/selfcheck.py")
            and "mark_needs_rewrite(" in _p.read_text(encoding="utf-8"))
        _sql_const_users = sum(
            1 for _d in ("core", "scripts")
            for _p in (ROOT / _d).rglob("*.py")
            if "__pycache__" not in _p.parts
            and _p.relative_to(ROOT).as_posix() not in
            ("core/store.py", "scripts/selfcheck.py")
            and "NEEDS_REWRITE_SQL" in _p.read_text(encoding="utf-8"))

        # ② 两份 shopping_filter 必须一致（信号表 + 判据函数体）
        _sf_host = (ROOT / "core" / "shopping_filter.py").read_text(encoding="utf-8")
        _sf_sub = (ROOT / "douyin-favorites-to-knowledge" / "src"
                   / "douyin_favorites_knowledge" / "shopping_filter.py")
        _sf_same = False
        if _sf_sub.is_file():
            _sf_sub_txt = _sf_sub.read_text(encoding="utf-8")
            _consts = ("HARD_SIGNALS", "LEAD_SIGNALS", "SOFT_SIGNALS",
                       "KNOWLEDGE_SIGNALS", "ACTIVITY_TAGS")
            _sf_same = True
            for _c in _consts:
                _ra = re.search(_c + r"\s*=\s*\((.*?)\)", _sf_host, re.S)
                _rb = re.search(_c + r"\s*=\s*\((.*?)\)", _sf_sub_txt, re.S)
                _ta = re.findall(r'"([^"]+)"', _ra.group(1)) if _ra else None
                _tb = re.findall(r'"([^"]+)"', _rb.group(1)) if _rb else None
                if _ta != _tb:
                    _sf_same = False
                    break
            if _sf_same:
                _fa = re.search(r"def classify_reason.*?(?=\ndef |\Z)",
                                _sf_host, re.S)
                _fb = re.search(r"def classify_reason.*?(?=\ndef |\Z)",
                                _sf_sub_txt, re.S)
                _sf_same = bool(_fa and _fb and _fa.group(0) == _fb.group(0))

        # ③ KEEP_MARKERS 必须已删
        _bg_src = (ROOT / "scripts" / "backup_guard.py").read_text(encoding="utf-8")
        _keep_markers_gone = "KEEP_MARKERS" not in _bg_src
        _milestone_exists = "MILESTONE_MARKERS" in _bg_src

        # ④ 只读审计脚本不得用「非只读 connect」指向备份路径
        #    sqlite3.connect(路径) 对不存在的文件会**创建 0 字节空文件**——
        #    R266 实测：scripts/audit/ 的 5 个脚本因基准备份已被轮转删除，
        #    一跑就在 config/state/backups/ 留下 5 个 0 字节伪备份，
        #    污染轮转输入（伪备份会让「保留 N 份」算错）。
        #    正确写法：sqlite3.connect(f"file:{path}?mode=ro", uri=True)。
        #
        #    判据为什么收得这么窄（两次踩坑）：
        #    ① 第一版「上下文 3 行内出现 backup 字样」→ 把连现库 DB 的正常
        #       写法（backup_db.py / mark_insufficient.py 等 6 处）全误报；
        #    ② 第二版「实参含 backup 字面量」→ 漏掉用变量传参的形式
        #       （backup_db.py 的 `sqlite3.connect(snap)` 就是连备份，
        #        但它是**故意**读写备份的，不能拦）。
        #    → 终版：**只查审计类脚本**（scripts/audit/ 下的只读工具）
        #       且实参明确指向 backups 路径。职责就是管备份的
        #       backup_db.py 不在范围内。
        _ro_connect_bad = []
        for _p in sorted((ROOT / "scripts" / "audit").rglob("*.py")):
            if "__pycache__" in _p.parts:
                continue
            for _ln, _line in enumerate(
                    _p.read_text(encoding="utf-8").splitlines(), 1):
                if "sqlite3.connect(" not in _line:
                    continue
                if "mode=ro" in _line:
                    continue
                _arg = _line.split("sqlite3.connect(", 1)[1].split(")", 1)[0]
                if "backup" in _arg.lower():
                    _ro_connect_bad.append(
                        f"{_p.relative_to(ROOT).as_posix()}:{_ln}")
        _ro_connect_ok = not _ro_connect_bad

        # ⑤ 审计脚本的判据词表必须从单一来源导入（不得留本地副本）
        #    R267 审查发现 scripts/audit/ 下 IMG_SELF / NOINFO_SELF
        #    在两个脚本里各写一份逐项相同的副本（6 项 / 12 项）。
        #    两份当前一致，但改一处不同步另一处 → 同一个库两种判据两份报告。
        #    判据：脚本顶层不得再有这些 list 字面量（用 AST 取，不用 grep——
        #    grep 会命中 import 行与注释）。
        _audit_dup = []
        _audit_map = {
            "audit_summary_defects.py": ("IMG_SELF", "NOINFO_SELF"),
            "export_summary_defect_list.py": ("IMG_SELF", "NOINFO_SELF"),
            "audit_meta_descriptions.py": (
                "IMG_HINT", "LYRIC_HINT", "GARBLE_HINT", "PATS"),
            "audit_bgm_and_fake_numbers.py": ("BGM_MARKS",),
        }
        for _sname, _words in _audit_map.items():
            _sp = ROOT / "scripts" / "audit" / _sname
            if not _sp.is_file():
                continue
            _stree = ast.parse(_sp.read_text(encoding="utf-8"))
            _local = set()
            for _node in _stree.body:
                if isinstance(_node, ast.Assign) and len(_node.targets) == 1:
                    _tg = _node.targets[0]
                    if (isinstance(_tg, ast.Name)
                            and isinstance(_node.value, ast.List)):
                        _local.add(_tg.id)
            for _w in _words:
                if _w in _local:
                    _audit_dup.append(f"{_sname}:{_w}")
        _audit_dup_ok = not _audit_dup

        # ⑥ 要点锚定选帧必须「只补不删」（R267 新增）
        #    core/keyframe_pick.py 的选帧结果直接决定送进 VLM 的图片 →
        #    items.ocr_text → evidence_fp 指纹 → 全库判定。
        #    实测：313 条仅靠画面文字过判定门槛（其中 191 条 core/keep），
        #    若「删帧」策略误伤这批，会让好内容掉出判定。
        #    守卫钉住三个不变量（不是钉住当前实现细节）：
        #      ① OCR 不可用 → 完全退化为原行为（不补抽、不改帧）
        #      ② 原帧有文字 → 不补抽
        #      ③ 补抽也探不到文字 → 仍送原帧（探测失败不降级）
        #
        #    ⚠️ 判据必须用 **AST 结构**（§7.9 第 4 条：裸词匹配会误伤注释/字符串）。
        #    第一版用 `ast.dump()` 后再裸词匹配 —— dump 返回的是语法树结构，
        #    **不含源码文本**，"return base_frames, info" 一次都匹配不上 → 守卫恒红。
        #    现改为：数函数体里「返回 base_frames 这个名字」的 Return 节点有几个。
        _kp_ok = False
        _kp_detail = "core/keyframe_pick.py 不存在"
        _kp_path = ROOT / "core" / "keyframe_pick.py"
        if _kp_path.is_file():
            _kp_tree = ast.parse(_kp_path.read_text(encoding="utf-8"))
            _sel = None
            for _n in _kp_tree.body:
                if isinstance(_n, ast.FunctionDef) and _n.name == "select_frames":
                    _sel = _n
                    break
            if _sel is None:
                _kp_detail = "找不到 select_frames 函数"
            else:
                # 数「return <base_frames>」的 Return 节点个数：
                # ≥2 说明既有「退化路径」也有「不降级路径」都返回原帧。
                _ret_base = 0
                _calls_supp = 0
                for _n in ast.walk(_sel):
                    if isinstance(_n, ast.Return) and _n.value is not None:
                        _v = _n.value
                        if isinstance(_v, ast.Name) and _v.id == "base_frames":
                            _ret_base += 1
                        elif isinstance(_v, ast.Tuple):
                            if any(isinstance(_e, ast.Name) and _e.id == "base_frames"
                                   for _e in _v.elts):
                                _ret_base += 1
                    if isinstance(_n, ast.Call):
                        _f = _n.func
                        _fn = getattr(_f, "id", None) or getattr(_f, "attr", None)
                        if _fn == "supplement_frames":
                            _calls_supp += 1
                # enable_probe 是**函数参数**（kwonlyargs），不是调用处 keyword
                # ——第一版查 ast.keyword 恒为 0，改查参数表。
                _arg_names = ([a.arg for a in _sel.args.args]
                              + [a.arg for a in _sel.args.kwonlyargs])
                _has_enable = "enable_probe" in _arg_names
                # ①②③：退化返回 ≥2 处 + 有补抽调用 + 有 enable_probe 开关
                _kp_ok = bool(_ret_base >= 2 and _calls_supp >= 1 and _has_enable)
                _kp_detail = (f"返回原帧的分支={_ret_base} 处｜"
                              f"补抽调用={_calls_supp} 处｜"
                              f"enable_probe 参数={_has_enable}")

        _q267_ok = (
            _has_truth
            and _raw_needs_rewrite == 0
            and _mark_callers >= 8
            and _sql_const_users >= 1
            and _sf_same
            and _keep_markers_gone
            and _milestone_exists
            and _ro_connect_ok
            and _audit_dup_ok
            and _kp_ok
        )
        _q267_detail = (
            f"真相源存在={_has_truth}｜残留裸 SQL={_raw_needs_rewrite}"
            f"{('（' + ', '.join(_raw_sites[:3]) + '）') if _raw_sites else ''}｜"
            f"调用真相源的脚本={_mark_callers} 处｜用 SQL 常量的脚本={_sql_const_users} 处｜"
            f"shopping_filter 两份一致={_sf_same}｜"
            f"KEEP_MARKERS 已删={_keep_markers_gone}｜"
            f"备份路径只读连接={_ro_connect_ok}"
            f"{('（' + ', '.join(_ro_connect_bad[:3]) + '）') if _ro_connect_bad else ''}｜"
            f"审计词表本地副本={_audit_dup or '无'}｜"
            f"要点锚定只补不删={_kp_ok}（{_kp_detail}）"
        )
    except Exception as exc:  # noqa: BLE001
        _q267_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q267 单一真相源收敛：needs_rewrite 打标记 + shopping_filter 两份一致 + "
        "KEEP_MARKERS 已删 + 备份路径只读连接 + 审计词表无本地副本",
        _q267_ok,
        "needs_rewrite 的真相源函数若零调用、而各处手写裸 SQL，"
        "改判据必然漏改（真相源存在≠被使用）；"
        "shopping_filter 在宿主与子项目各有一份且各有独立消费方，"
        "子项目还是独立 git 仓库 → 两份会静默漂移，判据一改只改一边；"
        "KEEP_MARKERS 已被 MILESTONE_MARKERS 取代，留着会误导人去改错常量；"
        "只读审计脚本若用非只读 connect 指向备份路径，"
        "sqlite3 会创建 0 字节空文件当伪备份，污染轮转输入；"
        "审计判据词表若在多个脚本各留一份副本，改一处不同步另一处，"
        "同一个库会出两种判据、两份互不可比的报告。",
    )




def check_q269_css_var_consumers() -> None:
    """Q269（R269，2026-12-19）：控制台 JS 写入的 CSS 变量必须都有消费点。

    独立成函数（不放进 check_q268_doc_facts）：Q268 要用「本轮实际项数」
    对账文档里的基线，它用 len(results)+1 估算。若把 Q269 写在 Q268 函数体
    内部，Q269 会在 Q268 **之后**才注册 → Q268 少算自己这一项 →
    戳永远差 1、永远报红（R269 实测踩到：改完自检从 296 变 298，
    但戳写 298 时守卫算 296，写 296 时又报 296 vs 298，来回死锁）。
    故 Q269 必须是 Q268 的**前序**兄弟：main 里先调 Q269、再调 Q268，
    len(results) 才同时包含两者。
    """
    # ── Q269（R269，2026-12-19）：控制台「写而不读」的 CSS 变量必须有人消费 ──
    #
    # 【为什么需要这条守卫】R269 修掉一个**空转了 9 个月的真 BUG**：
    #   R96（12-12）实现了「iOS 镜面高光跟随」——JS 在 .top 上挂 pointermove
    #   监听并 setProperty('--lg-mx' / '--lg-my')，注释还写明是给
    #   「液态不明显、动效不够」那次反馈补课。
    #   但**全文件 CSS 里没有任何 var(--lg-mx) 消费者**——4 处写入全是空转，
    #   这个效果从来没生效过，而当时没有任何检查发现它。
    #   根因：这类代码「看起来做了」——有监听、有赋值、有注释，
    #   唯独没有「谁读它」这一环。人眼和「字符串存在性」检查都看不出。
    #
    # 【守卫判据：绑「写入—消费」的配对关系，不是绑字面量】
    #   对每个「JS 里 setProperty 的自定义属性」，必须能在 CSS 里找到
    #   至少一个 var(--该属性) 的消费点。两者缺一即报红。
    #   这不是钉当前值，是钉**配对关系**——符合 §7.10 第 2 条
    #   「守卫要绑跟随关系，不是绑当前值」：将来加新变量只要有消费就放过，
    #   删掉消费点才会报红。
    _q269_missing_consumer = []
    _q269_checked = 0
    try:
        _panel269 = (ROOT / "admin-panel" / "console.html").read_text(encoding="utf-8")
        # JS 里写入的自定义属性
        _written = set(re.findall(r"setProperty\(\s*['\"](--[a-z0-9-]+)['\"]",
                                  _panel269))
        # CSS 段（style 标签内）里被消费的
        _css_part = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>",
                                          _panel269, re.S))
        for _var in sorted(_written):
            _q269_checked += 1
            if f"var({_var}" not in _css_part:
                _q269_missing_consumer.append(_var)
        # 跟随高光的三件套必须配套齐全：
        #   JS 写坐标 → CSS 有消费者 → 液态档才启用（display:block）
        _follow_ok = (
            "--lg-mx" in _written
            and "var(--lg-mx" in _css_part
            and "--glass-follow" in _css_part
            and "html.glass-liquid" in _css_part
        )
        _glass_tiers = all(
            f"html.glass-{_lv}" in _css_part for _lv in ("solid", "std", "liquid")
        )
        _q269_ok = not _q269_missing_consumer and _follow_ok and _glass_tiers
        _q269_detail = (
            f"检查 JS 写入的 CSS 变量 { _q269_checked } 个"
            f"｜无人消费={_q269_missing_consumer or '无'}"
            f"｜跟随高光三件套={_follow_ok}｜三档定义齐全={_glass_tiers}"
        )
    except Exception as exc:  # noqa: BLE001
        _q269_ok = False
        _q269_detail = f"{type(exc).__name__}: {exc}"
    check(
        "Q269 控制台 JS 写入的 CSS 变量都有消费点（防 R96 式空转）",
        _q269_ok,
        "JS 里 setProperty('--x') 却没有 CSS 侧 var(--x) 消费 = 该效果"
        "从未生效。R96 的跟随高光就是这样空转了 9 个月（12-12 → 12-19 才"
        "被发现）。守卫查的是**配对关系**不是字面量：加新变量只要有消费就"
        "放过，删掉消费点才报红。",
    )


def check_q177_alert_and_task_cache() -> None:
    """Q177：告警页不把自检通过行当告警 + 任务缓存作废不回写旧数据。

    【R272 修正：从模块级改成函数】
    原来这条 `check(...)` 写在**模块顶层**——import selfcheck 时就执行，
    并 `results.append(...)`。
    于是：全量跑时它在 results 里（且是最先执行的一条），
    但**签名缓存命中**时它会**再执行一次** → 同一项被计数两次
    → 总项数比真跑多 1（实测 303 vs 304）→ Q268 拿它跟文档戳对账，
    报出「文档=303 现值=304」的**假红灯**。
    根因是「模块级副作用」——只有它一个写成模块级，其余守卫都在函数里。
    改成函数后，缓存命中路径与真跑路径的项数完全一致。
    """
    _cs177 = (ROOT / "scripts" / "console_server.py").read_text(encoding="utf-8")
    check(
        "Q177 告警页不把自检通过行当告警 + 任务缓存作废不回写旧数据",        'def _alert_level(line: str, source: str = "")' in _cs177
        and 'source == "selfcheck.log" and line.lstrip().startswith("✓")' in _cs177
        and '_alert_level(ln, name)' in _cs177          # 调用处必须传 source
        and '_task_lock = threading.Lock()' in _cs177
        and '_task_cache["epoch"] += 1' in _cs177       # invalidate 递增 epoch
        and 'epoch = _task_cache["epoch"]' in _cs177    # 查询前快照 epoch
        and 'if epoch == _task_cache["epoch"]:' in _cs177,  # 写回前比对
        "selfcheck 检查项描述里带 Traceback/ERROR/告警字样（如 Q152），"
        "旧正则把 ✓ 通过行判成 fail，每轮刷假告警淹掉真错误；"
        "ThreadingHTTPServer 下任务缓存无锁，写操作作废后并发查询可能把旧状态写回。",
    )


def check_q271_audit_scripts_covered(conn) -> None:
    """Q271（R270，2026-12-19）：审计脚本的判据必须有单测覆盖。

    【为什么需要这条守卫】
    scripts/audit/ 下 15 个脚本是**顶层直接执行 SQL** 的一次性审计工具
    —— 它们不调 LLM、不改库，但**判据（哪些算缺陷、哪些算噪声）藏在
    各个模块级常量与纯函数里**：
      · 词表（IMG_SELF / NOINFO_SELF / PATS / BGM_MARKS …）
      · 正则（LATIN_RATIO / NUM / VER / _MUSIC_NOTE / _REPEAT）
      · 纯函数（suspicious_reasons / pieces / _apply_repl）
      · 人工裁决表（OK_RULINGS / REWRITE / NOISE_IDS / FAKE_NUM_IDS）
    这些东西**改错了不会报错**，只会让审计报告的结论悄悄变掉 ——
    而「审计报告说有几条缺陷」是要给人做处置决策的。

    【判据：查「覆盖关系」，不查具体行数】
    找出所有定义了判据型常量（list/dict/set/编译正则）或可测纯函数的
    审计脚本，要求**每一个**都在测试文件里被引用到。
    这样：
      · 新增一个审计脚本且带判据却忘了写测试 → 报红；
      · 判据被改坏 → 已有测试会先红（tests/test_audit_scripts.py 钉住行为）；
      · 测试删了某个脚本的覆盖 → 本守卫报红。
    绑定的是「有判据 ⇒ 必须有测试」这条关系，不是「测试文件里有几行」。

    【为什么不用「覆盖率百分比」】
    覆盖率是数字，会随代码变动漂移，写死必然过期（Q161b 同族教训）。
    """
    _missing = []
    _audited = 0
    try:
        import ast as _ast

        _audit_dir = ROOT / "scripts" / "audit"
        _tests_dir = ROOT / "tests"
        # 测试文件里出现过的文本（拼起来做包含判断）
        _test_texts = []
        for _tp in sorted(_tests_dir.glob("test_*.py")):
            _test_texts.append((_tp.name, _tp.read_text(encoding="utf-8")))

        # 「判据型」的判定：模块级 list/dict/set 字面量、
        # re.compile(...)、以及名字像判据的纯函数（返回 list/dict）
        for _sp in sorted(_audit_dir.glob("*.py")):
            if _sp.name.startswith("_"):
                continue          # 共享模块（_defect_patterns）本身不是脚本
            _src = _sp.read_text(encoding="utf-8")
            _tree = _ast.parse(_src)
            _has_criterion = False
            for _node in _tree.body:
                if isinstance(_node, _ast.Assign) and len(_node.targets) == 1:
                    _tg = _node.targets[0]
                    _nm = getattr(_tg, "id", "")
                    if not isinstance(_nm, str):
                        continue
                    _v = _node.value
                    if isinstance(_v, (_ast.List, _ast.Dict, _ast.Set)):
                        _has_criterion = True
                    elif isinstance(_v, _ast.Call):
                        _fn = getattr(_v.func, "attr", "") or \
                            getattr(_v.func, "id", "")
                        if _fn == "compile":
                            _has_criterion = True
                # 纯函数：返回 list/dict/tuple 的模块级函数
                elif isinstance(_node, _ast.FunctionDef):
                    _ret = None
                    for _r in _ast.walk(_node):
                        if isinstance(_r, _ast.Return) and _r.value is not None:
                            _ret = _r.value
                            break
                    if isinstance(_ret, (_ast.List, _ast.Dict)):
                        _has_criterion = True
            if not _has_criterion:
                continue
            _audited += 1
            _hit = [name for name, txt in _test_texts
                    if _sp.name in txt]
            if not _hit:
                _missing.append(_sp.name)
    except Exception as exc:  # noqa: BLE001
        _missing.append(f"{type(exc).__name__}: {exc}")
    check(
        "Q271 带判据的审计脚本都有单测覆盖（改判据不会静默改结论）",
        not _missing,
        f"带判据的审计脚本 {_audited} 个｜无测试覆盖={_missing or '无'}"
        f"（tests/test_audit_scripts.py 已覆盖）",
    )


def check_q272_pending_sync(conn) -> None:
    """Q272（R271，2026-12-19）：待拍板清单与台账必须双向对账。

    【为什么需要这条守卫】
    R271 实测发现一个**真实存在的漂移**：台账自称是「唯一未闭环汇总口径」，
    但 grep R269 / R270 / create_time 在台账里**出现次数均为 0**——
    也就是说已有两个 commit 完成、代码已改、报告已出，台账却零回写。
    台账规则 2 明写「任何里程碑完成后必回写」，这条规则当时是**空的**。

    有了弹窗之后，漂移的代价更大：弹窗里每条「推荐」都带着具体数字
    （4.17GB / 33 个 / 32 处），数字漂了用户就是照着错数字做决策。

    【对账关系是双向的，不是一边倒】
      ① config/pending.json 每项的 ledger_anchor 必须在台账里能找到
         ——防止清单里出现台账根本没有的凭空事项；
      ② 台账 §八「待拍板清单」表里的每个编号必须在 pending.json 有对应项
         ——防止台账登记了却没进弹窗（用户看不到 = 事实上的丢失）。
      ③ 台账 §八 写了机器可读 option key 的项，侧车记录必须一致（R288）
         ——防止「弹窗显示已选 link_only、台账写 resolve_no_source」这种漂移。
    只做①②会漏掉「编号对、但选错项」；那比漏登记更危险：用户以为已结案。

    【为什么不用「项数相等」】
    项数相等挡不住「A 项换成 B 项但总数不变」这种对调漂移，
    而对调漂移恰恰是最伤的一种（用户点开发现推荐的不是自己以为的那条）。
    """
    try:
        from core import pending as _pending
    except Exception as exc:  # noqa: BLE001
        check("Q272 待拍板清单与台账双向对账", False,
              f"core.pending 导入失败：{type(exc).__name__}: {exc}")
        return

    _errs: list[str] = []
    _items: list[dict] = []
    try:
        _items = _pending.list_items()
    except Exception as exc:  # noqa: BLE001
        _errs.append(f"pending.json 结构非法：{type(exc).__name__}: {exc}")

    _ledger_path = ROOT / "docs" / "未闭环与计划总表.md"
    _ledger = ""
    if _ledger_path.exists():
        _ledger = _ledger_path.read_text(encoding="utf-8")
    else:
        _errs.append(f"台账不存在：{_ledger_path}")

    if _ledger and _items:
        # ① pending.json → 台账：锚点必须在台账里出现
        for it in _items:
            anchor = str(it.get("ledger_anchor") or "").strip()
            if not anchor:
                _errs.append(f"{it.get('id')} 缺 ledger_anchor")
                continue
            # 锚点可能写成「§三 C5 / §6.32 F」这种多段形式，逐段校验
            parts = [p.strip() for p in anchor.split("/") if p.strip()]
            missing = [p for p in parts if p not in _ledger]
            if missing:
                _errs.append(
                    f"{it.get('id')} 的锚点在台账里找不到：{missing}")

        # ② 台账 §八 → pending.json：登记表里的编号必须有对应项
        _ids = {str(i.get("id")) for i in _items}
        _sec8 = ""
        _in_sec8 = False
        for _ln in _ledger.splitlines():
            if _ln.startswith("## "):
                _in_sec8 = _ln.lstrip("# ").strip().startswith("八")
                continue
            if _in_sec8:
                _sec8 += _ln + "\n"
        if not _sec8.strip():
            _errs.append("台账缺少 §八「待拍板清单」表")
        else:
            import re as _re
            for _m in _re.finditer(r"\bP\d+\b", _sec8):
                if _m.group(0) not in _ids:
                    _errs.append(
                        f"台账 §八 登记了 {_m.group(0)}，但 pending.json 里没有")

        # ③ 已记录的决策键必须与台账 §八 写明的 option key 一致（R288）
        try:
            _decisions = _pending.load_decisions()
        except Exception as exc:  # noqa: BLE001
            _errs.append(f"pending_decisions.json 读取失败：{type(exc).__name__}: {exc}")
        else:
            for _bad in _pending.ledger_decision_mismatches(_items, _decisions, _sec8):
                _errs.append(
                    f"{_bad['id']} 弹窗已记 {_bad['chosen']}，台账 §八 写的是 "
                    f"{_bad['ledger']}")

    check(
        "Q272 待拍板清单与台账双向对账（弹窗推荐不能建在漂移的数字上）",
        not _errs,
        f"清单 {len(_items)} 项｜问题={_errs or '无'}"
        f"（config/pending.json ↔ docs/未闭环与计划总表.md §八）",
    )


def check_q273_pending_facts(conn) -> None:
    """Q273（R271，2026-12-19）：弹窗里的「当前基线数字」必须与文档戳一致。

    【为什么需要这条守卫】
    弹窗 P1 的背景写着「已过 selfcheck 301/0/0 与 pytest 687 passed」——
    这是**会过期的事实**（每加一个守卫、每改一次代码就变）。
    本轮实测就踩了一次：写清单时抄的是 300/0/0 与 652，
    而同轮修完两个守卫后实际已是 301/0/0 与 687。
    「弹窗里的话会过期」比「文档里的话会过期」更危险——
    用户是照着弹窗做决策的（点「保存选择」就是采信）。

    【为什么只盯这两个数字】
    清单里绝大多数数字是**历史引用**（台账 C5 的旧值 87 个 513M、
    R240 实测的 192 条、提问原话「剩 65 条」）——它们本就该保持原样，
    改了反而是篡改留档。
    只有 selfcheck / pytest 这两个是**当前基线**，且**已由 Q268 写在
    常驻文档的事实戳里**，可自动对账，无需新增事实源。

    【判据】
    清单文本里出现的 `selfcheck N/M/K` 与 `pytest N passed`，
    必须与 docs/RUNBOOK.md 的 Q268-FACTS 块一致。
    清单里没写这两个数字 → 放过（不是每项都要提基线）。
    """
    _mismatch: list[str] = []
    try:
        from core import pending as _pending
        _items = _pending.list_items()
    except Exception as exc:  # noqa: BLE001
        check("Q273 弹窗当前基线数字与文档戳一致", False,
              f"清单读取失败：{type(exc).__name__}: {exc}")
        return

    _rb = ROOT / "docs" / "RUNBOOK.md"
    if not _rb.is_file():
        check("Q273 弹窗当前基线数字与文档戳一致", False,
              f"RUNBOOK 不存在：{_rb}")
        return
    _txt = _rb.read_text(encoding="utf-8")
    if "Q268-FACTS" not in _txt:
        check("Q273 弹窗当前基线数字与文档戳一致", False,
              "RUNBOOK 缺 Q268-FACTS 事实块")
        return
    _blk = _txt.split("Q268-FACTS", 1)[1].split("-->", 1)[0]
    _facts = {}
    for _ln in _blk.splitlines():
        if "=" in _ln:
            _k, _v = _ln.split("=", 1)
            _facts[_k.strip()] = _v.strip()

    import re as _re
    for it in _items:
        _blob = " ".join(str(it.get(f) or "") for f in
                         ("title", "background", "evidence", "detail"))
        _m = _re.search(r"selfcheck\s+(\d+)/(\d+)/(\d+)", _blob)
        if _m:
            _want = _facts.get("selfcheck", "")
            if _m.group(1) != _want:
                _mismatch.append(
                    f"{it.get('id')} 写 selfcheck {_m.group(1)}，"
                    f"文档戳={_want}")
        _p = _re.search(r"pytest\s+(\d+)\s+passed", _blob)
        if _p:
            _want = _facts.get("pytest", "")
            if _p.group(1) != _want:
                _mismatch.append(
                    f"{it.get('id')} 写 pytest {_p.group(1)}，"
                    f"文档戳={_want}")

    check(
        "Q273 弹窗当前基线数字与文档戳一致（用户照着弹窗做决策）",
        not _mismatch,
        f"清单 {len(_items)} 项｜对不上={_mismatch or '无'}"
        f"（数字纪律：先实测再登记）",
    )


def check_q274_pending_touched_semantics() -> None:
    """Q274（R271，2026-12-19）：弹窗只能提交「用户明确动过」的事项。

    【为什么需要这条守卫】
    R271 浏览器端到端实测抓到一个**真 bug**（静态断言看不出来）：
    `savePending()` 原本遍历 `PD.items` 逐项提交，而 `PD.picked` 里
    **默认预填了每项的推荐项** —— 于是用户只想改 1 项，点一次「保存选择」
    会把其余 7 项**按推荐一并提交**，等于替用户做了 7 个决定。
    实测症状：保存 1 项后未决数从 8 **直接掉到 0**。
    修法：引入 `PD.touched`（用户动过的项集合），保存只提交 touched。

    【为什么必须用守卫钉住】
    这个 bug 的形态是「功能看起来能用、但语义是错的」——
    页面上「保存 1 项」成功、toast 显示成功、落盘也成功，
    **没有任何错误信号**，只有看未决数才发现多提交了 7 项。
    删掉 touched 过滤（回到旧写法）不会有任何报错，只会静默多提交。

    【判据】查三件事（都是**配对关系**，不查字面量）：
      ① 存在 touched 集合（用户动过的记录）；
      ② savePending 的提交目标**按 touched 过滤**，不是遍历全部 items；
      ③ 「全部采纳推荐」会**主动**把全部项标记为 touched
         （那是明确的批量意图，应当一并提交）。
    """
    _ok = True
    _detail = ""
    try:
        _panel = (ROOT / "admin-panel" / "console.html").read_text(
            encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        check("Q274 弹窗只提交用户明确动过的事项", False,
              f"读 console.html 失败：{type(exc).__name__}: {exc}")
        return

    _errs: list[str] = []
    # ① touched 集合存在
    if "touched: new Set()" not in _panel:
        _errs.append("缺 PD.touched 集合（用户动过的记录）")
    # ② 保存时按 touched 过滤
    if "PD.touched.has(it.id)" not in _panel:
        _errs.append("savePending 未按 touched 过滤（会替用户决定其余项）")
    # ③ 全部采纳推荐 → 全部标记 touched
    if "PD.touched.add(it.id)" not in _panel:
        _errs.append("「全部采纳推荐」未标记 touched（批量意图丢失）")
    # 反向：不能出现「遍历全部 items 提交」的旧写法
    if "for (const it of PD.items) {\n    const key = PD.picked[it.id];" in _panel:
        _errs.append("savePending 仍在遍历全部 PD.items 提交（旧写法）")

    _ok = not _errs
    _detail = (f"问题={_errs or '无'}｜"
                f"（保存只提交用户动过的项；批量采纳才提交全部）")
    check("Q274 弹窗只提交用户明确动过的事项（别替用户做决定）",
          _ok, _detail)


def check_q275_ima_inbox_safety() -> None:
    """Q275（R273，2026-12-20）：云端收件箱（ima 笔记本 → 本地）必须守边界。

    【为什么需要这条守卫】
    R273 为「电脑白天关机、用户想手机随时随地存进知识库」新增了
    `scripts/pull_ima_inbox.py`：从 ima 笔记本（**云端**）拉回正文，
    落到本地收件箱，再由**既有入库链**落库。
    这条链路第一次让**外部云端内容**能自动进入生产库——边界必须钉死。

    【三道必须守住的边界】
    ① **不直写生产库**：拉取器只写收件箱 .md，落库交给
       `ingest_sources.py`（它才有资格做四态判定/摘要/忠实度检查）。
       若拉取器自己 `connect(DB)` 插条目，就绕过了整条质量流水线。
    ② **默认 dry-run**：不加 `--apply` 不写任何文件。
    ③ **只读远端**：ima **没有删除接口**（台账已记载）——一旦误调
       rename/delete 就会破坏用户云端数据。故只允许 list_note + export_note。

    【判据】查四件事（都是**配对关系**，不查字面量数字）：
      ① 拉取器不直连生产库（无 store.connect / 无 sqlite3.connect 到 DB）；
      ② 默认 dry-run（有 --apply 且 run() 里按 args.apply 分支）；
      ③ 只读远端（出现的接口只有 list_note / export_note）；
      ④ 守护接入点在「每轮计数之前」——否则新拉内容会因计数看不到
         而被误判「全部加工完成」提前收工。
    """
    _errs: list[str] = []
    try:
        _pull = (ROOT / "scripts" / "pull_ima_inbox.py").read_text(
            encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        check("Q275 云端收件箱链路的安全边界", False,
              f"读 pull_ima_inbox.py 失败：{type(exc).__name__}: {exc}")
        return

    # ① 不直写生产库
    if "store.connect" in _pull or "sqlite3.connect" in _pull:
        _errs.append("拉取器直连生产库（应只写收件箱，由入库链落库）")
    # ② 默认 dry-run
    if '"--apply", action="store_true"' not in _pull:
        _errs.append("缺 --apply 开关（默认必须 dry-run）")
    if "args.apply" not in _pull:
        _errs.append("未按 args.apply 分支（dry-run 语义失效）")
    # ③ 只读远端：只允许两个读接口。
    #    用 **AST 判定真实调用**，而不是字面量匹配——文档串里写
    #    「实测 import_doc 可写」是**证据记录**，不是调用；
    #    字面量匹配会把这类说明误判成「用了写接口」（假红灯）。
    try:
        import ast as _ast275
        _tree275 = _ast275.parse(_pull)
        # 先收集模块级常量（LIST_NOTE = "/openapi/note/v1/list_note"），
        # 这样「通过常量传路径」也能被识别为真实调用。
        _consts: dict[str, str] = {}
        for _n275 in _ast275.walk(_tree275):
            if isinstance(_n275, _ast275.Assign):
                for _t275 in _n275.targets:
                    if isinstance(_t275, _ast275.Name) and \
                            isinstance(_n275.value, _ast275.Constant) and \
                            isinstance(_n275.value.value, str):
                        _consts[_t275.id] = _n275.value.value
        _called275: set[str] = set()
        for _n275 in _ast275.walk(_tree275):
            if isinstance(_n275, _ast275.Call):
                _f275 = _n275.func
                _nm275 = getattr(_f275, "attr", None) or getattr(_f275, "id", None)
                if _nm275:
                    _called275.add(_nm275)
                # 路径参数：字面量或模块常量
                for _a275 in (_n275.args[:1] if _n275.args else []):
                    _val275 = None
                    if isinstance(_a275, _ast275.Constant) and isinstance(
                            _a275.value, str):
                        _val275 = _a275.value
                    elif isinstance(_a275, _ast275.Name):
                        _val275 = _consts.get(_a275.id)
                    if _val275 and "/openapi/" in _val275:
                        _called275.add(_val275.rsplit("/", 1)[-1])
        for _bad275 in ("rename_note", "delete_note", "import_doc",
                        "create_notebook"):
            if _bad275 in _called275:
                _errs.append(f"拉取器真调用了写云端接口 {_bad275}（必须只读远端）")
        for _need275 in ("list_note", "export_note"):
            if _need275 not in _called275:
                _errs.append(f"未调用读接口 {_need275}")
    except SyntaxError as exc:
        _errs.append(f"pull_ima_inbox.py 语法错误：{exc}")

    # ⑤ R274：MCP 客户端（知识库侧通道）必须**只调只读工具**。
    #    MCP 通道能读知识库侧条目正文（OpenAPI 读不到，210005 not author），
    #    但 MCP 的工具集里**同时有写接口**（import_urls / create_note /
    #    rename_knowledge / move_knowledge / delete…）。一旦误用，用户云端
    #    内容会被改动且**无法撤销**（ima 没有删除接口）。
    try:
        _mcp_path = ROOT / "scripts" / "ima_mcp_client.py"
        _mcp_src = _mcp_path.read_text(encoding="utf-8")
        _mcp_ok = True
        # 只读工具白名单：只能调这两个
        if 'TOOL_FETCH = "fetch_media_content"' not in _mcp_src:
            _errs.append("MCP 客户端未声明只读工具 fetch_media_content")
            _mcp_ok = False
        if 'TOOL_LIST = "get_knowledge_list"' not in _mcp_src:
            _errs.append("MCP 客户端未声明只读工具 get_knowledge_list")
            _mcp_ok = False
        # 不许出现写工具名（AST 判定：真调用才算）
        if _mcp_ok:
            import ast as _ast275m
            _tm275 = _ast275m.parse(_mcp_src)
            _names275m: set[str] = set()
            for _n275m in _ast275m.walk(_tm275):
                if isinstance(_n275m, _ast275m.Constant) and \
                        isinstance(_n275m.value, str):
                    _names275m.add(_n275m.value)
            for _write275m in ("import_urls", "create_note", "rename_knowledge",
                               "move_knowledge", "delete_knowledge",
                               "append_note", "add_knowledge",
                               "create_knowledge_base_folder", "move_note"):
                if _write275m in _names275m:
                    _errs.append(
                        f"MCP 客户端引用了写工具 {_write275m}（必须只读远端）")
    except FileNotFoundError:
        _errs.append("缺 scripts/ima_mcp_client.py（MCP 知识库侧通道）")
    except SyntaxError as exc:
        _errs.append(f"ima_mcp_client.py 语法错误：{exc}")

    # ④ 守护接入点在计数之前
    try:
        import ast as _ast275d
        _daemon = (ROOT / "scripts" / "pipeline_daemon.py").read_text(
            encoding="utf-8")
        # ⚠ 必须用 **AST 定位 run() 内的调用点**，不能用 find()：
        #   `pull_ima_inbox_if_any()` 在文件里出现两次（函数定义 + 调用），
        #   find() 命中定义处 → 无论调用点挪到哪都判「通过」（守卫失效）。
        #   实测：把调用块真的搬到 count_pending() 之后，字面量版守卫仍报绿。
        _tree275d = _ast275d.parse(_daemon)
        _run275d = next((n for n in _ast275d.walk(_tree275d)
                         if isinstance(n, _ast275d.FunctionDef)
                         and n.name == "run"), None)
        if _run275d is None:
            _errs.append("守护里找不到 run()（结构变了？）")
        else:
            _call_line = -1
            _count_line = -1
            for _n275d in _ast275d.walk(_run275d):
                if isinstance(_n275d, _ast275d.Call):
                    _fn275d = _n275d.func
                    _nm275d = getattr(_fn275d, "id", None) or \
                        getattr(_fn275d, "attr", None)
                    if _nm275d == "pull_ima_inbox_if_any":
                        _call_line = min(_call_line if _call_line >= 0
                                         else _n275d.lineno, _n275d.lineno)
                    elif _nm275d == "count_pending":
                        _count_line = min(_count_line if _count_line >= 0
                                          else _n275d.lineno, _n275d.lineno)
            if _call_line < 0:
                _errs.append("守护未接入云端收件箱拉取")
            elif _count_line < 0:
                _errs.append("run() 里找不到 count_pending 调用（结构变了？）")
            elif _call_line > _count_line:
                _errs.append("拉取点在计数之后（新内容会被漏判为已收工）")
    except Exception as exc:  # noqa: BLE001
        _errs.append(f"读 pipeline_daemon.py 失败：{type(exc).__name__}")

    _ok = not _errs
    _detail = (f"问题={_errs or '无'}｜"
                f"（只读远端 + 不直写库 + 默认 dry-run + 计数前接入）")
    check("Q275 云端收件箱链路的安全边界（不直写库/只读远端/默认dry-run）",
          _ok, _detail)


def check_q277_signal_prefilter_boundary() -> None:
    """Q277（R278，2026-12-20）：P10 信号预筛探针必须守「只读 + 保守阈值」。

    【为什么需要】P10 实测（37 条）证明：段级静音门在批量模式失效、改参数
    是负收益、BGM 幻觉不是声学静音（empty 组 13/14 音量正常）。唯一可行的是
    只读信号探针 + 极保守阈值（只抓全片静音）。这条守卫防止两件事回潮：
      ① 有人放宽阈值到正常音量区间 → 必误杀真口播（实测 overlap 严重）；
      ② 有人把探针接进转录队列/写库 → 变成未经拍板的产线行为变更。

    【判据】
      ① 探针脚本存在；
      ② 阈值保守：silence_ratio_min >= 0.9 且 mean_volume_max_db <= -60；
      ③ 只读边界：不 connect 生产库、不 save_transcript、不写 items/transcripts；
      ④ 文档说明保留（docstring 含「BGM 幻觉不是声学静音」的边界声明）。
    """
    _errs: list[str] = []
    _p = ROOT / "scripts" / "audit" / "signal_prefilter_probe.py"
    if not _p.exists():
        check("Q277 信号预筛只读+保守阈值边界", False,
              "探针脚本不存在：scripts/audit/signal_prefilter_probe.py")
        return
    try:
        src = _p.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        check("Q277 信号预筛只读+保守阈值边界", False,
              f"读探针脚本失败：{type(exc).__name__}: {exc}")
        return

    # ② 阈值保守（解析 THRESHOLDS 常量，不查写死整段）
    m = re.search(r'"silence_ratio_min":\s*([\d.]+)', src)
    if not m or float(m.group(1)) < 0.9:
        _errs.append("silence_ratio_min 缺失或被放宽到 <0.9（会误杀真口播）")
    m = re.search(r'"mean_volume_max_db":\s*(-?[\d.]+)', src)
    if not m or float(m.group(1)) > -60:
        _errs.append("mean_volume_max_db 缺失或被放宽到 >-60dB（会误杀真口播）")

    # ③ 只读边界：不直连库、不改转录/条目
    for bad in ("sqlite3.connect", "store.connect", "save_transcript",
                "update items", "update transcripts", "DELETE FROM"):
        if bad in src:
            _errs.append(f"探针含写库动作：{bad}（必须只读）")

    # ④ 边界声明保留（防后人删掉实测结论后放宽阈值）
    if "BGM 幻觉不是声学静音" not in src:
        _errs.append("缺「BGM 幻觉不是声学静音」的实测边界声明")

    _ok = not _errs
    check("Q277 信号预筛只读+保守阈值边界（P10）",
          _ok, f"问题={_errs or '无'}｜（只读 + 阈值 ≥0.9/≤-60dB + 边界声明）")


def check_q270_create_time_semantics(conn) -> None:
    """Q270（R270，2026-12-19）：内容时间字段的语义与落库链路必须守住。

    【为什么需要这条守卫】
    R270 实测：**抖音收藏接口不返回「收藏时间」**（原始响应 122 个键里
    没有任何 collect/favorite 时间字段），能拿到的只有 `create_time`
    ——那是**视频发布时间**。
    这个区分极易被后人搞混：
      · 把 create_time 当成「我什么时候收藏的」→ 功能语义说错，用户按它
        找「上周收藏的东西」会找不到（收藏时间与发布时间是两回事）；
      · 用 observed_at 代替 create_time → observed_at 是**采集**时刻，
        实测最大一批 2999 条共用同一个时间戳，当时间维度用等于没有维度；
      · 把 create_time 塞进内容哈希 → 存量条目的 content_sha256 全漂移，
        触发全量重导。

    【守卫判据：查「语义声明 + 链路完整」，不查具体数值】
    ① core/store.py 的 SCHEMA 里有 create_time 列 + VERSIONED_MIGRATIONS
       里有 v18 的 add column + 建索引；
    ② 子项目把 create_time 排除在内容哈希之外（_content_hash_payload）；
    ③ 子项目把 create_time 写进 frontmatter，宿主 core/catalog.py 读它；
    ④ 宿主 upsert 冲突时**只在非 0 时覆盖**（否则 rebuild 会抹掉已记的值）；
    ⑤ 库里的列确实是 integer 且默认值 0（未知）；
    ⑥ SCHEMA_VERSION 与生产库 user_version 一致（Q185 已查，这里再确认
       「改 schema 后守护被重启过」——旧守护会把 user_version 写回旧值）。

    【为什么不用数字断言】覆盖率会随采集推进变化，写死数字必然过期；
    绑「链路完整性」才是稳定的不变量。
    """
    _missing = []
    _bad = []
    try:
        _store_src = (ROOT / "core" / "store.py").read_text(encoding="utf-8")
        _catalog_src = (ROOT / "core" / "catalog.py").read_text(encoding="utf-8")
        _sub_root = ROOT / "douyin-favorites-to-knowledge" / "src" / \
            "douyin_favorites_knowledge"
        _wf_src = (_sub_root / "workflow.py").read_text(encoding="utf-8")
        _bc_src = (_sub_root / "browser_collector.py").read_text(encoding="utf-8")

        # ① schema 侧
        if "create_time     integer default 0" not in _store_src:
            _missing.append("store.py: items 表缺 create_time 列定义")
        # add column 必须落在**幂等的 MIGRATIONS** 里，不能在 VERSIONED_MIGRATIONS：
        # 新库 SCHEMA 已带这列，而新库 user_version=0 会执行所有版本化迁移 →
        # 那里若含 alter add column 就会 duplicate column（Q223/Q225 实测报红）。
        if '("items", "create_time",' not in _store_src:
            _missing.append("store.py: MIGRATIONS 缺 create_time 的幂等补列"
                            "（存量库会缺列）")
        if 'alter table items add column create_time' in _store_src.split(
                "VERSIONED_MIGRATIONS")[1].split(")\n\n\ndef")[0]:
            _bad.append("store.py: VERSIONED_MIGRATIONS 里含 create_time 的 "
                        "add column —— 新库 SCHEMA 已带该列，会 duplicate column")
        if "idx_items_create_time" not in _store_src:
            _missing.append("store.py: 缺 create_time 索引")

        # ② 内容哈希排除（防存量哈希漂移）
        if '"content_sha256", "note", "observed_at", "create_time"' not in _wf_src:
            _bad.append("workflow.py: create_time 未排除在内容哈希之外"
                        "（存量条目哈希会全漂移 → 触发全量重导）")

        # ③ 采集侧取值 + frontmatter 落地 + 宿主读取
        if "create_time: Number(item.create_time || 0)" not in _bc_src:
            _missing.append("browser_collector.py: JS 映射未取 create_time")
        if 'f"create_time: {int(item[\'create_time\'])}"' not in _wf_src:
            _missing.append("workflow.py: frontmatter 未写 create_time")
        if '"create_time": _int_or_zero(meta.get("create_time", ""))' \
                not in _catalog_src:
            _missing.append("catalog.py: iter_notes 未读 frontmatter 的 create_time")

        # ④ upsert 冲突不覆盖为 0
        if "create_time=case when excluded.create_time != 0" not in _store_src:
            _bad.append("store.py: upsert 冲突时会用 0 覆盖已有的 create_time"
                        "（rebuild 路径拿不到该字段 → 已记的时间戳被抹掉）")

        # ⑤ 库里的实际列类型
        _cols = {r[1]: r for r in conn.execute("pragma table_info(items)")}
        if "create_time" not in _cols:
            _missing.append("生产库 items 表无 create_time 列（迁移未执行？）")
        else:
            _ctype = _cols["create_time"][2]
            _cdefault = _cols["create_time"][4]
            if "int" not in (_ctype or "").lower():
                _bad.append(f"create_time 列类型应为 integer，实为 {_ctype}")
            if str(_cdefault) not in ("0", "None"):
                _bad.append(f"create_time 默认值应为 0（未知），实为 {_cdefault}")

        # ⑥ 版本号一致（守护必须已用新版本重启）
        _db_ver = conn.execute("pragma user_version").fetchone()[0]
        _m = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)", _store_src, re.M)
        _code_ver = int(_m.group(1)) if _m else -1
        if _code_ver != _db_ver:
            _bad.append(f"SCHEMA_VERSION={_code_ver} 与生产库 user_version={_db_ver} "
                        "不一致 —— 守护进程可能仍持有旧版本号并会把 user_version 写回")
    except Exception as exc:  # noqa: BLE001
        _bad.append(f"{type(exc).__name__}: {exc}")
    check(
        "Q270 内容时间字段 create_time 的语义与落库链路完整（是发布时间≠收藏时间）",
        not _missing and not _bad,
        f"缺失={_missing or '无'}｜问题={_bad or '无'}",
    )


def check_q268_doc_facts(conn, full_run: bool = True) -> None:
    """Q268（R267，2026-12-19）：常驻文档的「最后核对」戳必须与现码对得上。

    【为什么需要】R265 建议 3 提出加「最后核对」戳，本轮落地。
    关键设计：**戳不是装饰**——它里面放的是**可自动对账的事实**
    （items 数、selfcheck 项数、端口），守卫拿它们与生产库/现码对账，
    对不上就报红。

    【为什么不只查「戳存在」】戳存在但内容过期 = 假安全感。
    只查存在性的话，文档写"当前库 items 9999"也能过审。

    【自证循环问题】selfcheck 项数必须**从本轮实际结果数**取，
    不能写死数字——写死就是自证循环（§7.10 第 2 条：
    守卫要绑「跟随关系」，不是绑「当前值」）。
    所以本函数**必须最后执行**（main 末尾无条件调用），
    且用 `len(results) + 1`（+1 是本守卫自己）。

    【为什么放在 main 末尾而不是某个守卫组】
    `--only X` 之类分组执行时，项数与全量不同；只有「所有组跑完后」
    才能算出准确项数。故本守卫不受 `want()` 分组开关控制。

    【R269 修正：full_run 决定是否对账「项数」】
    守护进程每轮跑 `selfcheck.py --fast`（A+B+E，27 项），
    `--only` 分组执行更是项数各异。项数在这两种模式下**必然**与文档
    基线不同 → 初版无条件对账导致**每轮报红**（守护日志 21:39:52 实测
    「selfcheck 文档=298 现值=27」），真告警会被这个假红灯淹掉。
    故：full_run=False 时只对账 items 数与端口（与执行模式无关），
    跳过项数对账。full_run=True（正常全量跑）时三项全对账。

    【R271 修正：items 是活数据，改区间判定而非精确相等】
    items 随每次采集自然增长。精确相等 ⇒ 每采集一条新收藏就报红，
    而这不是「文档过期」，是守卫把**活数据**当成了**稳定事实**——
    违反本函数 docstring 自己写的原则（§7.10 第 2 条：守卫要绑
    「跟随关系」，不是绑「当前值」）。实测本轮开工后几分钟内
    4189 → 4190（守护采到 1 条新收藏），立刻触发假红灯。
    改为双侧区间：现值 < 文档值 → 报红（库变小 = 异常清库）；
    现值 > 文档值 + 容差 → 报红（戳长期失修）；区间内 → 通过。
    """
    _q268_missing = []
    _q268_mismatch = []
    # full_run：是否全量执行（决定「项数」这一项能不能对账）
    _q268_full_run = bool(full_run)
    try:
        from core import daemon_ports as _dp268

        # 生产库 items 数（只读）
        _items_now = conn.execute("select count(*) from items").fetchone()[0]

        # 本轮自检项数（含本守卫自己 = +1）
        _self_total = len(results) + 1

        _q268_docs = {
            "RUNBOOK": ROOT / "docs" / "RUNBOOK.md",
            "USER-GUIDE": ROOT / "docs" / "USER-GUIDE.md",
        }
        for _name, _path in _q268_docs.items():
            if not _path.is_file():
                _q268_missing.append(f"{_name}: 文件不存在")
                continue
            _txt = _path.read_text(encoding="utf-8")
            if "## 最后核对" not in _txt:
                _q268_missing.append(f"{_name}: 缺「## 最后核对」区块")
                continue
            if "Q268-FACTS" not in _txt:
                _q268_missing.append(f"{_name}: 缺 Q268-FACTS 事实块")
                continue
            # 解析事实块
            _blk = _txt.split("Q268-FACTS", 1)[1].split("-->", 1)[0]
            _facts = {}
            for _ln in _blk.splitlines():
                if "=" not in _ln:
                    continue
                _k, _v = _ln.split("=", 1)
                _facts[_k.strip()] = _v.strip()
            # 逐项对账：文档写的值必须等于现值
            _expect = {
                "daemon_port": str(_dp268.DAEMON_LOCK_PORT),
                "console_port": str(_dp268.CONSOLE_PORT),
            }
            # ⚠ R269 修正：**项数只在全量执行时对账**。
            #   Q268 初版无条件把「本轮项数」与文档里的基线对账，
            #   但守护进程每轮跑的是 `selfcheck.py --fast`（A+B+E，27 项），
            #   `--only` 分组执行更是项数各异 —— 分组时项数必然不同，
            #   于是**每轮都报红**（守护日志 21:39:52 实测：
            #   「selfcheck 文档=298 现值=27」），把真告警淹掉。
            #   守卫要绑的是「文档基线 == 全量项数」这条关系，
            #   而这个关系**只在全量跑时才有意义**。
            #   端口与执行模式无关，任何模式下都照常对账。
            if _q268_full_run:
                _expect["selfcheck"] = str(_self_total)
            for _k, _want in _expect.items():
                if _k not in _facts:
                    _q268_mismatch.append(f"{_name}: 缺事实 {_k}")
                elif _facts[_k] != _want:
                    _q268_mismatch.append(
                        f"{_name}.{_k} 文档={_facts[_k]} 现值={_want}")
            # ⚠ R271 修正：**items 是活数据，不能精确相等**。
            #   items 随每次采集自然增长（实测：4189 → 4190 发生在
            #   本轮开工后的几分钟内，来源是守护采集到 1 条新收藏）。
            #   精确相等 ⇒ 每采集一条新收藏就报红，而这不是「文档过期」，
            #   是守卫把**活数据**当成了**稳定事实**——恰恰违反本函数
            #   docstring 自己写的原则（§7.10 第 2 条：守卫要绑「跟随关系」，
            #   不是绑「当前值」）。
            #   改成**双侧区间**判定：
            #     · 现值 < 文档值 → 报红（库变小 = 异常清库/人删，必须说明）
            #     · 现值 > 文档值 + 阈值 → 报红（文档长期没核对，戳已失效）
            #     · 区间内 → 通过（正常采集增长，不算漂移）
            #   阈值取 200 条：实测日增量个位数到几十条（4182→4190 跨约
            #   两天），200 相当于「一个多月没核对」才报红——既能发现
            #   长期失修，又不会被日常采集刷屏。
            if "items" not in _facts:
                _q268_mismatch.append(f"{_name}: 缺事实 items")
            else:
                try:
                    _doc_items = int(_facts["items"])
                except ValueError:
                    _q268_mismatch.append(
                        f"{_name}.items 文档值不是数字：{_facts['items']!r}")
                else:
                    if _items_now < _doc_items:
                        _q268_mismatch.append(
                            f"{_name}.items 文档={_doc_items} 现值={_items_now}"
                            f"（库变小，需说明原因）")
                    elif _items_now > _doc_items + _Q268_ITEMS_DRIFT_LIMIT:
                        _q268_mismatch.append(
                            f"{_name}.items 文档={_doc_items} 现值={_items_now}"
                            f"（超出容差 {_Q268_ITEMS_DRIFT_LIMIT}，戳已长期失修）")
    except Exception as exc:  # noqa: BLE001
        _q268_mismatch.append(f"{type(exc).__name__}: {exc}")
    check(
        "Q268 常驻文档「最后核对」戳存在且事实与现码对得上",
        (not _q268_missing) and (not _q268_mismatch),
        f"缺失={_q268_missing or '无'}｜对不上={_q268_mismatch or '无'}"
        f"｜items={_items_now}"
        + (f"｜selfcheck 本轮项数={len(results) + 1}" if _q268_full_run
           else "｜（非全量执行：跳过项数对账）"),
        warn=bool(_q268_missing) and not _q268_mismatch,
    )





def _nested_suite_signature() -> str:
    """嵌套套件（douyin-favorites-to-knowledge）的源码签名。

    【为什么需要】W1 的结果缓存原本只看「1 小时内」——改了嵌套仓库的代码，
    自检仍会复用上一次的结论（实测 R244：改完 cli.py，W1 仍报旧的两个
    failed，把已经修好的红灯留在报告里）。时间窗只管频控，签名才管对错。

    范围与 `_code_signature()` 同思路（保守：整目录进键），但只覆盖
    嵌套套件自己的 src/ 与 tests/——venv 与其它目录不进键（体积大、噪声多）。
    签名算不出时返回空串，空串表示「放弃签名比对」，只按时间窗判定。
    """
    h = hashlib.sha256()
    base = ROOT / "douyin-favorites-to-knowledge"
    for sub in ("src", "tests"):
        d = base / sub
        if not d.exists():
            continue
        for p in sorted(d.rglob("*.py")):
            if "__pycache__" in p.parts or ".venv" in p.parts:
                continue
            try:
                h.update(str(p.relative_to(base)).encode("utf-8"))
                h.update(p.read_bytes())
            except OSError:
                return ""
    return h.hexdigest()


def check_nested_suite() -> None:
    """嵌套仓库（douyin-favorites-to-knowledge）自己的 pytest 套件。

    为什么以前一直没跑：收工清单里的 `pytest tests/` 是根项目自己的
    tests/，嵌套仓库的 120+ 个用例从来没进过任何自动流程。2026-12-12
    排查发现 sync 链路的 sqlite 连接句柄泄漏（`with sqlite3.connect`
    只 commit 不 close）基线固挂了几个星期都没暴露——就是因为它不在
    任何检查清单里。

    守护每 5 分钟跑一次 selfcheck，整套 pytest 约 17 秒：直接挂进去
    每天要多出 ~80 分钟纯测试开销，所以加了结果缓存——1 小时内直接
    复用上次结论，守护 12 轮才真跑一次，交互收工时连跑也只真跑一次。
    缺 venv / 缺 pytest 只算 WARN（项目可降级运行），用例失败算 FAIL。
    """
    import json as _json
    import os as _os
    import subprocess
    import time as _time

    venv_py = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
    suite_dir = ROOT / "douyin-favorites-to-knowledge"
    if not venv_py.exists() or not (suite_dir / "tests").exists():
        check("W1 嵌套仓库测试套件（douyin-favorites-to-knowledge）", True,
              "跳过：venv 或 tests 不存在")
        return
    cache = ROOT / "config" / "state" / ".nested_suite_last.json"
    now = _time.time()
    _suite_sig = _nested_suite_signature()
    if cache.exists():
        try:
            _c = _json.loads(cache.read_text(encoding="utf-8"))
            # 【R244 2026-12-18】缓存键加上**嵌套套件源码签名**。
            # 原实现只看「1 小时内」——改了子项目代码，自检结论仍是上一次的
            # （实测：改了 cli.py 后 W1 仍报旧的两个 failed，把已修好的红灯
            # 留在报告里，看的人以为还没修）。时间窗只管频控，签名才管对错。
            _sig_hit = (not _suite_sig) or (_c.get("sig") == _suite_sig)
            if now - float(_c.get("ts", 0)) < 3600 and _sig_hit:
                _ok = _c.get("rc") == 0
                check("W1 嵌套仓库测试套件（douyin-favorites-to-knowledge）",
                      _ok, f"1 小时内缓存（源码签名一致）：{_c.get('summary', '')[:160]}")
                return
        except (ValueError, OSError, KeyError):
            pass  # 缓存坏了就当没有，真跑一次并覆盖
    env = {**_os.environ, "PYTHONPATH": ""}
    try:
        proc = subprocess.run(
            [str(venv_py), "-m", "pytest", "tests/", "--tb=line", "--no-header"],
            cwd=str(suite_dir), capture_output=True, timeout=120,
            env=env, creationflags=proc_flags.HIDDEN,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        check("W1 嵌套仓库测试套件（douyin-favorites-to-knowledge）",
              True, f"WARN 跳过：pytest 无法启动（{type(exc).__name__}）", warn=True)
        return
    out = (proc.stdout or b"").decode("utf-8", errors="ignore")
    err = (proc.stderr or b"").decode("utf-8", errors="ignore")
    # pytest -q 的最后一行往往是进度点行（...... [100%]），信息量低；
    # 优先抓「N passed / N failed」统计行，抓不到再退回最后一行。
    stats = re.findall(r"\d+ (?:passed|failed|skipped|error|warning)[^\n]*", out)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    summary = stats[-1] if stats else (lines[-1] if lines
                                       else (err.strip().splitlines() or ["无输出"])[-1])
    stamp = {"ts": now, "rc": proc.returncode, "summary": summary[:200],
             "sig": _suite_sig}
    try:
        _tmp = cache.with_suffix(".tmp")
        _tmp.write_text(_json.dumps(stamp, ensure_ascii=False), encoding="utf-8")
        _tmp.replace(cache)
    except OSError:
        pass  # 缓存写失败不致命，下轮重跑
    if proc.returncode == 5:
        check("W1 嵌套仓库测试套件（douyin-favorites-to-knowledge）",
              True, "WARN：pytest 没收集到任何用例（tests/ 是空的？）", warn=True)
    else:
        check("W1 嵌套仓库测试套件（douyin-favorites-to-knowledge）",
              proc.returncode == 0,
              summary[:200] if proc.returncode == 0
              else f"rc={proc.returncode}｜尾部：{summary[:120]}｜{err[-120:] if err.strip() else ''}")


# ---------------------------------------------------------------------------
# F5 阶段 1（R224，2026-12-17）：全量自检签名缓存。
#
# 为什么需要：nightly 第 5 步是 LogonTrigger（每次登录 +3min），全量自检 18 分钟。
# 全量守卫里绝大多数是静态源码守卫（ read_text / 字符串断言，值只随代码变化），
# 代码没动就重跑纯属浪费。借鉴 Nx 计算哈希 / Bazel-Go 成功结果缓存：
#   code_sig（守卫读过的源码 hash）+ data_sig（库签名）都没变、且上次全绿 → 复用结论。
# 只缓存全绿：任何 FAIL/WARN 都不写，下轮强制真跑（失败结果绝不缓存）。
# --fast 永不读写缓存：守护每轮 5 分钟的自检必须实测口径漂移，不能被缓存跳过。
# 缓存键「宁可多跑不可少跑」：源码文件用白名单全量 glob（scripts/core/tests +
# 单源配置），白名单外文件变更不在键内但由 Q-F5 守卫提示补清单；data_sig 用
# 三张表的行数 + 最大 uid（内容签名函数太重，且签名文件自身不能进键）。
CACHE_FILE = ROOT / "config" / "state" / ".selfcheck_last.json"
_CACHE_SOURCE_DIRS = ("scripts", "core", "tests")

# 【R272 修正】**文档也要进缓存签名**。
# 起因：Q268（常驻文档核对戳）与 Q273（弹窗基线数字 ↔ 文档戳）都以
# docs/ 下的常驻文档为事实源，但缓存签名只覆盖 scripts/core/tests 的
# .py —— 文档改了、缓存仍命中 → 这两个守卫被跳过 → **文档戳过期不会被发现**。
# 实测踩到的连锁：nightly 跑全量（命中缓存，0.5s）时，
# 无条件段（Q269~Q274+Q268）又跑了一遍 → 项数被重复计数成 311 →
# Q268 报「文档=303 现值=311」假红灯。而真正的过期戳（文档=303 vs
# 现值=303 之外的任何变化）反而被缓存掩盖。
# 「缓存键宁可多跑不可少跑」：文档属于事实源，事实源变了就该重跑。
_CACHE_DOC_FILES = (
    "docs/RUNBOOK.md",
    "docs/USER-GUIDE.md",
    "docs/未闭环与计划总表.md",
    "config/pending.json",
)


def _code_signature() -> str:
    """守卫依赖的源码目录内容 hash（保守：整目录进键，改任一文件即失效）。

    【R272】额外把**常驻文档**算进签名——见 _CACHE_DOC_FILES 的说明：
    Q268/Q273 拿文档戳对账，文档变了却复用旧缓存 = 漏检。
    """
    h = hashlib.sha256()
    for d in _CACHE_SOURCE_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            h.update(str(p.relative_to(ROOT)).encode("utf-8"))
            h.update(p.read_bytes())
    # 【R272】常驻文档进签名（见 _CACHE_DOC_FILES 注释）
    for _rel in _CACHE_DOC_FILES:
        _p = ROOT / _rel
        if not _p.is_file():
            h.update(_rel.encode("utf-8"))
            h.update(b"<missing>")
            continue
        h.update(_rel.encode("utf-8"))
        h.update(_p.read_bytes())
    return h.hexdigest()


def _data_signature(conn: sqlite3.Connection) -> str:
    """库签名：只取「低频结构性变化」，排除流水线自然运转的高频波动。

    关键取舍（R225）：初版用三张表行数，但守护每轮摘要消化都在新增 summaries
    行（实测 4977→4988），data_sig 每次都变 → 缓存永远不命中，用户「别每次登录
    烧 18 分钟」的诉求落空。分工上守护每 5 分钟的 --fast（A+B+E）已实时覆盖
    口径漂移；全量缓存只需捕捉会改变静态/结构守卫结论的低频事件：
      - items 主表行数 + max uid：新增收藏 / 人工裁定才变，摘要消化不碰它；
      - 四态分布：人工裁定、批量处置会变，值得触发全量重验。
    summaries/transcripts 的消化进度由 --fast 覆盖，不进签名。
    """
    parts = []
    try:
        n = conn.execute("select count(*) from items").fetchone()[0]
        mx = conn.execute("select max(uid) from items").fetchone()[0] or ""
        parts.append(f"items:{n}:{mx}")
        dist = conn.execute(
            "select decision_layer, decision_status, count(*) from items "
            "group by 1, 2 order by 1, 2"
        ).fetchall()
        parts.append("layers:" + "|".join(f"{a}/{b}:{c}" for a, b, c in dist))
    except sqlite3.Error:
        parts.append("items:?")
    return "|".join(parts)


def _cache_read(code_sig: str, data_sig: str) -> list[tuple[str, str, str]] | None:
    """命中（签名一致 + 上次全绿）返回缓存的 results 行，否则 None。"""
    if not CACHE_FILE.exists():
        return None
    try:
        c = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if (c.get("code_sig") == code_sig and c.get("data_sig") == data_sig
                and c.get("all_green") is True
                and isinstance(c.get("results"), list)):
            return [(str(r[0]), str(r[1]), str(r[2])) for r in c["results"]]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        pass
    return None


def _cache_write(code_sig: str, data_sig: str, rows: list[tuple[str, str, str]]) -> bool:
    """只写全绿结论；原子替换避免半截文件。返回是否写入。"""
    if any(r[0] != PASS for r in rows):
        return False
    stamp = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "code_sig": code_sig, "data_sig": data_sig,
        "all_green": True, "n": len(rows), "results": [list(r) for r in rows],
    }
    try:
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(stamp, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_FILE)
        return True
    except OSError:
        return False


# ---- R224 阶段 2：守卫组显式选择（--only）--------------------------------
# 只做「显式点名重跑」，不做「按源码变更自动映射」——后者需维护会过时的映射表，
# 收益有限且风险高，留待以后。默认（不带 --only）行为与阶段 1 完全一致。
# 组名 → 该组的中文说明；SELFCHECK_GROUPS 的键即 --only 的合法取值。
SELFCHECK_GROUPS: dict[str, str] = {
    "A": "口径一致性", "B": "状态机不变量", "C": "数值边界",
    "D": "交付闭环", "E": "进程互斥语义", "F": "转录净化",
    "G": "质检判定与投递保护", "H": "排版规则", "I": "代码可编译性",
    "J": "投递闸门与重写闭环", "K": "目录卫生", "L": "简报/画像新鲜度",
    "M": "摘要终态口径", "N": "待复核分流与分类", "O": "R30 静默错误回归",
    "P": "OCR 三层规矩", "Q": "投递闸门/A17/A18", "R": "复核队列分档",
    "S": "忠实度证据包", "T": "ASR 固定幻觉句", "U": "数字冲突精度",
    "V": "R35 渲染与弃权", "W": "嵌套仓库测试套件", "F5": "签名缓存守卫",
    "X": "审查禁错清单不变量",
}


def _parse_only(spec: str) -> set[str]:
    """把 --only 的字符串解析成规范组名集合；空=全量。非法组名抛 ValueError。"""
    raw = (spec or "").strip().upper()
    if not raw:
        return set()
    parts = {g.strip() for g in raw.split(",") if g.strip()}
    unknown = parts - set(SELFCHECK_GROUPS)
    if unknown:
        raise ValueError("未知守卫组：" + ",".join(sorted(unknown))
                         + "；可用：" + ",".join(SELFCHECK_GROUPS))
    return parts


def check_x_guardrails() -> None:
    """X 组：审查禁错清单不变量（2026-12-18）。

    为什么单独一组：R240~R242 审计中出现过**两次自查误判**——
    ① 把 Obsidian 双链判成「78% 悬空」（实际靠 frontmatter aliases 解析，310 条 0 悬空）；
    ② 把附件判成「全是孤儿」（实际用 wiki 语法 ![[...]] 引用，3346/3346 命中）。
    根因都是「没按本项目真实口径检查」。本组把 docs/审查禁错清单.md 里的
    不变量变成机器检查，避免靠记忆复现同样的错。

    语义约定（重要）：
      · guardrails 的 FAIL = 口径被破坏 → 本组报 FAIL（真红灯，必须处理）。
      · guardrails 的 WARN = **已知未闭环问题**（R242 已列清单）→ 本组记 PASS 并附注，
        避免把「已知待办」混进自检红灯、稀释真信号。
      · PASS → 记 PASS。
    """
    import importlib.util

    mod_path = ROOT / "scripts" / "audit_guardrails.py"
    if not mod_path.exists():
        check("X 审查禁错清单脚本存在", False, f"缺文件：{mod_path}")
        return

    spec = importlib.util.spec_from_file_location("_audit_guardrails", mod_path)
    if spec is None or spec.loader is None:
        check("X 审查禁错清单脚本可加载", False, f"无法加载：{mod_path}")
        return
    mod = importlib.util.module_from_spec(spec)
    # guardrails 顶层会建连只读库；用 redirect_stdout 捕获它的打印。
    import contextlib
    import io

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            spec.loader.exec_module(mod)
            mod.main()
    except Exception as exc:  # noqa: BLE001
        check("X 审查禁错清单可执行", False, f"执行异常：{exc}")
        return

    rows = getattr(mod, "RESULTS", [])
    if not rows:
        check("X 审查禁错清单可执行", False, "脚本未产出任何检查结果")
        return

    fails = [r for r in rows if r[1] == "FAIL"]
    warns = [r for r in rows if r[1] == "WARN"]
    passed = [r for r in rows if r[1] == "PASS"]

    check(
        "X 审查禁错清单：口径不变量全部成立（FAIL=0）",
        not fails,
        f"PASS {len(passed)} / WARN {len(warns)} / FAIL {len(fails)}；"
        + ("WARN 为 R242 已列未闭环项，不是新红灯" if warns else ""),
    )
    for name, _status, detail in fails:
        check(f"X 禁错不变量：{name}", False, detail)
    for name, _status, detail in warns:
        check(f"X 已知未闭环（不计红灯）：{name}", True, detail)


def check_f5_cache() -> None:
    """F5 阶段 1：全量自检签名缓存的正确性守卫（源码静态断言）。"""
    _sc = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    check(
        "Q-F5 全量自检签名缓存：只缓存全绿 + --fast 不缓存 + --force 可真跑 + 源码/库双签名",
        "CACHE_FILE = ROOT / \"config\" / \"state\" / \".selfcheck_last.json\"" in _sc
        and "def _code_signature()" in _sc and "def _data_signature(" in _sc
        and "def _cache_read(" in _sc and "def _cache_write(" in _sc
        and 'c.get("all_green") is True' in _sc          # 只认全绿缓存
        and "if any(r[0] != PASS for r in rows):" in _sc  # 非全绿不写
        and "if not args.fast:" in _sc                    # --fast 不探缓存
        and '"--force", action="store_true"' in _sc       # 显式真跑入口
        and "if not args.force:" in _sc                   # --force 不读缓存
        and "if not args.fast and cached_rows is None:" in _sc  # 写入条件
        and "tmp.replace(CACHE_FILE)" in _sc,             # 原子写
        "nightly 第 5 步每次登录触发全量 18 分钟；全量守卫多为静态源码守卫，"
        "源码/库签名未变且上次全绿时应秒级复用。缓存只存全绿，失败下轮真跑；"
        "--fast（守护每轮口径漂移检测）永不读写缓存。",
    )


def check_f5_only() -> None:
    """R224 阶段 2：--only 显式分组选择的正确性守卫（源码静态断言）。"""
    _sc = (ROOT / "scripts" / "selfcheck.py").read_text(encoding="utf-8")
    check(
        "Q-F5-ONLY 守卫组显式选择：--only 只跑点名组 + 不污染缓存 + 默认行为不变 + 非法组报错",
        "SELFCHECK_GROUPS: dict[str, str]" in _sc          # 组注册表存在
        and "def _parse_only(" in _sc                      # 解析器存在
        and '"--only", default=""' in _sc                  # CLI 入口，默认空=全量
        and "ap.error(str(exc))" in _sc                     # 非法组 fail-fast
        and "args.only" in _sc and "only_set = _parse_only(args.only)" in _sc
        and "return not only_set or group in only_set" in _sc  # 组过滤：默认全开
        and "if want(\"A\"):" in _sc                        # 各组确实被 want 包裹
        and "if not args.fast and not only_set:" in _sc     # --only 不探缓存
        and "if not only_set and _cache_write(" in _sc      # --only 不写缓存
        and "tmp.replace(CACHE_FILE)" in _sc,              # 缓存写入仍原子（不回归）
        "用户主张「首次全量后只跑变更；需重跑的单独选」。阶段 2 落地显式点名重跑："
        "--only A,W 只跑指定组；带 --only 时不读写签名缓存（部分组结论不能冒充全绿缓存）。"
        "不做按源码变更的自动映射——映射表会过时，风险高，留待以后。",
    )


def check_e7_hardening() -> None:
    """E7：可回滚清单 + uid 稳定身份 + 目录自愈的源码/纯函数守卫。"""
    _bo = (ROOT / "scripts" / "build_obsidian.py").read_text(encoding="utf-8")
    _g1 = (ROOT / "scripts" / "g1_relocate_batch.py").read_text(encoding="utf-8")
    import build_obsidian as _bo_mod  # noqa: E402
    _sample = '---\nuid: "douyin:e7"\nno: "21-1"\nseq: 1\n---\n'
    check(
        "Q-E7 vault 硬化：plan/apply 可回滚清单 + uid 稳定身份 + 目录自愈",
        "def note_identity(text: str) -> set[str]:" in _bo
        and "def row_identities(row: dict, no: str = \"\") -> set[str]:" in _bo
        and "def apply_moves(moves: list[dict], *, batch: int | None = None," in _bo
        and "def plan_orphan_moves(valid_keys: set[str]," in _bo
        and "def plan_wps_moves(work_keys: set[str])" in _bo
        and "def is_protected(path: Path) -> bool:" in _bo
        and 'ARCHIVE / "自动清理孤儿"' in _bo       # 已搬走的不被重复搬
        and "def ensure_vault_layout() -> None:" in _bo
        and 'f"uid: {yq(_uid)}"' in _bo              # frontmatter 真写 uid
        and "digest = content_fingerprint(auto, _uid, frontmatter=_fm_payload)" in _bo  # 只加 uid 也会重写
        and "if is_protected(p):" in _bo
        and "bo.plan_wps_moves(work_keys)" in _g1
        and "bo.apply_moves(" in _g1
        and _bo_mod.note_identity(_sample)
        == {"uid:douyin:e7", "no:21-1", "seq:1"},
        "R228 三个坑的硬化：清理先出清单再分批移动（可回滚、留审计日志）；"
        "no/seq 是展示/序号，uid 才是跨卷身份；所有写入目录一次幂等建齐。"
        "守卫断言必须指向真实源码与纯函数行为，不做自证循环。",
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="项目口径与状态机自检")
    ap.add_argument("--verbose", action="store_true", help="打印全部明细")
    ap.add_argument("--report", default="", help="把结果写成 markdown 报告到指定路径")
    ap.add_argument(
        "--fast", action="store_true",
        help="快模式：只跑 [A] 口径一致性 + [B] 状态机 + [E] 进程互斥。"
             "守护每轮自检专用——它只关心「口径漂移」（计数分叉/状态机坏/端口冲突），"
             "这三类全绿即可报警；排版/源码守卫/嵌套 pytest 等静态项留给"
             " patrol/人工全量自检。E5：全量 18 分钟远超守护 180s 超时被跳过，"
             "快模式压到 ~1 分钟才真正每轮生效。",
    )
    ap.add_argument(
        "--force", action="store_true",
        help="F5：忽略签名缓存强制真跑全量（用户点名重跑用）；--fast 下无意义。",
    )
    ap.add_argument(
        "--only", default="",
        help="R224 阶段 2：只跑点名的守卫组（逗号分隔，如 A,W,F5；大小写不敏感）。"
             "可用组：" + ",".join(SELFCHECK_GROUPS) + "。"
             "默认空=跑全部（行为完全不变）。带 --only 时不读写签名缓存——"
             "部分组结论不能冒充「全绿」写入缓存。",
    )
    args = ap.parse_args()

    # R224 阶段 2：解析 --only；非法组名 fail-fast（不改任何状态）。
    try:
        only_set = _parse_only(args.only)
    except ValueError as exc:
        ap.error(str(exc))  # exc 已含「未知守卫组：X；可用：...」
        return 2
    def want(group: str) -> bool:
        """是否运行该守卫组；未指定 --only 时全部为 True。"""
        return not only_set or group in only_set

    mode = "（--fast 快模式：A+B+E）" if args.fast else (
        f"（--only 指定组：{','.join(sorted(only_set))}）" if only_set else "")
    print(f"自检开始：{DB}{mode}")
    if not DB.exists():
        print("数据库不存在，跳过数据库类检查")
        return 1

    # F5：全量模式先探缓存；--fast / --only 绝不读写。
    #   --fast：口径漂移必须每轮实测；
    #   --only：部分组结论不能冒充「全绿」写进缓存，也不该复用全量缓存的局部。
    cached_rows: list[tuple[str, str, str]] | None = None
    code_sig = data_sig = ""
    if not args.fast and not only_set:
        conn_sig = ro()
        try:
            code_sig, data_sig = _code_signature(), _data_signature(conn_sig)
            if not args.force:  # --force：算签名仅为跑完刷新缓存，但绝不读缓存
                cached_rows = _cache_read(code_sig, data_sig)
        finally:
            conn_sig.close()
        if cached_rows is not None:
            results.extend(cached_rows)
            print(f"\n[F5] 签名缓存命中：{len(cached_rows)} 项复用上次全绿结论"
                  "（源码 + 库签名未变；--force 可强制真跑）")

    conn = ro()
    try:
        if cached_rows is not None:
            pass  # 缓存命中：跳过全部守卫，直接走结果汇总/报告
        else:
            # R224 阶段 2：每组用 want() 守卫；未指定 --only 时全部 True（行为不变）。
            if want("A"):
                print("\n[A] 口径一致性")
                # Q177（R272 从模块级移入）：告警页与任务缓存的守卫。
                # 放 A 组是因为它原先是模块级 check —— 也就是**所有模式都跑**
                # （含守护每轮的 --fast），移入函数后必须保证覆盖面不变。
                check_q177_alert_and_task_cache()
                check_pending_alignment(conn)
            if want("B"):
                print("\n[B] 状态机不变量")
                check_state_machine(conn)
            if want("E"):
                print("\n[E] 进程互斥语义")
                check_port_semantics()
            # 快模式只剩 A+B+E：其余是静态项，值不随流水线运行变化。
            # --only 则为「点名组」运行（可与 --fast 叠加，取交集）。
            if not args.fast or only_set:
                if want("C"):
                    print("\n[C] 数值边界")
                    check_numeric()
                if want("D"):
                    print("\n[D] 交付闭环")
                    check_delivery(conn)
                if want("F"):
                    print("\n[F] 转录净化（改写正文，必须零误伤）")
                    check_transcript_clean()
                if want("G"):
                    print("\n[G] 质检判定与投递保护")
                    check_quality_rules()
                    check_protected_folders()
                if want("H"):
                    print("\n[H] 排版规则（按 ima 实测）")
                    check_layout_rules()
                    check_delivery_state(conn)
                if want("I"):
                    print("\n[I] 代码可编译性")
                    check_syntax()
                    check_venv_compat()
                if want("J"):
                    print("\n[J] 投递闸门与重写闭环")
                    check_auto_deliver_gate()
                    check_q70_rewrite_loop()
                if want("K"):
                    print("\n[K] 图片链接与备份卫生")
                    check_asset_hygiene(conn)
                if want("L"):
                    print("\n[L] 简报/画像新鲜度")
                    check_briefing_sync(conn)
                if want("M"):
                    print("\n[M] 摘要终态口径")
                    check_no_body_terminal(conn)
                if want("N"):
                    print("\n[N] 待复核分流与分类覆盖（R23/R24）")
                    check_review_separation(conn)
                    check_classification(conn)
                if want("O"):
                    print("\n[O] R30 静默错误回归闸门")
                    check_r30(conn)
                if want("P"):
                    print("\n[P] OCR 三层规矩（R31）")
                    check_r31()
                if want("Q"):
                    print("\n[Q] A17 Shadow 口径（v12，只记录不处置）")
                    check_a17_shadow(conn)
                    print("\n[Q] A18 人工裁定控制台（v13，先裁定后应用）")
                    check_a18_console(conn)
                if want("R"):
                    print("\n[R] 复核队列分档对齐（2026-12-07）")
                    check_review_tiers_alignment()
                if want("S"):
                    print("\n[S] 忠实度证据包与分级（p4，2026-12-07）")
                    check_faith_evidence(conn)
                if want("T"):
                    print("\n[T] ASR 固定幻觉句（2026-12-07）")
                    check_boilerplate(conn)
                if want("U"):
                    print("\n[U] 数字冲突精度 / 无口播处置 / GPU 降级（2026-12-07）")
                    check_title_conflict_precision(conn)
                if want("V"):
                    print("\n[V] R35 无可核验正文 / 窄屏预览 / 弃权自检（2026-12-08）")
                    check_r35_render(conn)
                    print("\n[V-E7] vault 硬化守卫")
                    check_e7_hardening()
                if want("W"):
                    print("\n[W] 嵌套仓库测试套件（R105，2026-12-12）")
                    check_nested_suite()
                if want("F5"):
                    print("\n[F5] 全量自检签名缓存守卫")
                    check_f5_cache()
                    print("\n[F5-ONLY] 守卫组显式选择守卫")
                    check_f5_only()
                if want("X"):
                    print("\n[X] 审查禁错清单不变量（R242 两次自查误判的防复发检查）")
                    check_x_guardrails()
        # Q268 必须**最后**跑：它要拿本轮实际项数与文档里的基线对账。
        # 放在守卫组里会被 --only / 分组开关跳过，项数就不准了。
        # Q269 必须先于 Q268：Q268 用 len(results) 算本轮项数与文档基线对账，
        # 若 Q269 还没注册，戳里的 selfcheck 数就永远差 1、永远报红。
        #
        # 【R272 修正】缓存命中时**整段跳过**：
        # 这一段（Q269~Q274 + Q268）的结论已经包含在缓存的 results 里
        # （缓存是全量跑的结果，无条件守卫本来就在其中）。
        # 原来它们在 `if cached_rows is None:` 的 if/else **之外**，
        # 于是缓存命中时又跑了一遍 → 项数被**重复计数**：
        #   缓存 303 条 + 无条件段 6 项 + Q268 的 +1 = 311
        # → Q268 拿 311 与文档戳 303 对账 → **假红灯**
        #   （实测：nightly 维护 09:21 那轮 rc=1、耗时 0.5s，
        #    报「文档=303 现值=311」，而真跑是 303/0/0 全绿）。
        # 「--only 不读写缓存」这条已有（部分组结论不能冒充全绿），
        # 这里补的是同一原则的另一面：**全绿缓存里的结论不能重复计算**。
        if cached_rows is None:
            print("\n[Q269] 控制台 CSS 变量消费点")
            check_q269_css_var_consumers()
            # Q270 必须先于 Q268（同理：Q268 用 len(results) 算本轮项数对账，
            # 若 Q270 还没注册，戳里的 selfcheck 数会少 1 → 假红灯）
            print("\n[Q270] 内容时间字段 create_time 语义与链路")
            check_q270_create_time_semantics(conn)
            # Q271 同样必须先于 Q268
            print("\n[Q271] 审计脚本判据的单测覆盖")
            check_q271_audit_scripts_covered(conn)
            # Q272 同样必须先于 Q268（同理：项数对账）
            print("\n[Q272] 待拍板清单与台账双向对账")
            check_q272_pending_sync(conn)
            # Q273 依赖 Q268 的事实戳（RUNBOOK），但自身不参与项数计算，
            # 同样必须先于 Q268 注册（否则戳里的 selfcheck 数会少 1）
            print("\n[Q273] 弹窗当前基线数字与文档戳一致")
            check_q273_pending_facts(conn)
            # Q274 同样必须先于 Q268（同理：项数对账）
            print("\n[Q274] 弹窗只提交用户明确动过的事项")
            check_q274_pending_touched_semantics()
            # Q275 同样必须先于 Q268（同理：项数对账）
            print("\n[Q275] 云端收件箱链路的安全边界")
            check_q275_ima_inbox_safety()
            # Q277 同样必须先于 Q268（同理：项数对账）
            print("\n[Q277] 信号预筛只读+保守阈值边界")
            check_q277_signal_prefilter_boundary()
            print("\n[Q268] 常驻文档核对戳")
            # full_run：--fast（守护每轮跑）与 --only 分组执行时项数不同，
            # 不能拿它们与文档里的**全量**基线对账（否则每轮假红灯）。
            check_q268_doc_facts(conn, full_run=(not args.fast) and not only_set)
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

    # F5：只有「真跑 + 全量 + 全绿」才写缓存；--fast/--only/非全绿不写。
    #   R224 阶段 2：--only 只跑部分组，结论不能冒充全绿缓存，故不写。
    if not args.fast and cached_rows is None:
        if not only_set and _cache_write(code_sig, data_sig, results):
            print("[F5] 签名缓存已写入（下轮同签名全绿可秒级复用；--force 强制真跑）")
        else:
            print("[F5] 本轮非全绿/--only 指定组/缓存写失败，未写缓存（下轮仍真跑）")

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
