"""汉化 Style Settings 插件 UI 与当前主题/插件的 @settings 选项（R296）。

只替换 @settings 注释内的 name/title/description 与 main.js 的可见界面字符串，
不改 id / type / default / CSS 规则 / JS 逻辑；全量替换前先备份，支持一键回滚。

用法：
    python scripts/zh_style_settings.py --check   # 只核对映射覆盖，不改文件
    python scripts/zh_style_settings.py --apply   # 执行汉化（幂等）
    python scripts/zh_style_settings.py --revert  # 从 obsidian-zh-pre 备份还原
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "data"))
from style_settings_zh import DESC_ZH, NAME_ZH, TITLE_ZH, UI_TEMPLATE_ZH, UI_ZH  # noqa: E402

BACKUP = ROOT / "config" / "state" / "backups" / "obsidian-zh-pre"
SETTINGS_BLOCK = re.compile(r"(/\*!?\s*@settings[\r\n]+?)([\s\S]+?)(\*/)")


def vault_root() -> pathlib.Path:
    """单一口径：vault 根只取 config.json -> inputs.vault，读不到即报错。"""
    cfg = ROOT / "config" / "config.json"
    if not cfg.is_file():
        raise RuntimeError(f"缺少 {cfg}")
    raw = json.loads(cfg.read_text(encoding="utf-8")).get("inputs", {}).get("vault")
    if not raw:
        raise RuntimeError("config.json -> inputs.vault 未配置")
    p = pathlib.Path(raw)
    if not p.is_dir():
        raise RuntimeError(f"vault 不存在：{p}")
    return p


def targets(vault: pathlib.Path) -> dict[str, pathlib.Path]:
    return {
        "main_js": vault / ".obsidian" / "plugins" / "obsidian-style-settings" / "main.js",
        "cupertino": vault / ".obsidian" / "themes" / "Cupertino" / "theme.css",
        "nav": vault / ".obsidian" / "plugins" / "notebook-navigator" / "styles.css",
    }


def coverage(paths: dict[str, pathlib.Path]) -> dict:
    """检查每个 @settings 里的 name/title/description 是否都有中文映射。"""
    report = {}
    for key in ("cupertino", "nav"):
        p = paths[key]
        if not p.is_file():
            report[key] = {"error": f"缺失 {p}"}
            continue
        body = "\n".join(m.group(2) for m in SETTINGS_BLOCK.finditer(
            p.read_text(encoding="utf-8")))
        missing = {"name": [], "title": [], "description": []}
        total = {"name": 0, "title": 0, "description": 0}
        for field, mapping in (("name", NAME_ZH), ("title", TITLE_ZH),
                               ("description", DESC_ZH)):
            for raw in re.findall(rf"^\s*{field}:\s*(.+?)\s*$", body, re.M):
                total[field] += 1
                if raw not in mapping and raw not in mapping.values():
                    missing[field].append(raw)
        report[key] = {"total": total, "missing": missing}
    return report


def zh_css(text: str) -> tuple[str, dict]:
    stats = {"name": 0, "title": 0, "description": 0, "unmapped": []}
    mapping = {"name": NAME_ZH, "title": TITLE_ZH, "description": DESC_ZH}

    def fix_block(m: re.Match) -> str:
        lines = m.group(2).splitlines(keepends=True)
        for i, line in enumerate(lines):
            fm = re.match(r"^(\s*(name|title|description):\s*)(.+?)(\s*)$", line.rstrip("\r\n"))
            if not fm:
                continue
            prefix, field, raw, tail = fm.groups()
            zh = mapping[field].get(raw)
            if zh:
                eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                lines[i] = f"{prefix}{zh}{tail}{eol}"
                stats[field] += 1
            elif raw not in mapping[field].values() and raw not in mapping[field]:
                stats["unmapped"].append(f"{field}: {raw}")
        return m.group(1) + "".join(lines) + m.group(3)

    return SETTINGS_BLOCK.sub(fix_block, text), stats


def zh_js(text: str) -> tuple[str, dict]:
    stats = {"replaced": 0, "unmapped": []}
    out = text
    for eng, zh in sorted(UI_ZH.items(), key=lambda kv: -len(kv[0])):
        literal = json.dumps(eng, ensure_ascii=False)
        cnt = out.count(literal)
        if cnt:
            out = out.replace(literal, json.dumps(zh, ensure_ascii=False))
            stats["replaced"] += cnt
        elif json.dumps(zh, ensure_ascii=False) not in out:
            stats["unmapped"].append(eng)
    for eng, zh in UI_TEMPLATE_ZH.items():
        literal = f"`{eng}${{"
        cnt = out.count(literal)
        if cnt:
            out = out.replace(literal, f"`{zh}${{")
            stats["replaced"] += cnt
        elif f"`{zh}${{" not in out:
            stats["unmapped"].append(eng)
    return out, stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if sum((args.apply, args.revert, args.check)) != 1:
        ap.error("必须且只能选 --check / --apply / --revert")

    vault = vault_root()
    paths = targets(vault)

    if args.revert:
        missing = [str(p) for p in paths.values() if not p.is_file()]
        if missing:
            print("目标文件缺失，无法回滚：", missing)
            return 1
        for key, p in paths.items():
            src = BACKUP / p.name
            if not src.is_file():
                print(f"备份缺失：{src}")
                return 1
            p.write_bytes(src.read_bytes())
            print(f"已还原 {key} <- {src.name}")
        return 0

    rep = coverage(paths)
    for key, data in rep.items():
        if "error" in data:
            print(f"[FAIL] {key}: {data['error']}")
            return 1
        miss = {k: v for k, v in data["missing"].items() if v}
        print(f"[CHECK] {key}: {data['total']}｜未映射 {sum(len(v) for v in miss.values())}")
        for field, rows in miss.items():
            for r in rows:
                print(f"  - {field}: {r}")
        if miss:
            return 1
    if args.check:
        return 0

    for key, p in paths.items():
        src = BACKUP / p.name
        if not src.is_file():
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(p.read_bytes())
            print(f"已备份 {key} -> {src.name}")
        old = p.read_text(encoding="utf-8")
        new, stats = zh_js(old) if key == "main_js" else zh_css(old)
        if new != old:
            p.write_text(new, encoding="utf-8")
        print(f"[APPLY] {key}: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
