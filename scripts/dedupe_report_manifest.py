#!/usr/bin/env python3
"""R204c：报表桶清单去重（只盘点不删文件）。

背景：
  wps 条目的幂等 seed = 文件绝对路径（source_adapters.doc_from_office_file），
  「稽核表(1).xls」与「稽核表.xls」会作为两条不同记录全部进 catalog。
  重复文件必须在 manifest 阶段剔除，避免 catalog 膨胀。

策略（宁漏勿误伤）：
  1. 内容级：分组内 (size, md5) 完全一致 → 判重复，保留一份（优先无 (1)/(2)/副本
     后缀、mtime 更早的路径），其余从去重清单剔除并登记。
  2. 标题级：文件名剥「(1)/(2)/副本/copy」后缀后相同 → 归组；组内内容不同 →
     保留全部（不同版本），但在报告里列为「同名异版」供人工看。
  3. 跨名级：不同文件名但内容 md5 一致 → 只报告不剔除（文件名不同可能有语义）。

安全：只读源文件（hash 计算），绝不改名/移动/删除任何 WPS 文件；
     --apply 也只写「去重后的清单副本」，原 report-manifest.json 不动。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

# 文件名尾部的复制痕迹
COPY_SUFFIX_RE = re.compile(
    r"[\s\-_]*[(（]\d{1,3}[)）]\s*$"          # (1) (23)
    r"|[\s\-_]*(?:副本|复件|copy|new|最新)[\s\d]*$",
    re.IGNORECASE,
)


def base_name(stem: str) -> str:
    """剥掉一层复制后缀，返回归并键（可叠剥，最多 3 层）。"""
    s = stem.strip()
    for _ in range(3):
        s2 = COPY_SUFFIX_RE.sub("", s).strip()
        if s2 == s:
            break
        s = s2
    return s.lower()


def file_md5(path: Path, _buf: bytearray = bytearray(1 << 20)) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while chunk := f.read(len(_buf)):
            h.update(chunk)
    return h.hexdigest()


def pick_keeper(entries: list[dict]) -> dict:
    """组内保留谁：优先无复制后缀的原名；再比 mtime 早；再比路径短。"""
    def key(e: dict):
        p = Path(e["target"])
        clean = 0 if p.stem == base_name(p.stem) or not COPY_SUFFIX_RE.search(p.stem) else 1
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = float("inf")
        return (clean, mtime, len(str(p)), str(p))
    return min(entries, key=key)


def pick_latest(entries: list[dict]) -> dict:
    """同名异版保留谁：最新修改的一份（用户裁定 2026-12-15）。

    mtime 并列时路径短者优先（确定性，防多次运行结果漂移）。
    """
    def key(e: dict):
        return (-e["_mtime"], len(str(e["target"])), str(e["target"]))
    return min(entries, key=key)


def main() -> int:
    ap = argparse.ArgumentParser(description="报表桶 manifest 去重（只盘点，不删文件）")
    ap.add_argument("manifest", nargs="?",
                    default=str(ROOT / "ima-export/wps/report-manifest.json"))
    ap.add_argument("--apply", action="store_true",
                    help="写出去重后的 manifest 副本（默认只出报告）")
    ap.add_argument("--keep-versions", action="store_true",
                    help="同名异版全保留（旧行为）；默认按用户裁定只保留最新修改")
    ap.add_argument("--out-dir", default=str(ROOT / "output"))
    args = ap.parse_args()

    src = Path(args.manifest)
    rows = json.loads(src.read_text(encoding="utf-8"))
    print(f"清单：{src}（{len(rows)} 条）")

    # 第一遍：文件存在性 + size
    missing, stat_rows = [], []
    for r in rows:
        p = Path(r["target"])
        if not p.exists():
            missing.append(r)
            continue
        st = p.stat()
        stat_rows.append({**r, "_size": st.st_size, "_mtime": st.st_mtime,
                          "_base": base_name(p.stem), "_suffix": p.suffix.lower()})
    print(f"存在 {len(stat_rows)}，缺失 {len(missing)}")

    # 第二遍：按 (归并名, 扩展名) 分组，组内做内容 hash
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in stat_rows:
        groups[(r["_base"], r["_suffix"])].append(r)

    dups: list[dict] = []        # 内容级重复（剔除）
    keep_rows: list[dict] = []
    same_content_diff_name: list[dict] = []  # 跨名同内容（只报告）
    version_diffs: list[dict] = []           # 同名异版（--keep-versions 时保留但报告）
    version_dropped: list[dict] = []         # 同名异版剔除（默认策略：只留最新）
    md5_seen: dict[str, dict] = {}

    for (base, suffix), members in sorted(groups.items()):
        if len(members) == 1:
            keep_rows.append(members[0])
            continue
        # 组内做内容级判断
        by_content: dict[tuple, list[dict]] = defaultdict(list)
        for m in members:
            p = Path(m["target"])
            try:
                m["_md5"] = file_md5(p)
            except OSError as exc:
                print(f"  [hash失败，单独保留] {p.name}：{exc}")
                m["_md5"] = f"unreadable:{m['_size']}"
            by_content[(m["_md5"], m["_size"])].append(m)
        if len(by_content) == 1 and len(members) > 1:
            # 全组内容一致
            keeper = pick_keeper(members)
            keep_rows.append(keeper)
            for m in members:
                if m is not keeper:
                    dups.append({**m, "_keeper": keeper["target"]})
        else:
            # 组内存在不同内容
            if args.keep_versions:
                # 旧行为：同内容子组只留一份，异版保留全部
                for (md5v, size), sub in by_content.items():
                    keeper = pick_keeper(sub)
                    keep_rows.append(keeper)
                    for m in sub:
                        if m is not keeper:
                            dups.append({**m, "_keeper": keeper["target"]})
                    if len(by_content) > 1 and len(sub) == 1:
                        version_diffs.append({**keeper, "_group": f"{base}{suffix}"})
            else:
                # 用户裁定 2026-12-15：同名异版只保留最新修改的一份，
                # 其余版本全部剔出入库清单（WPS 源文件不动）
                keeper = pick_latest(members)
                keep_rows.append(keeper)
                for m in members:
                    if m is not keeper:
                        version_dropped.append(
                            {**m, "_keeper": keeper["target"],
                             "_group": f"{base}{suffix}"})

    # 跨名同内容：以 md5 归并（排除上面已判 dup 的）
    for r in keep_rows:
        md5v = r.get("_md5")
        if not md5v or md5v.startswith("unreadable"):
            continue
        if md5v in md5_seen:
            same_content_diff_name.append(
                {**r, "_peer": md5_seen[md5v]["target"]})
        else:
            md5_seen[md5v] = r

    today = datetime.now().strftime("%Y-%m-%d")
    n_kept, n_dup = len(keep_rows), len(dups)
    print(f"\n结果：保留 {n_kept}，内容级重复剔除 {n_dup}，"
          f"同名异版剔除 {len(version_dropped)}（保留最新），"
          f"跨名同内容 {len(same_content_diff_name)}")

    # 报告
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rep = out / f"R204c-报表桶去重报告-{today}.md"
    lines = [
        f"# R204c 报表桶去重报告（{today}）\n",
        f"- 清单：`{src}`（{len(rows)} 条，缺失文件 {len(missing)} 条）",
        f"- **内容级重复（从入库清单剔除）：{n_dup} 条**",
        f"- **同名异版（用户裁定只保留最新修改）：剔除 {len(version_dropped)} 条**",
        f"- 跨名同内容（只报告，不剔除）：{len(same_content_diff_name)} 条",
        "- 安全声明：未对任何 WPS 云盘文件做修改/删除，只在本项目入库清单层面去重。\n",
        "## 内容级重复明细（dup → keeper）\n",
        "| 重复文件 | 保留文件 | 大小 |",
        "|---|---|---|",
    ]
    for d in dups:
        lines.append(f"| `{Path(d['target']).name}` | `{Path(d['_keeper']).name}` "
                     f"| {d['_size']:,} B |")
    if version_dropped:
        lines += ["\n## 同名异版剔除明细（保留最新修改的一份）\n",
                  "| 归并名 | 剔除文件 | 保留文件 | 剔除件修改时间 |", "|---|---|---|---|"]
        for v in version_dropped:
            mt = datetime.fromtimestamp(v["_mtime"]).strftime("%Y-%m-%d %H:%M")
            lines.append(f"| {v['_group']} | `{Path(v['target']).name}` "
                         f"| `{Path(v['_keeper']).name}` | {mt} |")
    elif version_diffs:
        lines += ["\n## 同名异版（--keep-versions：组内有不同内容，全部保留）\n",
                  "| 归并名 | 文件 | 大小 |", "|---|---|---|"]
        for v in version_diffs:
            lines.append(f"| {v['_group']} | `{Path(v['target']).name}` "
                         f"| {v['_size']:,} B |")
    if same_content_diff_name:
        lines += ["\n## 跨名同内容（只报告）\n",
                  "| 文件 | 内容同于 | 大小 |", "|---|---|---|"]
        for s in same_content_diff_name:
            lines.append(f"| `{Path(s['target']).name}` "
                         f"| `{Path(s['_peer']).name}` | {s['_size']:,} B |")
    if missing:
        lines += ["\n## 缺失文件（清单里有但磁盘上没有）\n"]
        lines += [f"- `{m['target']}`" for m in missing[:50]]
        if len(missing) > 50:
            lines.append(f"- …（共 {len(missing)} 条）")

    # 常设章节：未闭环问题 + 下一轮计划（用户要求每份报告必带）
    lines += [
        "\n## 未闭环问题\n",
        "- WPS 云盘源文件中的重复件/旧版本：本项目只剔除入库清单，"
        "源文件留待你在 WPS 里自行清理",
        "- 入库清单已按「内容级重复剔除 + 同名异版保留最新」执行；"
        "如需回退同名异版策略，加 --keep-versions 重跑 --apply",
        "\n## 下一轮计划\n",
        "1. 用去重清单跑 `ingest_sources.py` 正式入 catalog（幂等，已入库条目自动跳过）",
        "2. 入库后跑 selfcheck 验证报表桶条目可检索",
    ]
    rep.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告：{rep}")

    # 去重后清单副本
    if args.apply:
        dedup_manifest = [
            {k: r[k] for k in ("kind", "target", "title", "bucket", "platform")
             if k in r} for r in keep_rows
        ]
        dst = src.with_name(src.stem + ".dedup.json")
        dst.write_text(json.dumps(dedup_manifest, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        print(f"去重清单：{dst}（{len(dedup_manifest)} 条）——原清单未改动")
    else:
        print("（dry-run：未写去重清单；确认后加 --apply 生成 dedup 副本）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
