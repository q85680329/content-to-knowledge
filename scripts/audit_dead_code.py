#!/usr/bin/env python3
"""零调用死代码扫描器（AST 级，只读）。

用途：找出项目里"定义了但没有任何调用方"的函数/类/常量级资产。

关键设计（来自禁错清单 §7.10 第 1 条）：
- **不重建源码**。剥注释用 tokenize 定位，直接用 AST 提取 Name/Attribute 的 id。
  早期版本把 token 拼成一行再 ast.parse，破坏缩进 -> SyntaxError -> 整个文件被跳过，
  扫描器"坏了"却报"项目很干净"。
- **失败要响**。任何文件解析异常都必须记入 errors 并在结尾报出，
  不允许静默跳过（静默跳过 = 假绿）。
- 扫描器自身必须能被负向验证（见 --self-test：注入探针常量，确认能报出来）。

用法：
    python scripts/audit_dead_code.py
    python scripts/audit_dead_code.py --self-test    # 负向验证
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 扫描范围
SCAN_DIRS = ["core", "scripts", "adapters", "tests", "douyin-favorites-to-knowledge"]

# 明确排除的目录名片段（虚拟环境/依赖包不是项目资产）。
# R264b 教训：扫描范围写错会把 5000+ 个第三方文件的零调用函数当成"项目死代码"。
EXCLUDE_DIR_PARTS = {
    ".venv", "venv", "site-packages", "__pycache__", "node_modules",
    ".git", "archive", "backups", "output", "config",
}

# pytest 约定：测试函数天然零调用（由 pytest 收集器调用），不算死代码
TEST_FUNC_PREFIX = "test_"

# 框架覆写方法：由解释器/框架按名字约定调用，AST 里必然零显式调用。
# 误判这些是"死代码"会把扫描器变成噪声源（R266 第一版就踩了）。
FRAMEWORK_OVERRIDES = {
    # http.server.BaseHTTPRequestHandler
    "do_GET", "do_POST", "do_HEAD", "do_PUT", "do_DELETE", "do_OPTIONS",
    "do_PATCH", "log_message", "handle_one_request",
    # html.parser.HTMLParser
    "handle_starttag", "handle_endtag", "handle_data", "handle_startendtag",
    "handle_entityref", "handle_charref", "handle_comment", "handle_decl",
    "handle_pi", "unknown_decl",
    # unittest.TestCase
    "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule",
    "tearDownModule", "runTest",
    # ast.NodeVisitor（ast 扫描器自身）
    "visit", "generic_visit",
    # contextlib / 描述符
    "__enter__", "__exit__", "__iter__", "__next__", "__len__", "__call__",
    "__getattr__", "__setattr__", "__delattr__", "__getattribute__",
}

ENTRYPOINT_NAMES = {"main", "__main__"}


def _iter_py_files(root: Path):
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            if set(p.parts) & EXCLUDE_DIR_PARTS:
                continue
            yield p


class Collector(ast.NodeVisitor):
    """收集定义点与使用点。"""

    def __init__(self, path: Path):
        self.path = path
        self.defs: list[tuple[str, str, int, str]] = []   # (kind, name, lineno, qualname)
        self.uses: set[str] = set()
        self.is_test = False
        self.module_docstring: str | None = None

    def visit_FunctionDef(self, node: ast.FunctionDef):  # noqa: N802
        self._record("func", node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):  # noqa: N802
        self._record("func", node)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef):  # noqa: N802
        self._record("class", node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name):  # noqa: N802
        # 只把"读取"算作使用点。赋值目标（ctx=Store）是自己定义自己，
        # 若算进去则每个常量都会被自己"用"掉 → 常量零引用永远检不出。
        if isinstance(node.ctx, ast.Load):
            self.uses.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):  # noqa: N802
        self.uses.add(node.attr)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import):  # noqa: N802
        for a in node.names:
            self.uses.add((a.asname or a.name).split(".")[0])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):  # noqa: N802
        for a in node.names:
            if a.name == "*":
                continue
            self.uses.add(a.asname or a.name)
        self.generic_visit(node)

    def _record(self, kind: str, node):
        name = node.name
        if name.startswith("__") and name.endswith("__"):
            return
        if name in FRAMEWORK_OVERRIDES:
            return
        qual = f"{self.path.relative_to(ROOT).as_posix()}::{name}"
        self.defs.append((kind, name, node.lineno, qual))


def scan() -> tuple[list[dict], list[str], dict]:
    all_uses: set[str] = set()
    per_file_defs: dict[str, list[tuple[str, str, int, str]]] = {}
    errors: list[str] = []

    for path in _iter_py_files(ROOT):
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path.relative_to(ROOT).as_posix()}: {type(exc).__name__}: {exc}")
            continue
        c = Collector(path)
        c.visit(tree)
        all_uses |= c.uses
        per_file_defs[path.relative_to(ROOT).as_posix()] = c.defs

    # 模块级常量：只统计赋值到模块级且是大写命名的
    const_defs: list[dict] = []
    for path in _iter_py_files(ROOT):
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
        except Exception:
            continue
        for node in tree.body:
            targets = []
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        targets.append(t)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                targets.append(node.target)
            for t in targets:
                if t.id.isupper() and len(t.id) > 2 and not t.id.startswith("_"):
                    const_defs.append({
                        "name": t.id,
                        "file": path.relative_to(ROOT).as_posix(),
                        "line": t.lineno,
                    })

    zero_calls: list[dict] = []
    for rel, defs in per_file_defs.items():
        for kind, name, lineno, qual in defs:
            if name in ENTRYPOINT_NAMES:
                continue
            if name.startswith(TEST_FUNC_PREFIX) and (
                rel.startswith("tests/") or "/tests/" in rel
            ):
                continue  # pytest 收集调用，不算死代码
            if name in all_uses:
                continue
            zero_calls.append({
                "kind": kind,
                "name": name,
                "file": rel,
                "line": lineno,
                "qual": qual,
            })

    zero_consts = [c for c in const_defs if c["name"] not in all_uses]

    stats = {
        "files_scanned": sum(1 for _ in _iter_py_files(ROOT)),
        "files_with_defs": len(per_file_defs),
        "total_uses": len(all_uses),
    }
    return zero_calls, zero_consts, {"errors": errors, "stats": stats}


def _self_test() -> int:
    """负向验证：注入探针，确认扫描器能报出来。

    探针必须放在**独立文件**且**不被任何代码引用**——否则常量会因被引用
    而"看起来有使用点"，探针失效（第一版就踩了这个：常量与函数同文件、
    函数体引用了常量 → 扫描器正确，但探针无效）。
    """
    probe_dir = ROOT / "core"
    probe_func = probe_dir / "_deadcode_probe_fn_tmp.py"
    probe_const = probe_dir / "_deadcode_probe_const_tmp.py"
    for p in (probe_func, probe_const):
        if p.exists():
            p.unlink()
    probe_func.write_text(
        "def zzz_dead_probe_func():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    probe_const.write_text(
        "ZZZ_DEAD_PROBE_CONST = 1\n",
        encoding="utf-8",
    )
    try:
        zero_calls, zero_consts, info = scan()
        got_func = any(d["name"] == "zzz_dead_probe_func" for d in zero_calls)
        got_const = any(c["name"] == "ZZZ_DEAD_PROBE_CONST" for c in zero_consts)
        ok = got_func and got_const and not info["errors"]
        print(f"[self-test] 探针函数检出={got_func} 探针常量检出={got_const} "
              f"解析错误={len(info['errors'])}")
        if info["errors"]:
            for e in info["errors"]:
                print("   [error]", e)
        print("[self-test] 结果:", "PASS（扫描器有效）" if ok else "FAIL（扫描器坏了！）")
        return 0 if ok else 1
    finally:
        for p in (probe_func, probe_const):
            p.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true", help="负向验证：注入探针确认能检出")
    ap.add_argument("--json", default="", help="输出 JSON 到指定路径")
    ap.add_argument("--kind", default="", help="只显示 kind=func/class/const")
    args = ap.parse_args()

    if args.self_test:
        return _self_test()

    zero_calls, zero_consts, info = scan()

    if args.kind:
        zero_calls = [d for d in zero_calls if d["kind"] == args.kind]

    print("=" * 72)
    print("死代码扫描（AST 级，只读）")
    print("=" * 72)
    print(f"扫描文件数: {info['stats']['files_scanned']}  "
          f"含定义文件: {info['stats']['files_with_defs']}  "
          f"解析错误: {len(info['errors'])}")
    if info["errors"]:
        print("\n[!] 解析失败文件（不可静默跳过，否则结论失真）:")
        for e in info["errors"]:
            print("   ", e)

    # 分类：脚本文件级 vs 库函数级
    script_zero = [d for d in zero_calls if d["file"].startswith("scripts/")]
    lib_zero = [d for d in zero_calls if not d["file"].startswith("scripts/")]

    print(f"\n--- A. scripts/ 下零调用函数（{len(script_zero)}）---")
    for d in script_zero:
        print(f"  {d['file']}:{d['line']}  {d['kind']} {d['name']}")

    print(f"\n--- B. core/adapters/tests 下零调用函数（{len(lib_zero)}）---")
    for d in lib_zero:
        print(f"  {d['file']}:{d['line']}  {d['kind']} {d['name']}")

    print(f"\n--- C. 零引用模块级常量（{len(zero_consts)}）---")
    for c in zero_consts:
        print(f"  {c['file']}:{c['line']}  {c['name']}")

    if args.json:
        Path(args.json).write_text(json.dumps({
            "zero_calls": zero_calls,
            "zero_consts": zero_consts,
            "errors": info["errors"],
            "stats": info["stats"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON 已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
