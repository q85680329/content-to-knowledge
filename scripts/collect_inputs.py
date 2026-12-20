# -*- coding: utf-8 -*-
"""一键收网：扫描全部输入根，生成清单并交给 ingest_sources 入库。

设计原则（R196，R200 扩展）：
- 只读扫描：绝不移动、重命名或删除任何文件（F:\\本地仓库、F:\\Obsidian仓库 是个人目录）。
- 默认 dry-run：先预览发现到的来源与条数，--apply 才真正入库。
- 幂等：重复扫描同一导出目录安全，已入库条目由 ingest_sources 的 uid 去重跳过。
- 只写两个东西：清单 JSON（config/state/collect-manifest-latest.json）+ 调用 ingest_sources。
- R200：扫描根与目录名全部来自 config.json 的 inputs 段；代码里的内置默认
  仅在配置缺失/损坏时兜底（兼容旧调用），不再是唯一的目录约定来源。

发现的输入源（目录名约定见 config.json inputs.dir_names，见 docs/multi-source-ingest.md）：
- 任意层级含 data.json 的目录            -> kind=wechat_fav（Moect 微信收藏导出）
- 输入根/Obsidian收件箱或00-收件箱/*.md  -> kind=obsidian
- 输入根/报表 / 图片 / WPS文档            -> kind=report / image / wps
- 输入根/网页链接/*.txt                   -> kind=web（每行一个 URL，# 开头为注释）
"""
from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path

# 【R272 修】Windows 控制台默认 GBK 编码，打印非 GBK 字符（实测：某个输入源
# 目录名含 U+20D3 上标字母）会抛 UnicodeEncodeError **让整个收集步骤崩掉**。
# 症状：nightly 维护「一键收网」步 rc=1，报告里是
#   UnicodeEncodeError: 'gbk' codec can't encode character '\u20d3'
# 而崩溃点只是 print(f"  [{e['kind']:>10}] {e['target']}") —— 打印目录名。
# 修法与项目内其他脚本一致（apply_review_decisions.py 等）：stdout 走 UTF-8。
# **注意**：这是纯输出编码问题，不影响收集逻辑；之前 6 次 nightly 都成功，
# 只在扫到那个特殊目录名时才触发（所以此前一直绿灯）。
sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "config.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
REPORT_EXTS = {".xlsx", ".xls", ".csv"}
# 【R274】收件箱文本的扩展名集合——**单一真相源**是 source_adapters.MD_EXTS
# （入库侧用它过滤）。这里必须用同一份，否则会出现「入库支持 .txt 但
# 发现阶段只认 .md」的判据不一致 → 手机端投递的纯文本静默丢失。
try:
    sys.path.insert(0, str(ROOT / "scripts"))
    from source_adapters import MD_EXTS as _MD_EXTS
except Exception:  # noqa: BLE001 兜底：与 source_adapters 当前值保持一致
    _MD_EXTS = {".md", ".markdown", ".txt"}
WPS_DIR_EXTS = {
    ".doc", ".docx", ".dot", ".wps", ".wpt", ".xls", ".xlsx", ".xlt", ".et", ".ett",
    ".ppt", ".pptx", ".pps", ".pot", ".dps", ".dpt", ".pdf", ".ofd", ".csv", ".tsv",
    ".txt", ".md",
}
# R200：仅在 config.json 缺失/损坏时兜底；正常路径以配置为准。
DEFAULT_INPUT_CFG = {
    "input_dir": "00-输入",
    "roots": [{"path": r"F:\本地仓库", "input_dir": "00-输入"}],
    "dir_names": {
        "obsidian": ["00-收件箱", "Obsidian收件箱"],
        "report": ["报表"],
        "image": ["图片"],
        "wps": ["WPS文档"],
        "web": ["网页链接"],
        "wechat_export": ["微信收藏导出"],
    },
}


