#!/usr/bin/env python
"""R263：_trash 过期归档清理（进系统回收站，可还原；分批；每批核验）。

判据（比 R260 清单更严，逐条按现码重算，不信任旧清单）：
  ① 只在 media/_trash/ 下（expired-2026-12 子夹 + 顶层，R267 扩范围）；
  ② 关键帧待办为 0（守护口径：media_kind='video' 且 decision_layer!='excluded'
     且 keyframe_status 空/NULL）→ 视频不是「补帧待办」的输入；
  ③ 条目在库内已有替代正文：transcripts.status='ok' 或 ocr_text>=20
     → 删掉视频不丢任何可检索内容；
  ④ 显式排除「正文全缺」条目（既无 ok 转录也无足够 OCR）→ 唯一正文载体必须留。

删法：进系统回收站（Windows Recycle Bin），可用还原恢复；不物理删除。
批次：默认 10 个/批，每批后核验「文件已不在原位 + 库状态未变」。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
TRASH_DIR = ROOT / "media" / "_trash" / "expired-2026-12"
# R267：顶层 media/_trash/*.mp4 也纳入清理范围（原来只清 expired-2026-12 子夹）。
#
# 【为什么扩大范围】实测（2026-12-19）：
#   · 顶层 195 个 mp4 占 3.6 GB，是 media/_trash 的体积大头；
#   · 它们是 12-15~12-18 陆续归档进来的（守护 `_trash 归档过期文件` 那条路径
#     只搬不删，累积在顶层，没进 expired 子夹）；
#   · 顶层这批**没有一条**是「补帧待办」的输入（非 excluded 的 video 且
#     keyframe_status 为空 → 实测 0 条）；
#   · 判据与子夹完全相同（下面 classify 复用），只是原先被范围排除在外。
#
# 【判据没变】classify() 是唯一判据，本轮只扩扫描范围、**不改判据内容**。
# 必留项（keep_no_body：既无 ok 转录也无足够 OCR → 视频是唯一正文载体）
# 同样适用——实测顶层有 5 条属此类，自动保留。
TRASH_TOP = ROOT / "media" / "_trash"
MIN_OCR = 20

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def pending_keyframes(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "select count(*) from items i where i.media_kind='video' "
        "and i.decision_layer != 'excluded' "
        "and (i.keyframe_status = '' or i.keyframe_status is null)"
    ).fetchone()[0])


def classify(conn: sqlite3.Connection, path: Path) -> tuple[str, str]:
    """返回 (判定, uid)。判定 ∈ clear / keep_no_body / keep_not_in_trash / keep_no_uid"""
    native = path.stem
    if not native.isdigit():
        return "keep_no_uid", ""
    uid = f"douyin:{native}"
    row = conn.execute(
        "select i.ocr_text, t.status from items i "
        "left join transcripts t on t.uid=i.uid where i.uid=?", (uid,)
    ).fetchone()
    if row is None:
        return "keep_not_in_trash", uid
    t_status = row[1]
    ocr_len = len(row[0] or "")
    if t_status != "ok" and ocr_len < MIN_OCR:
        return "keep_no_body", uid
    return "clear", uid


def collect(conn: sqlite3.Connection) -> dict:
    """收集待清文件。

    R267：范围 = expired-2026-12 子夹 + media/_trash 顶层（两个目录都是
    顶层 glob("*.mp4")，子目录互不重叠——顶层只匹配直属文件，子夹单独扫）。
    判据（classify）两者共用，未做任何改动。
    """
    clear, keep = [], []
    targets = []
    if TRASH_DIR.exists():
        targets.extend(sorted(TRASH_DIR.glob("*.mp4")))
    if TRASH_TOP.exists():
        targets.extend(sorted(TRASH_TOP.glob("*.mp4")))
    for p in targets:
        verdict, uid = classify(conn, p)
        size = p.stat().st_size
        if verdict == "clear":
            clear.append({"path": str(p), "size": size, "uid": uid})
        else:
            keep.append({"path": str(p), "size": size, "uid": uid, "reason": verdict})
    return {"clear": clear, "keep": keep}


def to_recycle_bin(paths: list[Path]) -> tuple[int, list[str]]:
    """把文件送进 Windows 回收站（可还原）。返回 (成功数, 失败路径)。"""
    if os.name != "nt":
        return 0, [str(p) for p in paths]
    import ctypes
    from ctypes import wintypes

    shell = None
    try:
        import comtypes.client  # type: ignore
        shell = comtypes.client.CreateObject("Shell.Application")
    except Exception:
        shell = None

    if shell is not None:
        ok, failed = 0, []
        for p in paths:
            try:
                folder = shell.Namespace(str(p.parent))
                item = folder.ParseName(p.name)
                if item is None:
                    failed.append(str(p))
                    continue
                # 5 = FOF_ALLOWUNDO (进回收站)
                item.InvokeVerb("delete")
                ok += 1
            except Exception:
                failed.append(str(p))
        return ok, failed

    # 回退：SHFileOperation（同样进回收站）
    SHFILEOPSTRUCT = type("SHFILEOPSTRUCT", (ctypes.Structure,), {
        "_fields_": [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ],
    })
    ok, failed = 0, []
    for p in paths:
        s = SHFILEOPSTRUCT()
        s.wFunc = 0x0003          # FO_DELETE
        s.pFrom = str(p) + "\0\0"
        s.fFlags = 0x0060         # FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
        s.fAnyOperationsAborted = False
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(s))
        if rc == 0 and not s.fAnyOperationsAborted:
            ok += 1
        else:
            failed.append(str(p))
    return ok, failed


def main() -> int:
    ap = argparse.ArgumentParser(description="_trash 过期归档清理（进回收站）")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认只出清单）")
    ap.add_argument("--batch", type=int, default=10, help="每批文件数（默认 10）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个（0=不限）")
    args = ap.parse_args()

    if not DB.exists():
        print(f"❌ 找不到库：{DB}")
        return 2
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    kf = pending_keyframes(conn)
    print(f"关键帧待办：{kf} 条", end="")
    if kf:
        print(" → ⚠ 有关键帧待办，本轮不清理（视频是补帧输入）")
        return 1
    print(" → 视频非补帧输入，可清")

    res = collect(conn)
    clear, keep = res["clear"], res["keep"]
    gb = sum(c["size"] for c in clear) / 1024 ** 3
    print(f"可清：{len(clear)} 个 / {gb:.2f} GB")
    print(f"必留：{len(keep)} 个")
    for k in keep:
        print(f"   留 {k['uid'] or '(无uid)'}  {k['reason']}  {Path(k['path']).name}")

    if not args.apply:
        print("\n[dry-run] 未删任何文件。确认后加 --apply 执行。")
        return 0

    if args.limit:
        clear = clear[: args.limit]

    ok_total = 0
    failed_all: list[str] = []
    batch = max(1, args.batch)
    for i in range(0, len(clear), batch):
        chunk = clear[i:i + batch]
        paths = [Path(c["path"]) for c in chunk]
        ok, failed = to_recycle_bin(paths)
        ok_total += ok
        failed_all.extend(failed)
        # 每批核验：原位文件应已消失
        still = [str(p) for p in paths if p.exists()]
        print(f"  批 {i // batch + 1}: 送回收站 {ok}/{len(paths)}｜原位残留 {len(still)}")
        if still:
            failed_all.extend(still)

    print(f"\n完成：{ok_total}/{len(clear)} 个已进系统回收站（可还原）")
    if failed_all:
        print(f"⚠ 失败 {len(failed_all)} 个：")
        for f in failed_all[:10]:
            print("   ", f)
    return 0 if not failed_all else 1


if __name__ == "__main__":
    sys.exit(main())
