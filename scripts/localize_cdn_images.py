"""R259 CDN 图片本地化试点/全量：只处理 vault 实际嵌入的 CDN 图 URL。

复用 scripts/download_obsidian_images.py 的 fetch / local_of / ext_of，
但目标集限定为「vault 里仍写着 CDN 链接」的那批 URL（manifest 漏网的新增批），
避免每次都重扫全量 2918 个 URL。

--dry-run 只列出计划动作，不下载不替换。
"""
import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scripts.build_obsidian as bo  # noqa: E402
from scripts.download_obsidian_images import fetch, ext_of, IMAGES  # noqa: E402


def local_of(url: str) -> str:
    """与 download_obsidian_images.py 内同名函数保持一致（那边是 main 内局部函数）。"""
    return f"img_{hashlib.md5(url.encode()).hexdigest()[:12]}{ext_of(url)}"

URL_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)]+)\)")
AUTO_BEGIN = bo.AUTO_BEGIN
AUTO_END = bo.AUTO_END


def collect():
    """返回 [(path, auto_text, [urls])]，只含仍写 CDN 链接的笔记。"""
    out = []
    for p in bo.COLLECT.rglob("*.md"):
        t = p.read_text(encoding="utf-8", errors="ignore")
        if AUTO_BEGIN not in t:
            continue
        auto = t.split(AUTO_BEGIN, 1)[1].split(AUTO_END, 1)[0]
        us = URL_RE.findall(auto)
        if us:
            out.append((p, t, auto, us))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", type=int, default=3, help="试点笔记数；0=全部")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    notes = collect()
    if args.notes:
        notes = notes[:args.notes]
    print(f"目标笔记 {len(notes)} 篇，URL {sum(len(n[3]) for n in notes)} 个")
    IMAGES.mkdir(parents=True, exist_ok=True)

    ok = fail = 0
    failed = []
    urls_all = [u for _p, _full, _auto, us in notes for u in us]
    for p, full, auto, urls in notes:
        for u in urls:
            tgt = IMAGES / local_of(u)
            if tgt.exists() and tgt.stat().st_size:
                ok += 1
                continue
            if args.dry_run:
                print(f"  [dry] 下载 {local_of(u)} <- {u[:70]}")
                continue
            good, msg = fetch(u, tgt)
            if good:
                ok += 1
            else:
                fail += 1
                failed.append({"url": u[:110], "error": msg, "note": str(p)})

    if args.dry_run:
        print(f"dry-run：可下载 {ok}｜需下载 {fail}")
        return 0

    # 改写引用（只改 AUTO 区；本地文件不存在则保留 CDN 外链作为回退）
    replaced = 0
    touched = []
    for p, full, auto, urls in notes:
        present = set(URL_RE.findall(auto))
        if not present:
            continue
        new_auto = auto
        for u in present:
            lp = IMAGES / local_of(u)
            if not (lp.exists() and lp.stat().st_size):
                continue
            new_auto = re.sub(
                r"!\[[^\]]*\]\(" + re.escape(u) + r"\)",
                "![[" + f"images/{local_of(u)}" + "]]",
                new_auto)
        if new_auto != auto:
            head, rest = full.split(AUTO_BEGIN, 1)
            _, tail = rest.split(AUTO_END, 1)
            p.write_text(head + AUTO_BEGIN + new_auto + AUTO_END + tail,
                        encoding="utf-8")
            replaced += 1
            touched.append(str(p))

    print(f"下载/复用 {ok}｜失败 {fail}｜改写笔记 {replaced}")
    for d in failed[:8]:
        print("  FAIL", d["error"], "|", d["note"][-60:])

    # 回写 manifest 状态。必须写：download_obsidian_images.py 的链接替换环节
    # 按 `status.get(url) != "ok"` 过滤，状态缺失 → 永远不替换（这正是
    # build_obsidian 整份覆盖 manifest 冲掉 url_status 造成的后果，R259 已修）。
    # 状态集 = manifest.all_urls（全集）∪ 本次目标 URL；
    # 判定只认「本地文件存在且非空」——已经下载过的直接记 ok，不用重下。
    from scripts.download_obsidian_images import MANIFEST
    if MANIFEST.exists():
        man = json.loads(MANIFEST.read_text(encoding="utf-8"))
        st = dict(man.get("url_status") or {})
        universe = list(dict.fromkeys(
            list(man.get("all_urls") or []) + urls_all))
        for u in universe:
            lp = IMAGES / local_of(u)
            st[u] = "ok" if (lp.exists() and lp.stat().st_size) else "failed"
        man["url_status"] = st
        man["last_download_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        man["failed_detail"] = failed[:200]
        MANIFEST.write_text(json.dumps(man, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        okn = sum(1 for v in st.values() if v == "ok")
        print(f"manifest 已回写：url_status {len(st)} 条（ok {okn}）")

    out = ROOT / "output" / "r259-image-localize-result.json"
    out.write_text(json.dumps({"ok": ok, "fail": fail, "replaced": replaced,
                               "failed": failed, "touched": touched},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print("明细:", out)
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