def load_input_config(config_path: Path | None = None) -> dict:
    """读 config.json 的 inputs 段；缺字段用内置默认补齐，损坏则整体回退。"""
    cfg = copy.deepcopy(DEFAULT_INPUT_CFG)
    path = config_path or CONFIG_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8")).get("inputs", {})
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if raw.get("input_dir"):
        cfg["input_dir"] = raw["input_dir"]
    if isinstance(raw.get("roots"), list) and raw["roots"]:
        cfg["roots"] = raw["roots"]
    if isinstance(raw.get("dir_names"), dict):
        for key, names in raw["dir_names"].items():
            if isinstance(names, list) and names:
                cfg["dir_names"][key] = list(names)
            elif isinstance(names, str) and names:
                cfg["dir_names"][key] = [names]
    return cfg


def _first_existing(base: Path, names: list[str]) -> Path | None:
    """同一类输入允许多个别名目录（迁移期新旧并存），取第一个存在的。"""
    for name in names:
        d = base / name
        if d.is_dir():
            return d
    return None


def _find_moect_exports(repo_root: Path, input_dir: str = "00-输入",
                        export_name: str = "微信收藏导出") -> list[Path]:
    """找含 data.json 的导出目录（输入根一层 + 输入根/微信收藏导出 下）。"""
    found: dict[str, Path] = {}
    candidates: list[Path] = []
    scan_roots = [repo_root, repo_root / input_dir / export_name]
    for base in scan_roots:
        if not base.is_dir():
            continue
        # 当前目录本身或其直接子目录里有 data.json 都算导出目录
        candidates.append(base)
        candidates.extend(p for p in base.iterdir() if p.is_dir())
    for d in candidates:
        if (d / "data.json").is_file():
            found[str(d.resolve())] = d
    return sorted(found.values(), key=lambda p: p.name)


def _has_relevant_file(d: Path, exts: set[str]) -> bool:
    return any(p.suffix.lower() in exts for p in d.rglob("*") if p.is_file())


def _find_web_links(repo_root: Path, input_dir: str = "00-输入",
                    web_name: str = "网页链接") -> list[dict]:
    """输入根/网页链接/*.txt：每行一个 URL，展开成 web 条目。

    适配 wechat-favlink-exporter 等工具导出的纯链接清单：把 .txt 丢进目录
    即可在下次收网时逐条抓正文入库（正文补抓由 ingest_sources 自动完成）。
    """
    d = _first_existing(repo_root / input_dir, [web_name])
    entries: list[dict] = []
    if d is None:
        return entries
    for f in sorted(d.glob("*.txt")):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            print(f"[跳过链接清单] {f.name}：{exc}")
            continue
        for line in lines:
            url = line.strip()
            if not url or url.startswith("#"):
                continue
            if not url.lower().startswith(("http://", "https://")):
                continue
            entries.append({"kind": "web", "target": url})
    return entries


def discover_inputs(repo_root: Path, cfg: dict | None = None,
                    input_dir_name: str | None = None) -> list[dict]:
    """返回 ingest_sources 清单条目；空目录自动跳过。

    cfg=None 时读 config.json；input_dir_name 用于覆盖单个输入根的输入子目录
    （config.json inputs.roots[].input_dir）。旧调用 discover_inputs(root) 行为不变。
    """
    cfg = cfg or load_input_config()
    input_dir = input_dir_name if input_dir_name is not None else cfg["input_dir"]
    names = cfg["dir_names"]
    entries: list[dict] = []

    for d in _find_moect_exports(repo_root, input_dir, names["wechat_export"][0]):
        entries.append({"kind": "wechat_fav", "target": str(d)})

    if not repo_root.is_dir():
        return entries

    base = repo_root / input_dir
    for kind in ("obsidian", "report", "image", "wps"):
        d = _first_existing(base, names[kind])
        if d is None:
            continue
        if kind == "obsidian":
            # 【R274 修正】判据与入库侧对齐。
            # 原来写死 `p.suffix == ".md"`（且只扫 *.md），而入库侧
            # `source_adapters.MD_EXTS` 接受 {".md", ".markdown", ".txt"}。
            # → 手机端（尤其百度网盘同步空间）投递纯文本用 **.txt** 最方便
            #   （记事本默认），但**目录永远不会被发现** → 内容静默丢失。
            # 实测：写一个 .txt 到 00-收件箱，discover_inputs 返回空。
            # 修法：用 MD_EXTS 同一份扩展名集合，且扫全部文件。
            if any(p.is_file() and p.suffix.lower() in _MD_EXTS
                   for p in d.rglob("*")):
                entries.append({"kind": "obsidian", "target": str(d)})
        elif kind == "report":
            if _has_relevant_file(d, REPORT_EXTS):
                entries.append({"kind": "report", "target": str(d)})
        elif kind == "image":
            if _has_relevant_file(d, IMAGE_EXTS):
                entries.append({"kind": "image", "target": str(d)})
        elif kind == "wps":
            if _has_relevant_file(d, WPS_DIR_EXTS):
                entries.append({"kind": "wps", "target": str(d)})

    entries.extend(_find_web_links(repo_root, input_dir, names["web"][0]))
    return entries


