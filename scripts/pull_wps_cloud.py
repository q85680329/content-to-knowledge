#!/usr/bin/env python
"""WPS 云盘全量拉取(R204 API 路线):KDocs API → 本地镜像目录。

与 WPSDrive 客户端同步互补:客户端被「按需下载」卡住(2911 条里 2741 条
本地只有占位),API 拉取按 file_token 直接拿临时下载地址,不受按需下载
限制;.wpsonline 在线文档无本体可下,登记进清单后续走提取接口。

输出:D:/douyin-knowledge/wps-cloud-src/(镜像云端相对路径)
状态:ima-export/wps/.pull-state.json(断点续传+每日计数)
限流:测试应用下载 500 次/天 → 默认 --limit 450 留余量,跨天自动重置;
      增量按 (mtime,size) 跳过已拉文件,断点续跑几天拉完全量。

用法:
  python scripts/pull_wps_cloud.py --dry-run        # 列表统计,不下载
  python scripts/pull_wps_cloud.py --limit 450      # 今日拉 450 个
  python scripts/pull_wps_cloud.py --all            # 忽略每日限额(正式应用)
拉完后解析:
  python scripts/ingest_wps.py --src D:/douyin-knowledge/wps-cloud-src
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import kdocs_client as kc  # noqa: E402

DEST = ROOT / "wps-cloud-src"
STATE = ROOT / "ima-export" / "wps" / ".pull-state.json"
DAILY_LIMIT_DEFAULT = 450      # 测试应用 500/天,留 50 余量给纠错重试

ONLINE_EXTS = {".wpsonline", ".khi"}   # 在线文档:无本体,登记清单


def load_state() -> dict:
    if STATE.exists():
        st = json.loads(STATE.read_text(encoding="utf-8"))
    else:
        st = {}
    if st.get("date") != date.today().isoformat():
        st["date"] = date.today().isoformat()
        st["downloads_today"] = 0
    st.setdefault("files", {})     # file_token → {"name","size","mtime","path"}
    st.setdefault("online_docs", [])  # [name] 在线文档清单
    return st


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def norm_rel(file: dict) -> str:
    """云端相对路径:防御性取字段(flat 接口字段名未实测,多候选)。"""
    for key in ("path", "full_path", "parent_path"):
        v = file.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip("/\\")
    name = (file.get("fname") or file.get("name") or file.get("file_name")
            or file.get("file_token") or "unnamed")
    return name


def file_mtime_size(file: dict) -> tuple[int, int]:
    mtime = int(file.get("mtime") or file.get("update_time") or 0)
    size = int(file.get("fsize") or file.get("size") or 0)
    return mtime, size


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as resp, \
            open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
    tmp.replace(dest)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="只统计不下载")
    ap.add_argument("--limit", type=int, default=DAILY_LIMIT_DEFAULT,
                    help=f"今日最多下载 N 个(默认 {DAILY_LIMIT_DEFAULT},测试应用限 500/天)")
    ap.add_argument("--all", action="store_true", help="忽略每日限额(正式应用)")
    args = ap.parse_args()

    files = kc.list_files_flat()
    st = load_state()
    todo: list[dict] = []
    skipped = online = 0
    for f in files:
        ftoken = f.get("file_token") or f.get("id") or ""
        if not ftoken:
            continue
        rel = norm_rel(f)
        if any(rel.lower().endswith(e) for e in ONLINE_EXTS):
            online += 1
            if rel not in st["online_docs"]:
                st["online_docs"].append(rel)
            continue
        prev = st["files"].get(ftoken)
        mtime, size = file_mtime_size(f)
        if prev and prev.get("mtime") == mtime and prev.get("size") == size:
            skipped += 1
            continue
        todo.append({"file": f, "ftoken": ftoken, "rel": rel,
                     "mtime": mtime, "size": size})

    budget = 10**9 if args.all else max(
        0, args.limit - st.get("downloads_today", 0))
    will_do = todo[:budget]
    print(f"云端总数 {len(files)}｜已拉 {skipped}｜在线文档 {online}｜"
          f"待拉 {len(todo)}｜本日额度剩 {budget if not args.all else '∞'}"
          f"(今日已下 {st.get('downloads_today', 0)})")
    if st["online_docs"]:
        print(f"在线文档清单({len(st['online_docs'])} 个,存 state,后续提取):")
        for n in st["online_docs"][:10]:
            print("  ", n)
        if len(st["online_docs"]) > 10:
            print(f"  … 另有 {len(st['online_docs']) - 10} 个")

    if args.dry_run:
        for item in will_do[:15]:
            print("  [待拉]", item["rel"])
        print("[dry-run] 未下载。")
        save_state(st)
        return 0

    ok = fail = 0
    for item in will_do:
        url_path = (f"/api/v1/openapi/personal/files/{item['ftoken']}/download")
        try:
            token = kc.load_token()
            body = kc._api_get(url_path, {"access_token": token})
            durl = ((body.get("data") or {}).get("url")
                    or (body.get("data") or {}).get("download_url"))
            if not durl:
                raise kc.KdocsError(f"无下载地址: {json.dumps(body)[:200]}")
            dest = DEST / item["rel"]
            download(durl, dest)
            st["files"][item["ftoken"]] = {
                "name": item["rel"], "size": item["size"],
                "mtime": item["mtime"], "path": str(dest)}
            st["downloads_today"] = st.get("downloads_today", 0) + 1
            ok += 1
            if ok % 25 == 0:
                print(f"  … {ok}/{len(will_do)}")
                save_state(st)     # 断点续传:每 25 个落盘
        except Exception as exc:   # noqa: BLE001 单文件失败不中断
            fail += 1
            print(f"  ✗ {item['rel'][:50]}: {exc}")
            if fail > 20:
                print("失败超 20,中止(检查 token/网络后重跑,断点续传)。")
                break
    save_state(st)
    print(f"完成:下载 {ok}｜失败 {fail}｜今日累计 {st['downloads_today']}"
          f"｜剩余待拉 {len(todo) - ok - fail}(明天重跑续传)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except kc.KdocsError as exc:
        print(f"✗ {exc}")
        raise SystemExit(1)
