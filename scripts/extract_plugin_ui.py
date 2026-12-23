"""只读提取 Obsidian 插件设置面板可见英文文案，供汉化映射校对。

用法：python scripts/extract_plugin_ui.py [--plugin <id>]
输出：config/state/backups/obsidian-plugins-zh-pre/ui-strings.json
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
VAULT = pathlib.Path(json.loads((ROOT / "config" / "config.json").read_text(
    encoding="utf-8"))["inputs"]["vault"])
PLUGINS = VAULT / ".obsidian" / "plugins"
OUT = ROOT / "config" / "state" / "backups" / "obsidian-plugins-zh-pre" / "ui-strings.json"

# Obsidian 设置 API 的字面量参数
API = re.compile(
    r"(?:setName|setDesc|setHeading|setPlaceholder|setButtonText|setTooltip|"
    r"setTitle|setEmptyStateText|addOption|addAction|setCta)\(\s*"
    r"([\"'`])([A-Za-z][^\"'`]{2,120}?)\1"
)
# 明显非 UI 文案的噪声
NOISE = re.compile(
    r"[\\/{}<>]|\$\{|^(?:[A-Z][a-z]+)+[A-Z]|^(?:[a-z]+[A-Z]){2,}"
    r"|^(?:true|false|null|undefined|none|auto|left|right|center|top|bottom|"
    r"default|normal|bold|italic|small|large|medium|light|dark)$"
    r"|\.(?:css|js|json|md|png|jpg|svg)$"
)


def extract(pid: str) -> list[str]:
    p = PLUGINS / pid / "main.js"
    if not p.is_file():
        return []
    text = p.read_text(encoding="utf-8", errors="ignore")
    found = set()
    for _q, s in API.findall(text):
        if NOISE.search(s):
            continue
        found.add(s)
    return sorted(found)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plugin")
    args = ap.parse_args()
    ids = json.loads((PLUGINS.parent / "community-plugins.json").read_text(encoding="utf-8"))
    if args.plugin:
        ids = [args.plugin]
    data = {}
    for pid in ids:
        items = extract(pid)
        data[pid] = items
        print(f"{pid:32s} UI 文案 {len(items):4d} 条")
    if not args.plugin:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("写出", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