def main() -> int:
    ap = argparse.ArgumentParser(description="一键收网：扫描输入源并入库（默认 dry-run）")
    ap.add_argument("--repo-root", default=None,
                    help="单个输入根（显式传入时覆盖 config.json inputs.roots）")
    ap.add_argument("--config", default=str(CONFIG_PATH), help="配置文件路径")
    ap.add_argument("--db", default=str(ROOT / "config" / "state" / "catalog.sqlite3"))
    ap.add_argument("--note-dir", default=str(ROOT / "generic-kb"))
    ap.add_argument("--apply", action="store_true", help="真正入库（默认只 dry-run 预览）")
    ap.add_argument("--no-enrich", action="store_true", help="跳过公众号正文自动补抓")
    # 【R272 加】清单输出路径可指定。
    # 【为什么】原来 manifest 路径**硬编码**为生产目录，测试用 --repo-root
    # 隔离了输入根却没隔离清单输出 → 测试把 pytest 临时目录的路径
    # 写进了生产的 config/state/collect-manifest-latest.json。
    # 实测后果：那份 manifest 里留着 `...\pytest-of-Colorful\pytest-734\...`
    # 这样的假输入源，后来被别的流程读到 → 误判「有输入源待收网」。
    # 修法：给测试一个隔离路径，生产默认行为不变。
    ap.add_argument("--manifest", default=None,
                    help="清单输出路径（默认 config/state/collect-manifest-latest.json）")
    args = ap.parse_args()

    cfg = load_input_config(Path(args.config))
    if args.repo_root:
        roots = [{"path": args.repo_root, "input_dir": cfg["input_dir"]}]
    else:
        roots = cfg["roots"]

    entries: list[dict] = []
    seen: set[tuple[str, str]] = set()
    valid_roots = 0
    for root_cfg in roots:
        repo = Path(root_cfg.get("path", ""))
        if not repo.is_dir():
            print(f"[跳过] 输入根不存在：{repo}")
            continue
        valid_roots += 1
        for entry in discover_inputs(repo, cfg, root_cfg.get("input_dir")):
            key = (entry["kind"], entry["target"])
            if key not in seen:
                seen.add(key)
                entries.append(entry)
    if roots and not valid_roots:
        print(f"[停止] 所有输入根均不存在：{[r.get('path') for r in roots]}")
        return 2

    if not entries:
        print("[完成] 未发现任何新输入源")
        return 0

    print(f"发现 {len(entries)} 个输入源：")
    for e in entries:
        print(f"  [{e['kind']:>10}] {e['target']}")

    manifest_path = (Path(args.manifest) if args.manifest
                     else ROOT / "config" / "state" / "collect-manifest-latest.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"清单已写：{manifest_path}")

    mode = "正式入库" if args.apply else "dry-run 预览"
    print(f"--- 调用 ingest_sources（{mode}）---")
    cmd = [sys.executable, str(ROOT / "scripts" / "ingest_sources.py"),
           str(manifest_path), "--db", args.db, "--note-dir", args.note_dir]
    if not args.apply:
        cmd.append("--dry-run")
    if args.no_enrich:
        cmd.append("--no-enrich")
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
