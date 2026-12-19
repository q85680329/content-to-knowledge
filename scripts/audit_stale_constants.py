"""过期口径残留扫描（只读，跨文件正确口径 + 可靠实现）。

R264（2026-12-19）引入：查出 core/forms.py 的 SPEECH_BUCKETS/OCR_BUCKETS、
core/hallucination.py 的 DRIFT_PREFIX、scripts/build_kb.py 的 MAX_IMAGE_LINKS /
FOLDER_TOTAL 四处「同一事实两处表述」或「过期死常量」。

用法：python scripts/audit_stale_constants.py（只读，不写库）

实现要点（两次踩坑后的正解）：
  ① 死常量判定必须是**跨文件**的：只在本文件出现 ≠ 死常量（可能被别人 import）。
  ② 收集引用时不能「把 token 拼成一行再 ast.parse」——那会破坏缩进导致
     SyntaxError，整个文件被跳过（实测注入探针后扫描器报 count=0，
     是扫描器坏了而不是没有死常量）。
     正解：直接用 AST 提取 Name / Attribute 的 id，不重建源码。

只报候选，不下结论（禁错清单铁律 0.6）。
"""
import ast
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path('.')
SKIP = {'archive', '.venv', '__pycache__', '.git', 'output', 'node_modules'}

FILES = []
for sub in ("core", "scripts", "tests", "douyin-favorites-to-knowledge/src"):
    base = ROOT / sub
    if not base.exists():
        continue
    for p in base.rglob("*.py"):
        if any(s in p.parts for s in SKIP):
            continue
        FILES.append(p)

# ── 收集所有被「引用」的标识符（AST 级，不重建源码）──────────
# 说明：定义处的 Name 也会被 ast.walk 收集到，所以后面用「出现次数」判定时
# 要减去定义本身。做法：先收集定义位置，再收集所有 Name/Attribute，
# 引用数 = 总出现数 - 定义数。
referenced = defaultdict(set)   # name -> set of (file, lineno) 出现处
defined_at = defaultdict(list)  # name -> [(file, lineno)]

for p in FILES:
    try:
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        continue
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            referenced[node.id].add((str(p), node.lineno))
        elif isinstance(node, ast.Attribute):
            referenced[node.attr].add((str(p), node.lineno))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # 字符串里出现的常量名也算引用（如 getattr / 配置读取）
            for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", node.value):
                referenced[tok].add((str(p), node.lineno))
    # 模块级定义
    for node in tree.body:
        names = []
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.append(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        for nm in names:
            defined_at[nm].append((str(p), node.lineno))

print(f"scan files: {len(FILES)}")
print("")

# ── ① 跨文件死常量 ─────────────────────────────────────────
print("=== 1. module-level constants with ZERO usage outside their own definition ===")
dead = []
for nm, defs in defined_at.items():
    if nm.startswith("_"):
        continue
    defset = set(defs)
    uses = {loc for loc in referenced.get(nm, set()) if loc not in defset}
    # 同名不同文件 → 是同名不同物，不算死
    other_def_files = {f for f, _ in defs}
    if len(other_def_files) > 1:
        continue
    if not uses:
        dead.append((defs[0][0], nm, defs[0][1]))
print(f"count: {len(dead)}")
for path, nm, ln in sorted(dead, key=lambda x: (x[0], x[2])):
    print(f"  {nm:34} {path}:{ln}")
print("")

# ── ② 同名常量的多值分叉（跨文件）───────────────────────────
print("=== 2. same-name constants with different values across files ===")
by_name = defaultdict(list)
for p in FILES:
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        continue
    for node in tree.body:
        names = []
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.append(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        for nm in names:
            if nm.startswith("_"):
                continue
            try:
                val = ast.unparse(node.value)
            except Exception:
                continue
            if len(val) > 40:
                continue
            by_name[nm].append((str(p), val))
split = {k: v for k, v in by_name.items()
         if len({x[1] for x in v}) > 1 and len(v) > 1}
print(f"count: {len(split)}")
for nm, vals in sorted(split.items(), key=lambda x: -len(x[1]))[:16]:
    uniq = sorted({v for _, v in vals})
    print(f"  {nm}: {len(vals)} 处 / {len(uniq)} 个值 → {uniq[:4]}")
    for path, val in vals[:4]:
        print(f"      {val:24} {path}")
print("")
