"""P7 + P8：备份与 .bak 清理（先出清单，删前必审）。

P7（用户拍板 B）：删 12-13 之前的备份，保留关键节点
  - config/state/backups/ 下按文件名日期判断，2026-12-13 之前的删
  - 12-13 及之后的全留（覆盖 R204c 入库、12-16 失效恢复、12-17 归档清理）
P8（用户拍板 B）：保留最近 3 个 .bak，其余删
  - config/state/*.bak* 按 mtime 排序，最近 3 个留

输出清单 config/state/cleanup-manifest-<ts>.jsonl（删前留痕，可审计）。
用法：
  python scripts/cleanup_backups.py --dry-run     # 只出清单
  python scripts/cleanup_backups.py --apply        # 真删
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "config" / "state"
BACKUPS = STATE / "backups"
# 项目根下的 backups/ 也是正式备份目录（core/store.py 与 backup_guard.py
# 的 DIRS 都含它）——2026-12-17 实测它占 17GB，只扫 config/state/backups
# 会漏掉一半。
ROOT_BACKUPS = ROOT / "backups"
KEEP_FROM = "2026-12-13"     # P7：这个日期之前的备份删
KEEP_BAK_N = 3               # P8：.bak 保留最近 N 个（跨两个目录统一算）


def _date_of(name: str) -> str:
    """从备份文件名里抽日期（catalog-YYYYMMDD-... → YYYY-MM-DD）。"""
    for token in name.replace("_", "-").split("-"):
        if len(token) == 8 and token.isdigit():
            return f"{token[:4]}-{token[4:6]}-{token[6:]}"
    return ""


def plan() -> tuple[list[dict], list[dict]]:
    """返回 (要删的, 要留的)。纯函数式（只读磁盘）。"""
    delete: list[dict] = []
    keep: list[dict] = []

    # ---- P7：两个正式备份目录（只管 .sqlite3 快照，不碰其它状态文件） ----
    for bdir in (BACKUPS, ROOT_BACKUPS):
        if not bdir.exists():
            continue
        for p in sorted(bdir.iterdir()):
            if not p.is_file():
                continue
            if p.suffix != ".sqlite3":
                continue        # JSON / tar.gz 等不是库快照，另行判断
            d = _date_of(p.name)
            size = p.stat().st_size
            # 无日期的旧命名（catalog-prebuild-*）一律视为早于保留线
            old = (d == "" or d < KEEP_FROM)
            rec = {"path": str(p), "name": p.name, "bytes": size,
                   "date": d or "unknown",
                   "mtime": time.strftime("%Y-%m-%d %H:%M",
                                          time.localtime(p.stat().st_mtime)),
                   "rule": "P7" if old else "P7-keep"}
            (delete if old else keep).append(rec)

    # ---- P8：两个目录下的 *.bak*，跨目录统一按 mtime 排序取最近 N 个 ----
    # 去重：同一文件可能已被 P7 收进 delete（.bak 也是 .sqlite3），
    # 这里用 seen 集合避免一条路径出现两次（否则删除时第二遍 FileNotFound）。
    all_baks = []
    for bdir in (STATE, ROOT_BACKUPS):
        if bdir.exists():
            all_baks.extend(p for p in bdir.glob("*.bak*") if p.is_file())
    baks = sorted(all_baks, key=lambda x: x.stat().st_mtime, reverse=True)
    seen: set[str] = set()
    for i, p in enumerate(baks):
        if str(p) in seen:
            continue
        seen.add(str(p))
        rec = {"path": str(p), "name": p.name, "bytes": p.stat().st_size,
               "date": _date_of(p.name),
               "mtime": time.strftime("%Y-%m-%d %H:%M",
                                      time.localtime(p.stat().st_mtime)),
               "rule": "P8-keep" if i < KEEP_BAK_N else "P8"}
        if rec["path"] in {d["path"] for d in delete}:
            continue        # 已被 P7 收走，不重复登记
        (keep if i < KEEP_BAK_N else delete).append(rec)

    return delete, keep


def main() -> int:
    ap = argparse.ArgumentParser(description="备份与 .bak 清理")
    ap.add_argument("--apply", action="store_true", help="真删（默认 dry-run）")
    args = ap.parse_args()

    delete, keep = plan()
    ts = time.strftime("%Y%m%d-%H%M")
    manifest = STATE / f"cleanup-manifest-{ts}.jsonl"

    def mb(x: int) -> str:
        return f"{x / 1048576:.1f}MB"

    print(f"要删 {len(delete)} 项，释放 {mb(sum(d['bytes'] for d in delete))}")
    for d in delete[:12]:
        print(f"  [{d['rule']}] {mb(d['bytes']):>10}  {d['name']}")
    if len(delete) > 12:
        print(f"  … 另有 {len(delete) - 12} 项")
    print(f"\n保留 {len(keep)} 项")
    for k in keep[:12]:
        print(f"  [{k['rule']}] {mb(k['bytes']):>10}  {k['name']}")
    if len(keep) > 12:
        print(f"  … 另有 {len(keep) - 12} 项")

    manifest.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in delete + keep),
        encoding="utf-8")
    print(f"\n清单已写: {manifest}")

    if not args.apply:
        print("[DRY-RUN] 未删除。加 --apply 执行。")
        return 0

    ok = 0
    failed = 0
    log = STATE / f"cleanup-done-{ts}.jsonl"
    lines = []
    for d in delete:
        p = Path(d["path"])
        try:
            p.unlink()
            ok += 1
            lines.append(json.dumps({**d, "deleted": True}, ensure_ascii=False))
        except OSError as e:
            failed += 1
            lines.append(json.dumps({**d, "deleted": False,
                                     "error": str(e)}, ensure_ascii=False))
    log.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n已删除 {ok} 项，失败 {failed} 项；日志 {log}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
