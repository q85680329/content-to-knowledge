"""P4 前置：静态审计 scripts/audit/ 下 15 个脚本是否**只读**。

【为什么必须先审】
台账记这些脚本是「顶层直接执行 SQL 的一次性审计工具」——import 就跑。
如果在生产库上跑出写操作，审计本身就变成了数据变更。
所以：**先静态判定写操作，再决定怎么跑**。

【怎么判】
不能裸词匹配（注释/docstring 里出现 delete/insert 会误伤）。
用 **AST** 判定：
  · 写操作：execute 的 SQL 以 INSERT/UPDATE/DELETE/CREATE/DROP/ALTER/
    REPLACE/PRAGMA(写)/VACUUM/BEGIN 开头，或含 commit/rollback；
  · 同时查是否调用了 store 的写函数（save_* / mark_* / set_* / upsert 等）；
  · 连接方式：是否连**生产库**（config/state/catalog.sqlite3）。
输出三档：只读可跑 / 需确认 / 明确写库。
"""
import ast
import re
from pathlib import Path

ROOT = Path(r"D:\douyin-knowledge")
AUDIT_DIR = ROOT / "scripts" / "audit"

WRITE_SQL = re.compile(
    r"^\s*(?:insert|update|delete|create|drop|alter|replace|truncate|"
    r"vacuum|begin|commit|rollback|attach|detach)\b", re.I)

WRITE_FUNC = re.compile(
    r"^(?:save_|mark_|set_|upsert|insert_|update_|delete_|remove_|"
    r"write_|apply_|commit|execute_write)", re.I)


def sql_literals(tree: ast.AST) -> list[str]:
    """取所有字符串常量里疑似 SQL 的部分（用于判定 execute 的第一参数）。"""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value.strip()
            if re.match(r"^\s*(?:select|with|pragma|insert|update|delete|"
                        r"create|drop|alter|replace|vacuum|begin)\b", v, re.I):
                out.append(v)
    return out


def main() -> int:
    files = sorted(p for p in AUDIT_DIR.glob("*.py") if not p.name.startswith("_"))
    print(f"scripts/audit/ 下 {len(files)} 个脚本\n")
    rows = []
    for p in files:
        src = p.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            rows.append((p.name, "解析失败", str(exc)))
            continue
        write_hits = []
        # 1) SQL 字符串里的写操作
        for s in sql_literals(tree):
            if WRITE_SQL.match(s):
                write_hits.append(("SQL写", s[:60].replace("\n", " ")))
        # 2) 调用的写函数
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                nm = (getattr(fn, "id", None) or getattr(fn, "attr", None) or "")
                if nm and WRITE_FUNC.match(nm):
                    write_hits.append(("调用写函数", f"{nm}()"))
        # 3) commit/rollback
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in (
                    "commit", "rollback"):
                write_hits.append(("事务", f".{node.attr}()"))
        # 4) 连的是不是生产库
        prod = "catalog.sqlite3" in src
        rows.append((p.name, "只读" if not write_hits else "有写操作",
                     write_hits, prod))

    n_read = 0
    for name, verdict, detail, prod in rows:
        if verdict == "解析失败":
            print(f"  [!] {name}: {detail}")
            continue
        if verdict == "只读":
            n_read += 1
            print(f"  ✓ {name:44} 只读｜生产库={'是' if prod else '否'}")
        else:
            print(f"  [!] {name:44} {verdict}｜生产库={'是' if prod else '否'}")
            for kind, txt in detail[:4]:
                print(f"        - {kind}: {txt}")
    print(f"\n结论：{n_read}/{len(rows)} 个静态判定只读")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
