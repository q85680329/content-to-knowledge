"""P4：端到端实跑 scripts/audit/ 下 15 个脚本（顶层直接执行 SQL 的一次性工具）。

【安全边界】
1. **先静态审计**（_p4_audit_readonly.py）：12 个判定为只读/只写 output 报告，
   3 个含写库逻辑但脚本自带 `apply = "--apply" in sys.argv` → **默认 dry-run**，
   本次全部**不加 --apply**。
2. **跑前跑后库指纹对账**（_p4_fingerprint.py）：5 张表的行数 + 内容 sha256
   + integrity_check 全部比对 → 证明「实跑没改库」。

【为什么这批脚本以前一直绿灯地躺着】
台账 §6.29 F 记「无单测」，R270 补了 26 例单测（判据层），
但**脚本整体从未在生产库上真跑过一次**——单测只保证判据函数行为符合预期，
不保证 import 不炸、SQL 不错、输出可读。

【产出】
output/audit-run-20261220.md —— 每个脚本的 rc、耗时、输出尾部、报错摘要。
"""
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(r"D:\douyin-knowledge")
AUDIT = ROOT / "scripts" / "audit"
REPORT = ROOT / "output" / "audit-run-20261220.md"

# 解释器选择：**逐脚本**决定，而不是一刀切。
# 实测：`ab_asr_params.py` 要 import faster_whisper（只有子项目 venv 有，
# 系统 Python / anaconda 都没有）→ 用它跑会 ModuleNotFoundError。
# 其余脚本纯 stdlib + 项目模块，用当前解释器即可。
VENV_PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
NEEDS_VENV = {"ab_asr_params.py"}

# 顺序：先跑纯只读的，再跑带写逻辑的 dry-run（万一有意外写库，
# 越晚发现改动越小）
SCRIPTS = [
    "audit_bgm_and_fake_numbers.py",
    "audit_fake_versions.py",
    "audit_meta_descriptions.py",
    "audit_summary_defects.py",
    "audit_summary_grounding.py",
    "final_check_2115.py",
    "probe_mismatch.py",
    "reconcile_after_fix.py",
    "scan_fab_tokens.py",
    "scan_lyric_evidence.py",
    "ab_asr_params.py",
    "backup_summary_defects.py",
    "export_summary_defect_list.py",
    "fix_fab_tokens_q74.py",      # 带写逻辑 → 默认 dry-run
    "human_review_6suspects.py",  # 带写逻辑 → 默认 dry-run
]


def main() -> int:
    lines = [
        "# 审计脚本端到端实跑报告（R272 · P4）",
        "",
        f"> 时间：{datetime.now().isoformat(timespec='seconds')}",
        f"> 范围：`scripts/audit/` 下 {len(SCRIPTS)} 个脚本",
        "> 方式：逐个执行，**一律不加 `--apply`**（带写逻辑的两个脚本默认 dry-run）；"
        "`ab_asr_params.py` 用子项目 venv（它要 import faster_whisper）",
        "> 安全证明：跑前跑后库指纹对账（5 张表行数 + 内容 sha256 + integrity）",
        "",
        "| # | 脚本 | rc | 耗时 | 结果 |",
        "|---|---|---:|---:|---|",
    ]
    detail = []
    n_ok = n_fail = 0
    for i, name in enumerate(SCRIPTS, 1):
        path = AUDIT / name
        py = str(VENV_PY) if (name in NEEDS_VENV and VENV_PY.is_file()) \
            else sys.executable
        t0 = time.time()
        try:
            r = subprocess.run([py, str(path)], capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=1800, cwd=str(ROOT))
            rc, out, err = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            rc, out, err = -1, "", "TIMEOUT (>1800s)"
        except Exception as exc:
            rc, out, err = -2, "", f"{type(exc).__name__}: {exc}"
        dt = time.time() - t0
        ok = rc == 0
        n_ok += ok
        n_fail += (not ok)
        verdict = "✅ 通过" if ok else ("⚠️ 非零退出" if rc > 0 else "❌ 异常")
        lines.append(f"| {i} | `{name}` | {rc} | {dt:.1f}s | {verdict} |")
        tail = (out or err or "").strip().splitlines()
        detail.append(f"### {i}. `{name}` — rc={rc}，{dt:.1f}s\n")
        detail.append("```")
        detail.extend(tail[-14:] if tail else ["(无输出)"])
        detail.append("```\n")

    lines += [
        "",
        f"**合计：{n_ok} 通过 / {n_fail} 失败 / 共 {len(SCRIPTS)} 个**",
        "",
        "## 各脚本输出尾部",
        "",
    ]
    lines.extend(detail)
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:6 + len(SCRIPTS) + 2]))
    print(f"\n报告已写: {REPORT}")
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
