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
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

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
    except sqlite3.Error:
        pass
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


KEEP_MARKERS = ("pre-switch", "pre-cutover", "preswitch", "manual",
                "prebuild", "pre-migrate", "cutover", "pre-ab", "pre-form")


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
        marked = any(k in p.name.lower() for k in KEEP_MARKERS)
        if idx < keep_n or week not in seen_week or marked or p == eldest:
            keep.append(p)
            seen_week.add(week)
    return keep, [p for p, _ in files if p not in keep]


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
    keep, drop = pick_keep(official, args.keep)
    keep_t, drop_t = pick_keep(temps, args.keep_temps)
    print(f"正式快照 {len(official)} 份｜保留 {len(keep)}｜删除 {len(drop)}")
    print(f"临时备份 {len(temps)} 份｜保留 {len(keep_t)}｜删除 {len(drop_t)}")
    if not drop and not drop_t:
        print("无需删除。")
        return 0
    print()
    for p in drop:
        print(f"  删除[正式]  {datetime.fromtimestamp(p.stat().st_mtime):%m-%d %H:%M}  {p.name}")
    for p in drop_t:
        print(f"  删除[临时]  {datetime.fromtimestamp(p.stat().st_mtime):%m-%d %H:%M}  {p.name}")
    if not args.apply:
        print("\n这是 dry-run。确认无误后加 --apply 才真删（不可恢复）。")
        return 0
    for p in [*drop, *drop_t]:
        p.unlink()
    print(f"\n已删除 {len(drop) + len(drop_t)} 份。")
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
    a = ap.parse_args()
    if a.list:
        return cmd_list(a)
    if a.snapshot:
        return cmd_snapshot(a)
    if a.verify is not None:
        return cmd_verify(a)
    if a.rotate:
        return cmd_rotate(a)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
