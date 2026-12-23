"""汉化确认无内置中文的 3 个 Obsidian 插件设置面板文案（R296）。

只替换配置/显示用字符串字面量，不动枚举值、命令 ID、配置键与任何逻辑；
全量替换前备份，支持 --check / --apply / --revert。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "data"))
from ingot_ui_zh import INGOT_UI_ZH  # noqa: E402
from plugin_manifest_zh import PLUGIN_MANIFEST_ZH  # noqa: E402
from plugin_residual_zh import RESIDUAL_UI_ZH  # noqa: E402
from plugins_ui_zh import PLUGIN_UI_ZH, PROTECT  # noqa: E402
from pretty_properties_zh import PP_ZH  # noqa: E402

VAULT = pathlib.Path(json.loads((ROOT / "config" / "config.json").read_text(
    encoding="utf-8"))["inputs"]["vault"])
PLUGINS = VAULT / ".obsidian" / "plugins"
BACKUP = ROOT / "config" / "state" / "backups" / "obsidian-plugins-zh-pre"
MANIFEST_BACKUP = BACKUP / "manifests"

# 补齐官方无中文包 / 中文包缺项的插件（不改英文原文，只追加 zh 语言字典或替换显示 label）
PP_MARK = "var $i={en:Rh,ru:xh}"
CSS_LABEL_ZH = {
    "None": "无",
    "Underline": "下划线",
    "Dotted underline": "点状下划线",
}


def apply_map(text: str, mapping: dict[str, str]) -> tuple[str, dict]:
    out = text
    stats = {"replaced": 0, "missed": []}
    for eng, zh in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        if eng in PROTECT:
            continue
        n = 0
        for q in ("'", '"'):
            lit = q + eng + q
            c = out.count(lit)
            if c:
                out = out.replace(lit, q + zh + q)
                n += c
        if n:
            stats["replaced"] += n
        else:
            # 已汉化则视为幂等，不报缺失
            if zh not in out:
                stats["missed"].append(eng)
    return out, stats


def inject_pp_zh(text: str) -> tuple[str, str]:
    """为 Pretty Properties 追加 zh 语言字典，并注册到 $i（保持 en/ru 原文不动）。"""
    if "zh:KB_ZH_PP" in text:
        return text, "已注入（幂等）"
    if PP_MARK not in text:
        return text, "FAIL: 未找到 $i 注册点"
    zh_js = json.dumps(PP_ZH, ensure_ascii=False, separators=(",", ":"))
    out = text.replace(PP_MARK, f"var KB_ZH_PP={zh_js};\nvar $i={{en:Rh,ru:xh,zh:KB_ZH_PP}}", 1)
    return out, f"已注入 zh 字典 {len(PP_ZH)} 键"


def replace_css_labels(text: str) -> tuple[str, int]:
    """只替换 @settings 块中的下拉选项 label，不动 value/class 名。"""
    n = 0
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        m = re.match(r"^(\s*label:\s*)(.+?)(\s*)$", line)
        if not m:
            continue
        raw = m.group(2).strip()
        if raw in CSS_LABEL_ZH:
            lines[idx] = f"{m.group(1)}{CSS_LABEL_ZH[raw]}{m.group(3)}"
            n += 1
    return "".join(lines), n


INGOT_API = re.compile(
    r"(\.(?:setName|setDesc|setHeading|setPlaceholder|setButtonText|setTooltip|setTitle|addOption|setEmptyStateText)\(\s*)([\"'])"
    r"([A-Za-z][^\"']{1,160}?)(\2)"
)


def apply_ingot_ui(text: str, mapping: dict[str, str]) -> tuple[str, int, int]:
    """仅替换 Obsidian UI API 参数内的英文文案，绝不触碰 providerId / 枚举值。"""
    replaced = 0

    def _sub(m: re.Match) -> str:
        nonlocal replaced
        eng = m.group(3)
        zh = mapping.get(eng)
        if zh is None:
            return m.group(0)
        replaced += 1
        return f"{m.group(1)}{m.group(2)}{zh}{m.group(4)}"

    return INGOT_API.sub(_sub, text), replaced, len(mapping)


# 侧边栏图标 tooltip / 图片库标题等代码内硬编码英文（R308）
RIBBON_LABEL_ZH = {
    "pretty-properties-main.js": (
        PLUGINS / "pretty-properties" / "main.js",
        (('setTooltip("Move up")', 'setTooltip("上移")'),
         ('setTooltip("Move down")', 'setTooltip("下移")')),
    ),
    "gogoga-image-main.js": (
        PLUGINS / "gogoga-image" / "main.js",
        (('libraryTitle: "Image library"', 'libraryTitle: "图片库"'),),
    ),
    "notebook-navigator-main.js": (
        PLUGINS / "notebook-navigator" / "main.js",
        (('ribbonTooltip:"Notebook Navigator"', 'ribbonTooltip:"笔记本导航器"'),),
    ),
}


def apply_manifest(pid: str, mapping: dict, apply: bool) -> tuple[bool, bool]:
    """汉化单个插件 manifest.json 的 name / description；返回 (文件存在, 是否有改动)。"""
    p = PLUGINS / pid / "manifest.json"
    if not p.is_file():
        return False, False
    data = json.loads(p.read_text(encoding="utf-8"))
    old_name, old_desc = data.get("name", ""), data.get("description", "")
    new_name = mapping.get("name", old_name)
    new_desc = mapping.get("description", old_desc)
    if new_name == old_name and new_desc == old_desc:
        return True, False
    if apply:
        MANIFEST_BACKUP.mkdir(parents=True, exist_ok=True)
        src = MANIFEST_BACKUP / f"{pid}-manifest.json"
        if not src.is_file():
            src.write_bytes(p.read_bytes())
        data["name"], data["description"] = new_name, new_desc
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True, True


def apply_ribbon_labels(name: str, dst: pathlib.Path, pairs: tuple, apply: bool) -> int:
    """定点替换代码内英文界面文案，不动任何枚举值/配置键。"""
    if not dst.is_file():
        return 0
    old = dst.read_text(encoding="utf-8")
    new = old
    n = 0
    for eng, zh in pairs:
        c = new.count(eng)
        if c:
            new = new.replace(eng, zh)
            n += c
    if apply and new != old:
        src = BACKUP / name
        if not src.is_file():
            src.write_bytes(dst.read_bytes())
        dst.write_text(new, encoding="utf-8")
    return n


def apply_residual(pid: str, mapping: dict, apply: bool) -> tuple[bool, int]:
    """R309：定点汉化残留英文 UI 文案（tooltip / 命令名 / 视图标题），复用同一原始备份。"""
    p = PLUGINS / pid / "main.js"
    if not p.is_file():
        return False, 0
    old = p.read_text(encoding="utf-8")
    new = old
    n = 0
    for eng, zh in mapping.items():
        c = new.count(eng)
        if c:
            new = new.replace(eng, zh)
            n += c
    if apply and new != old:
        src = BACKUP / f"{pid}-main.js"
        if not src.is_file():
            src.write_bytes(p.read_bytes())
        p.write_text(new, encoding="utf-8")
    return True, n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--revert", action="store_true")
    args = ap.parse_args()
    if sum((args.apply, args.check, args.revert)) != 1:
        ap.error("必须且只能选 --check / --apply / --revert")

    extra = {
        "pretty-properties-main.js": PLUGINS / "pretty-properties" / "main.js",
        "notebook-navigator-styles.css": VAULT / ".obsidian" / "plugins" / "notebook-navigator" / "styles.css",
        "ingot-main.js": PLUGINS / "ingot" / "main.js",
        "gogoga-image-main.js": RIBBON_LABEL_ZH["gogoga-image-main.js"][0],
        "notebook-navigator-main.js": RIBBON_LABEL_ZH["notebook-navigator-main.js"][0],
    }
    if args.revert:
        for pid in list(PLUGIN_UI_ZH) + [p for p in RESIDUAL_UI_ZH if p not in PLUGIN_UI_ZH]:
            src = BACKUP / (pid + "-main.js")
            dst = PLUGINS / pid / "main.js"
            if not src.is_file():
                print(f"备份缺失：{src}")
                return 1
            dst.write_bytes(src.read_bytes())
            print(f"已还原 {pid}")
        for name, dst in extra.items():
            src = BACKUP / name
            if not src.is_file():
                print(f"备份缺失：{src}")
                return 1
            dst.write_bytes(src.read_bytes())
            print(f"已还原 {name}")
        for pid in PLUGIN_MANIFEST_ZH:
            src = MANIFEST_BACKUP / f"{pid}-manifest.json"
            dst = PLUGINS / pid / "manifest.json"
            if src.is_file():
                dst.write_bytes(src.read_bytes())
                print(f"已还原 {pid} manifest")
            else:
                print(f"未备份 manifest（跳过）：{pid}")
        return 0

    for pid, mapping in PLUGIN_UI_ZH.items():
        p = PLUGINS / pid / "main.js"
        if not p.is_file():
            print(f"[FAIL] 缺失 {p}")
            return 1
        old = p.read_text(encoding="utf-8")
        new, stats = apply_map(old, mapping)
        print(f"[{'APPLY' if args.apply else 'CHECK'}] {pid:24s} 映射 {len(mapping):3d}"
              f"｜命中 {stats['replaced']:3d}｜未命中 {len(stats['missed'])}")
        for m in stats["missed"]:
            print(f"    - {m}")
        if args.apply:
            src = BACKUP / (pid + "-main.js")
            if not src.is_file():
                src.write_bytes(p.read_bytes())
            if new != old:
                p.write_text(new, encoding="utf-8")

    # Pretty Properties：注入 zh 语言字典（282 键）
    p = extra["pretty-properties-main.js"]
    old = p.read_text(encoding="utf-8")
    new, msg = inject_pp_zh(old)
    print(f"[{'APPLY' if args.apply else 'CHECK'}] pretty-properties 中文包：{msg}")
    if args.apply and new != old:
        src = BACKUP / "pretty-properties-main.js"
        if not src.is_file():
            src.write_bytes(p.read_bytes())
        p.write_text(new, encoding="utf-8")

    # Notebook Navigator：@settings 下拉选项 label 汉化
    p = extra["notebook-navigator-styles.css"]
    old = p.read_text(encoding="utf-8")
    new, n = replace_css_labels(old)
    print(f"[{'APPLY' if args.apply else 'CHECK'}] notebook-navigator CSS 选项：命中 {n}")
    if args.apply and new != old:
        src = BACKUP / "notebook-navigator-styles.css"
        if not src.is_file():
            src.write_bytes(p.read_bytes())
        p.write_text(new, encoding="utf-8")

    # Ingot：只替换 UI API 参数内的文案，避开 providerId / 条件格式枚举值
    p = extra["ingot-main.js"]
    old = p.read_text(encoding="utf-8")
    new, n, total = apply_ingot_ui(old, INGOT_UI_ZH)
    print(f"[{'APPLY' if args.apply else 'CHECK'}] ingot UI API 文案：映射 {total}｜命中 {n}")
    if args.apply and new != old:
        src = BACKUP / "ingot-main.js"
        if not src.is_file():
            src.write_bytes(p.read_bytes())
        p.write_text(new, encoding="utf-8")

    # R308：插件列表 name / description 全量汉化 + 侧边栏图标 tooltip
    changed_manifests = 0
    for pid, mapping in PLUGIN_MANIFEST_ZH.items():
        ok, changed = apply_manifest(pid, mapping, args.apply)
        if not ok:
            print(f"[FAIL] 缺失 manifest：{pid}")
            return 1
        if changed:
            changed_manifests += 1
    print(f"[{'APPLY' if args.apply else 'CHECK'}] 插件列表 manifest：映射 {len(PLUGIN_MANIFEST_ZH)}"
          f"｜待汉化/有改动 {changed_manifests}")

    total_ribbon = 0
    for name, (dst, pairs) in RIBBON_LABEL_ZH.items():
        n = apply_ribbon_labels(name, dst, pairs, args.apply)
        total_ribbon += n
        print(f"[{'APPLY' if args.apply else 'CHECK'}] 图标提示语 {name}：命中 {n}")

    total_res = 0
    for pid, mapping in RESIDUAL_UI_ZH.items():
        ok, n = apply_residual(pid, mapping, args.apply)
        if not ok:
            print(f"[FAIL] 缺失 {pid}/main.js")
            return 1
        total_res += n
        print(f"[{'APPLY' if args.apply else 'CHECK'}] 残留英文 {pid:26s} 映射 {len(mapping):2d}｜命中 {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
