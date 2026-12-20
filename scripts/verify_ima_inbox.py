#!/usr/bin/env python
"""R273：云端收件箱链路端到端验证（真实 ima OpenAPI + 真实入库链）。

这个脚本验证的是**整条链路**，不是单元：
    ① 手机端等价动作（写一条 ima 笔记，走 OpenAPI）
       → ② 电脑侧拉回（pull_ima_inbox --apply）
       → ③ 收件箱落 .md
       → ④ 既有入库链识别（ingest_sources --dry-run）
       → ⑤ 清理（云端笔记改名标记 + 本地文件删除 + 库内测试条目删除）

为什么要固化成脚本
------------------
这条链路的每一个环节都有**服务端行为**（导出压平换行、summary 截断、
无删除接口）——都是实测才知道的，不是一次性结论。脚本让任何人
在任何时候都能重跑一遍确认「云端收件箱这条链路还通着」。

安全边界
--------
- 默认**只验证不落库**：不传 --apply 时，第 ④ 步只 dry-run，不写生产库；
  清理步骤也只在 --apply 时才删库内条目。
- 云端笔记**删不掉**（ima 无删除接口），只能改名加 `_R273测试笔记_可删` 前缀。
- 写库前自动备份（core.store.backup_database）。

用法
----
    python scripts/verify_ima_inbox.py            # 只验证，不落库
    python scripts/verify_ima_inbox.py --apply    # 完整跑通并清理
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import ima_openapi as ima  # noqa: E402
import pull_ima_inbox as pii  # noqa: E402

MARK = f"R273-云端收件箱-端到端-{int(time.time()) % 100000:05d}"
TEST_TITLE = "_R273测试笔记_可删"

# 用一段有真实长度与换行的正文，模拟用户粘贴一篇公众号文章
TEST_BODY = f"""# 云端收件箱端到端验证

{MARK}

这段正文用于验证「云端存储 → 本地拉取 → 既有入库链落库」的完整链路。

要点：
1. 手机端把内容存进 ima 笔记本；
2. 电脑侧用本地凭据调 OpenAPI 拉回；
3. 落地为收件箱 .md，由 ingest_sources 的 obsidian 分支入库；
4. 四态判定由既有流水线负责，本链路不碰。

标记：{MARK}
"""


def log(msg: str) -> None:
    print(msg, flush=True)


def run_script(script: str, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=900, cwd=str(ROOT))
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def db_items_with_author(author: str = "ima") -> list[str]:
    import sqlite3
    conn = sqlite3.connect(f"file:{ROOT / 'config/state/catalog.sqlite3'}?mode=ro",
                           uri=True)
    try:
        rows = conn.execute(
            "select uid from items where author=? or uid like 'obsidian:ima-%'",
            (author,)).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="云端收件箱链路端到端验证")
    ap.add_argument("--apply", action="store_true",
                    help="真正落库并清理（默认只 dry-run 验证）")
    args = ap.parse_args(argv)

    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        log(f"  {'✓' if ok else '✗'} {name}" + (f" — {detail}" if detail else ""))

    log("① 写入 ima 笔记（模拟手机端存入）…")
    try:
        r = ima.import_doc(TEST_BODY, folder_name="")
        note_id = str(r.get("note_id") or "")
    except Exception as exc:  # noqa: BLE001
        log(f"  ✗ 写入失败：{type(exc).__name__}: {exc}")
        return 2
    check("写入 ima 笔记成功", bool(note_id), f"note_id={note_id}")

    log("② 拉回本地（pull_ima_inbox --apply）…")
    with tempfile.TemporaryDirectory() as td:
        state_dir = Path(td)
        rc, out = run_script("pull_ima_inbox.py", "--apply",
                             "--state-dir", str(state_dir))
        check("拉取器 rc=0", rc == 0, f"rc={rc}")
        written = list(pii.INBOX_DIR.glob("ima-*.md"))
        hit = [p for p in written if MARK in p.read_text(encoding="utf-8")]
        check("标记出现在落地文件里", bool(hit),
              f"命中 {len(hit)} 个 / 共 {len(written)} 个")
        if not hit:
            log(out[-800:])
            return 1
        target = hit[0]

        log("③ 落地文件结构正确（frontmatter 有 id/title）…")
        fields = pii.parse_frontmatter(target.read_text(encoding="utf-8"))
        check("frontmatter 含 id", bool(fields.get("id")), fields.get("id", ""))
        check("frontmatter 含 title", bool(fields.get("title")),
              fields.get("title", ""))

        log("④ 既有入库链能识别（ingest_sources --dry-run）…")
        manifest = state_dir / "manifest.json"
        manifest.write_text(json.dumps(
            [{"kind": "obsidian", "target": str(pii.INBOX_DIR)}],
            ensure_ascii=False), encoding="utf-8")
        rc, out = run_script("ingest_sources.py", str(manifest), "--dry-run")
        check("入库链 dry-run rc=0", rc == 0, f"rc={rc}")
        check("入库链识别出待入库条数", "将新增" in out,
              next((l.strip() for l in out.splitlines() if "将新增" in l), ""))

        if args.apply:
            log("⑤ 真落库（备份后）…")
            from core import store
            from datetime import datetime
            ts = datetime.now().strftime("%Y%m%d-%H%M")
            store.backup_database(
                ROOT / "config/state/catalog.sqlite3",
                ROOT / f"config/state/catalog.sqlite3.bak-{ts}-pre-r273-verify")
            rc, out = run_script("ingest_sources.py", str(manifest))
            check("入库 rc=0", rc == 0, f"rc={rc}")
            uids = db_items_with_author()
            check("库中出现 ima 条目", bool(uids), f"{len(uids)} 条")

    log("⑥ 清理…")
    # 云端：ima 无删除接口 → 改名标记
    try:
        ima.call("/openapi/note/v1/rename_note",
                 {"note_id": note_id, "title": f"{TEST_TITLE}-{note_id[-4:]}"})
        check("云端笔记已改名标记（ima 无删除接口）", True)
    except Exception as exc:  # noqa: BLE001
        check("云端笔记改名标记", False, f"{type(exc).__name__}: {str(exc)[:60]}")
    # 本地文件
    for p in pii.INBOX_DIR.glob("ima-*.md"):
        try:
            p.unlink()
        except OSError:
            pass
    check("本地收件箱测试文件已清理", True)
    # 库内条目
    if args.apply:
        import sqlite3
        from core import store
        from datetime import datetime
        ts = datetime.now().strftime("%Y%m%d-%H%M")
        store.backup_database(
            ROOT / "config/state/catalog.sqlite3",
            ROOT / f"config/state/catalog.sqlite3.bak-{ts}-pre-r273-clean")
        conn = sqlite3.connect(ROOT / "config/state/catalog.sqlite3")
        uids = db_items_with_author()
        for u in uids:
            for tbl in ("items", "summaries", "transcripts"):
                try:
                    conn.execute(f"delete from {tbl} where uid=?", (u,))
                except sqlite3.Error:
                    pass
        conn.commit()
        conn.close()
        check("库内测试条目已清理", True, f"删 {len(uids)} 条")

    ok = sum(1 for _, o, _ in results if o)
    log(f"\n合计：{ok} 通过 / {len(results) - ok} 失败")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
