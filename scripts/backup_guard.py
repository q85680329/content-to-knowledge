#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""备份守门：打快照 / 盘点 / 回滚演练 / 轮转。

为什么单独有这个脚本
--------------------
库里存着全量判定、人工裁定与卷产物（条数会随救援/新增收藏变化，不在此写死，
以 `--list` 实测为准）。切生产（升 policy_version + 全库重判 + 重建卷）不可逆，
出问题唯一的路是回滚。而截至 2026-12-08 20:00，最新备份停在 12-08 00:07——
当天做的 v15 迁移（evidence_fp 列）、human_decisions 登记、LLM 补判，全都没有
备份。这份「最新备份」一旦被拿来回滚，等于把一整天的工作抹掉。

所以本脚本解决三件事：
1. 打一份带时间与意图标记的快照（WAL 安全，走 core.store.backup_database）
2. 能一眼看出每份备份「回滚过去会得到什么状态」——schema 版本、items 数、
   人工裁定条数、各层分布。只看文件名的备份是不敢用的。
3. 真跑一次还原演练：把备份恢复到临时库，与线上库逐项比对，证明能恢复。

轮转（删除旧备份）永远不可逆，默认 dry-run，必须 --apply 才删，且保留
第一份与每周一份（能回滚到很久以前），不只留最近 N 份。

用法
----
    python scripts/backup_guard.py --list
    python scripts/backup_guard.py --snapshot --tag pre-switch
    python scripts/backup_guard.py --verify            # 校验最新一份
    python scripts/backup_guard.py --verify PATH
    python scripts/backup_guard.py --rotate --keep 12          # 只看会删谁
    python scripts/backup_guard.py --rotate --keep 12 --apply  # 真删
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

# R290：Windows 计划任务/控制台子进程默认是 GBK 控制台，打印 ✓/▲ 会
# UnicodeEncodeError 让「备份其实成功」的脚本以非零退出——用户会误以为失败。
# 与 backup_db.py 保持同一处理，输出统一 UTF-8。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.store import backup_database  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
# 两个历史目录都算，迁移期间别漏掉任何一份能救命的东西
DIRS = [ROOT / "backups", ROOT / "config" / "state" / "backups"]

# 回滚要检验的项：少一项就可能出现「恢复成功但语义已歪」。
# 第三列 required=True 的必须读得出来，否则判备份不可用；摘要/忠实度这类
# 后加的列在老备份里本来就没有，读不到只标 n/a——不能因此否掉一份好备份。
# 注意摘要在 summaries 表，不在 items（items 只有判定与素材字段）。
COUNT_SQL = [
    ("items", "select count(*) from items", True),
    ("core/keep", "select count(*) from items where decision_layer='core' and decision_status='keep'", True),
    ("review/hold", "select count(*) from items where decision_layer='review' and decision_status='hold'", True),
    ("asset/keep", "select count(*) from items where decision_layer='asset' and decision_status='keep'", True),
    ("excluded/drop", "select count(*) from items where decision_layer='excluded' and decision_status='drop'", True),
    ("人工裁定", "select count(*) from human_decisions where undone=0", True),
    ("转写ok", "select count(*) from transcripts where status='ok'", True),
    ("摘要非空", "select count(*) from summaries where coalesce(summary,'')!=''", False),
    ("忠实ok", "select count(*) from summaries where faith_status='ok'", False),
]


def _q(db: Path, sql: str, timeout: float = 5.0):
    """只读查询。备份文件不要用可写连接打开，免得顺手改动它。"""
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=timeout)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _probe(db: Path) -> dict:
    """把一份库文件的「可回滚状态」抽出来，读不动的项标 None 而不是炸掉。"""
    info: dict = {"path": db, "size": db.stat().st_size,
                  "mtime": datetime.fromtimestamp(db.stat().st_mtime)}
    try:
        info["schema"] = _q(db, "pragma user_version")
    except sqlite3.Error as exc:
        info["schema"] = f"ERR:{exc}"
        return info
    cols = set()
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            cols = {r[1] for r in conn.execute("pragma table_info(items)")}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # R297：列结构读不到时 cols 为空，下面会把 has_evidence_fp 判成 False
        # （"无"）——那是"读不到"不是"真的没有"。记下来，别让快照报告误导。
        print(f"⚠ 读 items 列结构失败，evidence_fp 状态不可信："
              f"{type(exc).__name__}: {exc}", flush=True)
        info["cols_error"] = str(exc)
    info["has_evidence_fp"] = "evidence_fp" in cols
    has_hd = False
    try:
        _q(db, "select count(*) from human_decisions")
        has_hd = True
    except sqlite3.Error:
        pass
    info["has_human_table"] = has_hd
    for name, sql, _req in COUNT_SQL:
        try:
            info[name] = _q(db, sql)
        except sqlite3.Error:
            info[name] = None
    return info


