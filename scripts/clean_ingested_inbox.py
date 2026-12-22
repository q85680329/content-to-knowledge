#!/usr/bin/env python
"""入库后清理收件箱：图片先归位，再把已入库源文件送进系统回收站（可还原）。

背景（2026-12-20 用户拍板）：
  手机投进 `00-收件箱` 的文章/文字，被 collect_inputs + ingest_sources 入库后，
  收件箱那份 .md 就成了冗余副本（正文已永久存进 generic-kb/ + catalog.sqlite3 + 卷）。
  用户要求：入库成功后自动清掉收件箱，保持收件箱干净。

  但 obsidian 来源的文章图片引用指向「笔记旁边的 附件资源/…」，而原图只存在
  收件箱里 → 图一直是裂的。所以清理前必须先把图片归位到笔记旁和卷旁，
  否则删收件箱 = 图彻底丢失。用户 2026-12-20 拍板「先归位再删」。

安全判据（每一条都必须满足，否则保留，绝不误删手写笔记）：
  1. 只扫 config.json inputs.vault 下的收件箱目录（00-收件箱 / Obsidian收件箱），
     不碰 90-模板 / 10-知识库 / .obsidian 等其它目录；
  2. 只处理 .md/.txt/.markdown 源文件 + 同名「附件资源/<文件名>/」图片目录；
  3. 按 uid 反查编目库：uid = obsidian:sha256(f"obsidian:{ident}")[:16]，
     ident 为 frontmatter id 或相对收件箱根的路径（实测校准，与入库侧同源）；
     只有库里存在该 uid 且 transcripts.status='ok'（正文已落盘）才判定「已入库」；
  4. 图片归位：先复制到 generic-kb/附件资源/<名>/ 和 ima-export/附件资源/<名>/，
     校验数量+大小一致才算成功；归位失败则跳过该文件的所有删除（含 .md）；
  5. 默认 dry-run（只列会删谁 + 归位计划）；--apply 才真做；
  6. 删除走系统回收站（SHFileOperation FOF_ALLOWUNDO），可还原，不物理删除；
  7. 分批（默认 10 个/批），每批后核验源文件已不在原位；
  8. 跳过任何带 frontmatter `keep_inbox: true` 的文件（用户可主动保护）。

用法：
    python scripts/clean_ingested_inbox.py              # dry-run 预览
    python scripts/clean_ingested_inbox.py --apply      # 真做（归位+进回收站）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
CONFIG = ROOT / "config" / "config.json"
NOTE_DIR = ROOT / "generic-kb"
EXPORT_DIR = ROOT / "ima-export"
BATCH = 10

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def load_inbox_dirs() -> list[Path]:
    """从 config.json 解析 vault 下的收件箱目录（唯一真相源）。"""
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    inp = cfg.get("inputs", {})
    vault = Path(inp.get("vault") or r"F:\Obsidian仓库")
    names = inp.get("dir_names", {}).get("obsidian", ["00-收件箱", "Obsidian收件箱"])
    return [d for d in (vault / n for n in names) if d.is_dir()]


def frontmatter_field(path: Path, key: str) -> str:
    """读 frontmatter 的某个字段（id / keep_inbox），找不到返回空串。"""
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:600]
    except OSError:
        return ""
    lines = head.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.strip().lower().startswith(key.lower() + ":"):
            return line.split(":", 1)[1].strip().strip('"\'')
    return ""


def seed_for(path: Path, inbox_root: Path) -> str:
    """与 adapters.source_adapters.doc_from_obsidian_file 同源的 seed。

    实测校准（2026-12-20）：入库侧 seed = f"obsidian:{ident}"，
    ident 是 frontmatter id 或 Windows 反斜杠形式的相对路径；
    uid = platform + sha256(seed)[:16]。用正斜杠或不带前缀都会算错 uid。
    """
    ident = frontmatter_field(path, "id") or str(path.relative_to(inbox_root))
    return f"obsidian:{ident}"


def uid_for(path: Path, inbox_root: Path) -> str:
    seed = seed_for(path, inbox_root)
    return f"obsidian:{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


def is_ingested(conn: sqlite3.Connection, uid: str) -> tuple[bool, str]:
    """判定是否已安全入库：库里有该 uid 且正文已落盘。"""
    row = conn.execute(
        "select i.keep_status, t.status, t.chars, "
        "(select count(*) from summaries s where s.uid=i.uid and s.status='ok') as sm_ok "
        "from items i left join transcripts t on t.uid=i.uid where i.uid=?",
        (uid,),
    ).fetchone()
    if row is None:
        return False, "库内无此 uid"
    keep_status, t_status, t_chars, sm_ok = row
    if keep_status == "drop":
        return False, "条目被判 drop（不进库）"
    if t_status != "ok" or (t_chars or 0) < 20:
        return False, f"正文未落盘（status={t_status}, chars={t_chars}）"
    return True, f"已入库（转录{t_chars}字，摘要{'有' if sm_ok else '待生成'}）"


def attachment_dir(path: Path) -> Path:
    """图片附件目录。

    Obsync 的命名规则：附件目录名 = 笔记 frontmatter 的 title（不含日期前缀），
    而文件名是「日期 - 标题.md」，两者不一致。所以优先用 frontmatter title，
    回退到文件名 stem（去掉「YYYY-MM-DD - 」前缀）和原始 stem。
    """
    title = frontmatter_field(path, "title").strip()
    stem = path.stem
    import re
    stem_no_date = re.sub(r"^\d{4}-\d{2}-\d{2}\s*-\s*", "", stem).strip()
    base = path.parent / "附件资源"
    for name in dict.fromkeys([title, stem_no_date, stem]):
        if not name:
            continue
        cand = base / name
        if cand.is_dir():
            return cand
    return base / (title or stem_no_date or stem)  # 未找到时返回首选，供调用方判断


def dir_manifest(d: Path) -> dict[str, int]:
    """目录内文件名→字节数（用于归位校验）。"""
    return {p.name: p.stat().st_size for p in sorted(d.iterdir()) if p.is_file()}


def relocate_attachments(src: Path, note_dir: Path, export_dir: Path) -> tuple[bool, str]:
    """把收件箱图片归位到笔记旁和卷旁，校验一致后才返回成功。"""
    if not src.is_dir():
        return True, "无图片附件，无需归位"
    src_manifest = dir_manifest(src)
    if not src_manifest:
        return True, "附件目录为空，无需归位"
    sub = src.name
    targets = [note_dir / "附件资源" / sub, export_dir / "附件资源" / sub]
    for tgt in targets:
        try:
            tgt.mkdir(parents=True, exist_ok=True)
            for name, size in src_manifest.items():
                dst_file = tgt / name
                if dst_file.exists() and dst_file.stat().st_size == size:
                    continue  # 已归位且大小一致，复用
                shutil.copy2(src / name, dst_file)
        except OSError as exc:
            return False, f"归位失败 {tgt}: {exc}"
        if dir_manifest(tgt) != src_manifest:
            return False, f"归位校验失败 {tgt}（文件数或大小不一致）"
    return True, f"归位成功：{len(src_manifest)} 张图 → generic-kb + ima-export"


def to_recycle_bin(paths: list[Path]) -> tuple[int, list[str]]:
    """把文件/目录送进 Windows 回收站（可还原）。复用 cleanup_expired_trash 的实现。"""
    if os.name != "nt":
        return 0, [str(p) for p in paths]
    import ctypes
    from ctypes import wintypes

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


def collect(conn: sqlite3.Connection, inbox_dirs: list[Path]) -> tuple[list[dict], list[dict]]:
    """返回 (可清理清单, 保留清单)。可清理项已通过归位预检（dry-run 下不真复制）。"""
    clear, keep = [], []
    for root in inbox_dirs:
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.name.startswith(".") or p.name == "PLACEHOLDER.keep":
                continue
            if p.suffix.lower() not in {".md", ".txt", ".markdown"}:
                continue
            uid = uid_for(p, root)
            ingested, why = is_ingested(conn, uid)
            if frontmatter_field(p, "keep_inbox").lower() == "true":
                keep.append({"path": str(p), "why": "frontmatter keep_inbox: true"})
            elif ingested:
                ad = attachment_dir(p)
                clear.append({
                    "path": str(p),
                    "uid": uid,
                    "why": why,
                    "attachments": str(ad) if ad.is_dir() else None,
                    "src_root": str(root),
                })
            else:
                keep.append({"path": str(p), "why": why})
    return clear, keep


def main() -> int:
    ap = argparse.ArgumentParser(description="入库后清理收件箱（图片归位 + 送回收站，可还原）")
    ap.add_argument("--apply", action="store_true", help="真做（默认 dry-run 预览）")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    inbox_dirs = load_inbox_dirs()
    if not inbox_dirs:
        print("[停止] config.json 里没有可用的收件箱目录")
        return 2
    print(f"收件箱目录：{[str(d) for d in inbox_dirs]}")

    clear, keep = collect(conn, inbox_dirs)
    print(f"\n待清理 {len(clear)} 个｜保留 {len(keep)} 个")
    for c in clear:
        print(f"  [清] {c['path']}  ({c['why']})")
        if c["attachments"]:
            print(f"       附件：{c['attachments']}（将先归位到 generic-kb + ima-export）")
    if keep:
        print("\n保留明细：")
        for k in keep:
            print(f"  [留] {k['path']}  ({k['why']})")

    if not args.apply:
        print("\n（dry-run：未归位、未删除；加 --apply 才真做）")
        conn.close()
        return 0
    if not clear:
        print("\n无待清理文件")
        conn.close()
        return 0

    skipped: list[str] = []
    cleared: list[dict] = []
    # 阶段 1：图片归位（失败则整条跳过，绝不删）
    print("\n=== 阶段 1：图片归位 ===")
    for c in clear:
        if c["attachments"]:
            ok, msg = relocate_attachments(Path(c["attachments"]), NOTE_DIR, EXPORT_DIR)
            print(f"  [{'OK' if ok else '跳过'}] {Path(c['attachments']).name}: {msg}")
            if not ok:
                skipped.append(c["path"])
                continue
        cleared.append(c)

    # 阶段 2：送回收站
    print(f"\n=== 阶段 2：送回收站（{len(cleared)} 个）===")
    total_ok = total_fail = 0
    for i in range(0, len(cleared), BATCH):
        batch = cleared[i:i + BATCH]
        targets = []
        for c in batch:
            targets.append(Path(c["path"]))
            if c["attachments"]:
                targets.append(Path(c["attachments"]))
        ok, failed = to_recycle_bin(targets)
        total_ok += ok
        total_fail += len(failed)
        still = [c["path"] for c in batch if Path(c["path"]).exists()]
        print(f"  批次 {i // BATCH + 1}：送回收站 {ok} 成功 / {len(failed)} 失败；"
              f"仍在本位 {len(still)} 个")
        for s in still:
            print(f"    [warn] 未清除：{s}")

    conn.close()
    print(f"\n完成：送回收站 {total_ok} 项｜失败 {total_fail} 项｜"
          f"归位失败跳过 {len(skipped)} 项（均可在回收站还原）")
    return 0 if (total_fail == 0 and not skipped) else 1


if __name__ == "__main__":
    raise SystemExit(main())