def cmd_list(_args) -> int:
    files = sorted((p for d in DIRS if d.is_dir() for p in d.glob("*.sqlite3")),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        print("没有任何备份文件。")
        return 1
    total = 0
    print(f"{'时间':16} {'MB':>6} {'sch':>4} {'fp':>3} {'人工':>5} "
          f"{'items':>6} {'core':>5} {'review':>6} {'asset':>5} 文件")
    print("-" * 108)
    for p in files:
        i = _probe(p)
        total += i["size"]
        print(f"{i['mtime']:%m-%d %H:%M}     {i['size']/1048576:6.1f} "
              f"{str(i.get('schema')):>4} "
              f"{'Y' if i.get('has_evidence_fp') else 'N':>3} "
              f"{str(i.get('人工裁定')):>5} {str(i.get('items')):>6} "
              f"{str(i.get('core/keep')):>5} {str(i.get('review/hold')):>6} "
              f"{str(i.get('asset/keep')):>5} {p.parent.name}/{p.name}")
    print("-" * 108)
    print(f"共 {len(files)} 份，合计 {total/1048576:.0f} MB")
    newest = files[0]
    live = _probe(DB)
    print(f"\n线上库：schema {live.get('schema')}｜"
          f"evidence_fp {'有' if live.get('has_evidence_fp') else '无'}｜"
          f"人工裁定 {live.get('人工裁定')}｜items {live.get('items')}")
    gap_h = (datetime.now() - datetime.fromtimestamp(newest.stat().st_mtime)).total_seconds() / 3600
    print(f"最新备份距今 {gap_h:.1f} 小时")
    if gap_h > 6:
        print("▲ 备份已过期：今天的变更不在任何备份里，切生产前必须先 --snapshot")
    return 0


def cmd_snapshot(args) -> int:
    tag = (args.tag or "manual").strip().replace(" ", "-")
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    target = ROOT / "config" / "state" / "backups" / f"catalog-{stamp}-{tag}.sqlite3"
    if target.exists():
        print(f"已存在同刻备份：{target}")
        return 1
    backup_database(DB, target)
    # 备份完立刻自检一遍：不可用的备份比没有备份更危险，它给人虚假安全感
    i = _probe(target)
    live = _probe(DB)
    print(f"已备份 → {target.relative_to(ROOT)}  ({i['size']/1048576:.1f} MB)")
    print(f"  schema {i.get('schema')}｜evidence_fp {'有' if i.get('has_evidence_fp') else '无'}"
          f"｜人工裁定 {i.get('人工裁定')}｜items {i.get('items')}")
    diffs = [f"{k}: 备份 {i.get(k)} ≠ 线上 {live.get(k)}"
             for k, _s, _r in COUNT_SQL if i.get(k) != live.get(k)]
    if diffs:
        print("▲ 与线上库不一致（若线上正在跑，可能是备份期间的正常推进）：")
        for d in diffs:
            print("   ", d)
    else:
        print("  与线上库逐项一致 ✓")
    return 0


def cmd_verify(args) -> int:
    """回滚演练：还原到临时库，与线上逐项比对。

    只恢复、不动线上。目的是证明「这份备份真的能打开、表结构完整、数据
    计数对得上」——而不是等到真出事那天第一次打开它。
    """
    files = sorted((p for d in DIRS if d.is_dir() for p in d.glob("*.sqlite3")),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    src = Path(args.verify) if args.verify not in (None, True) else (files[0] if files else None)
    if src is None or not Path(src).exists():
        print(f"找不到备份文件：{src}")
        return 1
    src = Path(src)

    print(f"演练对象：{src}")
    tmpdir = Path(tempfile.mkdtemp(prefix="kb-restore-"))
    dst = tmpdir / "restored.sqlite3"
    try:
        shutil.copy2(src, dst)          # 演练用副本：绝不拿原件当实验品
        print(f"已还原到临时库：{dst}")
        ok = True
        # ensure_schema 会在旧备份上补齐新列；只演练不写回线上，目的是验证
        # 「旧备份 + 迁移」这条回滚路径能不能走通，而不是验证文件本身能否打开。
        try:
            from core import store
            with store.connect(dst) as conn:
                store.migrate(conn)
            print(f"  迁移演练：migrate 通过 → schema {_q(dst,'pragma user_version')}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ▲ 迁移演练失败：{type(exc).__name__}: {exc}")
            ok = False

        live = _probe(DB)
        rec = _probe(dst)
        print(f"\n{'项':12} {'备份':>10} {'线上':>10}  判断")
        print("-" * 50)
        for name, _sql, req in COUNT_SQL:
            a, b = rec.get(name), live.get(name)
            if a is None:
                # required 项读不出来 = 恢复后语义是残的，不能拿它回滚；
                # 摘要/忠实度是老库本就没有的列，标 n/a 即可
                tag = "▲ 读取失败" if req else "n/a（旧库无此列）"
                if req:
                    ok = False
                print(f"{name:12} {'-':>10} {str(b):>10}  {tag}")
                continue
            # 线上还在跑时数据会前进，备份落后是正常的；这里只保证备份自身可读
            tag = "一致" if a == b else "不同（线上可能已前进）"
            print(f"{name:12} {str(a):>10} {str(b):>10}  {tag}")

        for tbl in ("items", "transcripts", "human_decisions"):
            try:
                _q(dst, f"select count(*) from {tbl}")
                print(f"表 {tbl:16} 存在")
            except sqlite3.Error as exc:
                print(f"表 {tbl:16} ▲ 缺失/异常：{exc}")
                ok = False
        print("-" * 50)
        print("结论：" + ("备份可回滚 ✓" if ok else "备份有问题，不要依赖它回滚 ✗"))
        return 0 if ok else 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# 意图标记：文件名带这些词 = 「这次操作前的还原点」，最需要回滚时它已不在
# 「最近 N 份」里，所以必须额外保。
#
# R243 修正（旧白名单只有 9 个历史词，匹配不到项目现在实际在用的标签）：
# 改为「pre- 前缀 + 已知别名」双规则：
#   · 任何 `catalog-<日期>-pre-<标签>` 形态都算意图标记（覆盖未来新标签）
#   · 保留历史别名（无 pre- 前缀的老命名）
# 注意：不能只按 "pre-" 子串匹配，否则 `catalog-20261218-pre-xxx` 这类
# 旧格式（pre- 后面没有标签名）也要能命中，所以用「pre- 后跟任意非数字」判定。
_MARKER_RE = re.compile(r"pre-[a-z]")

# R243 二次修正：实测 18 份备份里 **17 份带 pre- 标记**（94%）——
# 项目日常每做一次操作就打一份 `pre-<动作>` 快照。若「带标记=必保留」，
# 轮转永远不会触发（等于没有轮转），备份目录只涨不消。
#
# 真正的区分不是「有没有标记」，而是「这个标记代表什么级别的还原点」：
#   · 里程碑级 = 切生产/换策略/大改造的还原点，只有少数几个，人会主动指定
#   · 日常动作级 = 每次改口径前顺手打的快照，机器打的，不该永久占用空间
# 判据：**必须是显式登记的里程碑标签**才算永久保留；其余 pre-<动作> 标签
# 走「最近 N 份 + 周锚点 + 状态边界」的常规轮转。
#
# MILESTONE_MARKERS 是显式清单——新增里程碑还原点时往这里加一行，
# 加完 selfcheck 的 G 序列会校验它与实际存在的快照对得上。
MILESTONE_MARKERS = (
    "pre-switch", "pre-cutover", "preswitch", "manual", "prebuild",
    "pre-migrate", "cutover", "pre-ab", "pre-form",
    # 项目现役里程碑（切生产/换策略级，人工指定）
    "pre-wps-purge",        # R238：删除 1056 条 WPS 条目（用户批准）
    "pre-gone-restore",     # gone 失效恢复
    "pre-schema-align",     # 表结构对齐
    "pre-q6-platform-guard",
)


def is_intent_marked(name: str) -> bool:
    """文件名是否是**里程碑级**的还原点标记。

    判据：命中 MILESTONE_MARKERS 之一即算。
    注意与历史行为的区别：R243 之前用的是「任意 pre-<标签> 都算标记」，
    实测导致 94% 的备份被永久保护、轮转形同虚设（见 MILESTONE_MARKERS 注释）。
    日常动作级标记（pre-r243-cleanup / pre-wildcode-clean 等）由机器打，
    走常规轮转即可——它们的状态差异通常只有几条条目，保留价值极低。
    """
    low = name.lower()
    return any(k in low for k in MILESTONE_MARKERS)


def pick_keep(files: list[tuple[Path, datetime]], keep_n: int
              ) -> tuple[list[Path], list[Path]]:
    """决定哪些备份留下、哪些删。

    `files` 需按时间**从新到旧**排好。保留规则四条：
      1. 最近 keep_n 份
      2. 每周第一份（周锚点，防止「一天跑十次」把历史挤空）
      3. 文件名带意图标记的（pre-switch / prebuild …）——最需要回滚的
         恰恰是切完之后，这时候它已经不在「最近 N 份」里了
      4. 最老一份（回到很久以前的唯一出口）

    单独抽出来是因为这是「删除」的判据，必须能被测试逐条锁住，
    而不是埋在 cmd_rotate 里靠人看输出。
    """
    keep: list[Path] = []
    seen_week: set[str] = set()
    eldest = files[-1][0] if files else None
    for idx, (p, mt) in enumerate(files):
        week = mt.strftime("%G-W%V")
        marked = is_intent_marked(p.name)
        if idx < keep_n or week not in seen_week or marked or p == eldest:
            keep.append(p)
            seen_week.add(week)
    return keep, [p for p, _ in files if p not in keep]


# ---------- R243：同状态冗余检测 ----------
# 病根场景：R238 删除了 1056 条 WPS 条目（每条转录平均 180 万字符，真实 Excel
# 订货表），删除前打的 12 份快照每份都背着 4.37GB 的同一批数据 → 52.5GB。
# 其中 6 份的 items 状态**逐字段完全相同**（uid/gone_at/四态/seq 全一致），
# 保留多份毫无回滚价值，纯占空间。
#
# 判据用「items 表内容指纹」而不是文件名或大小：文件名会重复、大小会巧合，
# 只有内容相同才说明「回滚到这份和回滚到那份是一回事」。
#
# 只在 keep 规则**之外**做这一步：keep 已决定的份不动，这里只找
# 「同状态组里保留份之外的多余份」——绝不因为内容相同就删掉有意图的还原点。

_STATE_FP_SQL = (
    "select uid, gone_at, decision_layer, decision_status, seq from items order by uid"
)


def state_fingerprint(db: Path) -> str | None:
    """算一份库快照的 items 状态指纹。读不动返回 None（不当成「相同」）。"""
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        h = hashlib.sha1()
        for row in conn.execute(_STATE_FP_SQL):
            h.update(f"{row[0]}|{row[1]}|{row[2]}|{row[3]}|{row[4]}\n".encode())
        return h.hexdigest()[:16]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def redundant_same_state(files: list[tuple[Path, datetime]],
                         keep: list[Path]) -> list[Path]:
    """在 keep 之外，找出「与某份保留快照状态完全相同」的多余快照。

    `files` 需按时间从新到旧排好。每组同状态只留**最新**的那份，
    但若最新那份不在 keep 里（已被 keep 规则排除），则以 keep 内最新的为准，
    保证「有意的还原点 + 另一份内容相同的副本」时，优先保还原点。

    读不出指纹的快照一律不参与判定——宁可不删，也不误删。
    """
    kept_set = set(keep)
    fps: dict[Path, str] = {}
    for p, _ in files:
        fp = state_fingerprint(p)
        if fp:
            fps[p] = fp
    # 同状态组：状态 -> 组内快照（已按时间从新到旧）
    groups: dict[str, list[Path]] = {}
    for p, _ in files:
        fp = fps.get(p)
        if fp:
            groups.setdefault(fp, []).append(p)
    redundant: list[Path] = []
    for fp, members in groups.items():
        if len(members) < 2:
            continue
        # 组内保谁：先看 keep 里的成员（有意图的还原点优先），否则留最新
        kept_members = [p for p in members if p in kept_set]
        anchor = kept_members[0] if kept_members else members[0]
        for p in members:
            if p != anchor:
                redundant.append(p)
    return redundant


# ---------- R243：巨型快照的保留边界 ----------
# 病根：R238 删除了 1056 条 WPS 条目（真实 Excel 订货表，单条转录平均 180 万
# 字符，最长 2498 万字符），删除前打的 12 份快照每份都背着同一批数据 →
# 每份 4.37GB、合计 52.5GB。
#
# 判定「值不值得留」不能看体积也不能看文件名，要看**状态边界**：
# 实测 12 份巨型快照两两相邻的状态差异里，只有三处是真正的决策边界——
#   · 249 条 gone_at 被清空（gone 恢复）
#   · 126 条四态调整（review/hold → core/keep 与 excluded/drop）
#   · 最新一份（WPS purge 之前的最后状态）
# 其余相邻差异只有 0~3 条条目，属「一天内跑十次的中间态」，回滚价值极低。
#
# 保留：最新一份 + 每个决策边界的**旧侧**（决策前状态）。
# 其余移到隔离区（不删除，可搬回）。

LARGE_SNAPSHOT_BYTES = 1_000_000_000   # 1GB 以上算「巨型」
MATERIAL_STATE_DELTA = 10              # 四态/seq 变化 ≥10 条才算决策边界


def full_state(db: Path) -> dict[str, tuple] | None:
    """读一份快照的 items 状态：uid → (gone_at, layer, status, seq)。读不动返回 None。"""
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error:
        return None
    try:
        return {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(_STATE_FP_SQL)}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def is_material_boundary(old: dict, new: dict) -> tuple[bool, str]:
    """判断「旧状态 → 新状态」是否跨过了一个值得留存的决策边界。

    返回 (是否边界, 原因)。判据两条：
      · gone_at 有变化 —— 收藏失效/恢复这类「条目进出视野」的决定
      · 四态或 seq 变化 ≥ MATERIAL_STATE_DELTA 条 —— 成批重判/归卷调整
    少量条目增减（几条）不算边界：那是「一天跑十次」的中间态。
    """
    only_old = set(old) - set(new)
    only_new = set(new) - set(old)
    both = set(old) & set(new)
    gone_changed = 0
    layer_changed = 0
    for u in both:
        o, n = old[u], new[u]
        if o[0] != n[0]:
            gone_changed += 1
        if o[1:] != n[1:]:
            layer_changed += 1
    if gone_changed:
        return True, f"gone 状态变化 {gone_changed} 条"
    if layer_changed >= MATERIAL_STATE_DELTA:
        return True, f"四态/seq 变化 {layer_changed} 条"
    if abs(len(only_new) - len(only_old)) >= MATERIAL_STATE_DELTA:
        return True, f"条目增减 {len(only_new) - len(only_old)} 条"
    return False, f"仅 {layer_changed} 条四态变化 / {len(only_new) - len(only_old)} 条增减"


def large_snapshot_keep(files: list[tuple[Path, datetime]]) -> set[Path]:
    """巨型快照（>1GB）该保留哪些。

    `files` 需按时间从新到旧排好。规则：
      1. 最新一份必留（当前状态的最近完整快照）
      2. 每个「决策边界」的旧侧必留（决策前的状态，边界另一侧已被最新份覆盖）
      3. **里程碑级标记的（pre-<tag>）一律必留** —— 这条压过上面两条。
         pick_keep 的规则 3 写死了「标记=我要能退回到这一步」的语义：标记是
         操作者亲手指定的还原点，自动逻辑不得清理顶掉它。
         但注意是**里程碑级**标记（见 is_intent_marked）：日常动作级标记
         （pre-r243-cleanup 等）由机器顺手打的，不享受这条豁免——
         否则 94% 的备份都被永久保护，轮转形同虚设。
         代价是巨型快照要留 4~6 份（十几 GB），但磁盘余量 1.1TB，这笔账划算；
         换来的「标记=保证可回退」这个承诺不被自动逻辑悄悄破坏。

    读不出状态的快照一律不参与边界判定——宁可不删，也不误删。
    """
    large = [(p, mt) for p, mt in files if p.stat().st_size > LARGE_SNAPSHOT_BYTES]
    if len(large) <= 1:
        return {p for p, _ in large}
    keep: set[Path] = {large[0][0]}   # 最新一份
    states: dict[Path, dict] = {}
    for p, _ in large:
        st = full_state(p)
        if st:
            states[p] = st
    # 相邻比较（从新到旧）：若 older → newer 跨过边界，则 older 是决策前状态
    for i in range(1, len(large)):
        newer, older = large[i - 1][0], large[i][0]
        sn, so = states.get(newer), states.get(older)
        if not sn or not so:
            continue
        if is_material_boundary(so, sn)[0]:
            keep.add(older)
    # 意图标记压过一切：操作者亲手指定的还原点，自动逻辑不得清理
    for p, _ in large:
        if is_intent_marked(p.name):
            keep.add(p)
    return keep


TEMP_BAK_PREFIX = "catalog.sqlite3.bak-"


def cmd_rotate(args) -> int:
    """轮转：保留最近 N 份 + 每周第一份 + 带标记的快照 + 最老一份。

    【2026-12-08 扩到 `.bak-*`】各脚本改库前会自己打
    `catalog.sqlite3.bak-<tag>-<time>`，命名不匹配 `*.sqlite3` 的通配规则时
    轮转扫不到——实测堆到 27 份 / 816MB，把 `backups/` 从 400MB 撑到 1.1GB。
    现在分两组、两套保留数：
      正式快照 `catalog-YYYYMMDD-*.sqlite3`  → `--keep`（默认 12）
      临时备份 `catalog.sqlite3.bak-*`       → `--keep-temps`（默认 3）
    临时备份是「某次脚本操作前」的还原点，几天后就没意义，不需要留太久。
    """
    official, temps = [], []
    for d in DIRS:
        if not d.is_dir():
            continue
        for p in d.glob("*.sqlite3*"):
            if not p.is_file() or p.suffix == ".md":
                continue
            mt = datetime.fromtimestamp(p.stat().st_mtime)
            if p.name.startswith(TEMP_BAK_PREFIX):
                temps.append((p, mt))
            elif p.suffix == ".sqlite3":
                official.append((p, mt))
    official.sort(key=lambda t: t[1], reverse=True)
    temps.sort(key=lambda t: t[1], reverse=True)

    if not official and not temps:
        print("没有备份可轮转。")
        return 0
    keep0, drop0 = pick_keep(official, args.keep)
    keep_t, drop_t = pick_keep(temps, args.keep_temps)

    # R243：巨型快照（>1GB）按「决策边界」单独判定——最新一份 + 每个决策边界的旧侧。
    # 12 份 4.37GB 快照两两相邻只差 0~3 条条目，真正值得留的边界只有三处
    # （249 条 gone 恢复 / 126 条四态调整 / 最新 WPS purge 前状态）。
    # 巨型快照不再占用 pick_keep 的「最近 N 份」槽位——体积大不等于价值高。
    large = [p for p, _ in official if p.stat().st_size > LARGE_SNAPSHOT_BYTES]
    large_set = set(large)
    if large:
        large_keep = large_snapshot_keep(official)
        # 巨型快照从 pick_keep 的两边都摘出来，由 large_keep 单独决定去留
        keep = [p for p in keep0 if p not in large_set]
        drop = [p for p in drop0 if p not in large_set]
        keep.extend(p for p in large_keep if p not in keep)
        drop.extend(p for p in large if p not in large_keep and p not in keep)
    else:
        keep, drop = keep0, drop0

    # R243：同状态冗余——keep 之外与保留份内容完全相同的副本（回滚价值为零，
    # 但每份可能 4.37GB）。指纹读不出的不参与判定，宁可不删不误删。
    redundant = redundant_same_state(official, keep)
    redundant = [p for p in redundant if p not in keep and p not in drop]
    drop = list(drop) + redundant
    # 对账：保留 + 删除 必须等于总数，不能有文件两边都不在
    assert len(keep) + len(drop) == len(official), (
        f"轮转对账失败：保留 {len(keep)} + 删除 {len(drop)} != 总数 {len(official)}")
    print(f"正式快照 {len(official)} 份｜保留 {len(keep)}｜删除 {len(drop)}"
          f"（其中同状态冗余 {len(redundant)} 份、巨型过期 {len(large) - len(large_keep) if large else 0} 份）")
    print(f"临时备份 {len(temps)} 份｜保留 {len(keep_t)}｜删除 {len(drop_t)}")
    if not drop and not drop_t:
        print("无需删除。")
        return 0
    print()
    red_set = set(redundant)
    for p in drop:
        tag = "[冗余] " if p in red_set else ""
        print(f"  删除[正式]{tag}{datetime.fromtimestamp(p.stat().st_mtime):%m-%d %H:%M}  {p.name}")
    for p in drop_t:
        print(f"  删除[临时]  {datetime.fromtimestamp(p.stat().st_mtime):%m-%d %H:%M}  {p.name}")
    if not args.apply and not args.quarantine:
        print("\n这是 dry-run。确认无误后加 --apply 才真删（不可恢复）。")
        return 0

    if args.quarantine:
        # R243：--quarantine 模式把待删快照**移动**到隔离区，不销毁。
        # 存在的理由：--rotate 默认 dry-run（Q198 契约：无人值守入口不得销毁备份），
        # 于是备份目录只涨不消；而真删又必须人显式放行。两头堵着，
        # 就需要一个「既收敛目录、又不销毁数据」的中间档。
        dest = Path(args.quarantine) if args.quarantine != "default" else \
            Path(r"F:\_douyin-kb-quarantine\backups-current")
        dest.mkdir(parents=True, exist_ok=True)
        moved = failed = 0
        for p in [*drop, *drop_t]:
            tgt = dest / p.name
            if tgt.exists():
                tgt = dest / f"{p.stem}-{datetime.fromtimestamp(p.stat().st_mtime):%Y%m%d-%H%M}{p.suffix}"
            try:
                shutil.move(str(p), str(tgt))
                moved += 1
            except OSError as exc:
                print(f"  ⚠ 失败 {p.name}: {exc}")
                failed += 1
        print(f"\n已移入隔离区 {moved} 份，失败 {failed} 份 → {dest}")
        print("原件仍在隔离区，可逐文件搬回（非销毁）。")
        return 0 if failed == 0 else 1

    freed = 0
    for p in [*drop, *drop_t]:
        try:
            freed += p.stat().st_size
            p.unlink()
        except OSError as exc:
            print(f"  ⚠ 失败 {p.name}: {exc}")
    print(f"\n已删除 {len(drop) + len(drop_t)} 份，释放 {freed / 1e9:.1f} GB。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="备份守门：快照/盘点/演练/轮转")
    ap.add_argument("--list", action="store_true", help="盘点所有备份及其可回滚状态")
    ap.add_argument("--snapshot", action="store_true", help="给当前库打一份快照")
    ap.add_argument("--tag", default="manual", help="快照标记，如 pre-switch")
    ap.add_argument("--verify", nargs="?", const=True, default=None,
                    help="回滚演练（还原到临时库比对），不带路径则用最新一份")
    ap.add_argument("--rotate", action="store_true", help="轮转旧备份（默认 dry-run）")
    ap.add_argument("--keep", type=int, default=12, help="正式快照保留最近 N 份")
    ap.add_argument("--keep-temps", type=int, default=3,
                    help="临时备份 catalog.sqlite3.bak-* 保留最近 N 份")
    ap.add_argument("--apply", action="store_true", help="轮转真删除")
    ap.add_argument("--quarantine", nargs="?", const="default", default=None,
                    help="轮转结果移入隔离区（不销毁，可搬回）；路径可指定")
    a = ap.parse_args()
    if a.list:
        return cmd_list(a)
    if a.snapshot:
        return cmd_snapshot(a)
    if a.verify is not None:
        return cmd_verify(a)
    if a.rotate:
        if a.apply and a.quarantine:
            print("--apply（真删）与 --quarantine（移入隔离区）只能选一个。")
            return 2
        return cmd_rotate(a)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
