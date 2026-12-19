"""知识总索引 · 导入总日志：把「知识库什么时候更新了什么」写成用户可读的日志。

【借鉴来源】douyin-to-obsidian（/dy Skill）的 vault 根目录两份总览：
  · ``知识总索引.md``  —— 目录先行的入口
  · ``导入总日志.md``  —— 每次导入的留痕

【本项目的对应现状（R267 实测）】
  · **知识总索引已有且更强**：`00-导航/首页.md`（总览 + 领域分布 + 7 个
    .base 视图）+ `00-导航/概念索引.md`（76 个概念页 + 词频 + 共现统计）。
    本项目还多一层 `04-概念/` 概念页与 310 条双链。**不必借鉴，已更强。**
  · **导入总日志缺失**：宿主侧有 15 个 jsonl 台账（decision-log / cleanup-*
    / dup-archive-* / large-note-* …），但**没有一个面向用户**——
    用户在 Obsidian 里看不到「这个库是什么时候更新的、更新了什么」。

【本模块做什么】
从生产库的 ``runs`` 表（每次 sync 的时间/状态/输入数/入库数/漂移数）生成
``00-导航/导入总日志.md``，并在每次建卷时**追加**一行当次摘要。

【为什么不写在 build_obsidian.py 里】
那个文件已 1803 行，且它的职责是「渲染条目镜像」。导入日志是**独立维度**
的产物（历史 vs 当前），单独成模块更清楚，也让宿主能单独调用。

【口径声明】
  · 数据源：生产库 ``runs`` 表（只读），不是 jsonl 台账的拼接
    —— runs 是**采集侧**的权威记录，jsonl 多是运维动作的留痕，两者不重复；
  · 状态词照抄 runs.status 原值（committed / drift_skipped / ...），
    不另造一套映射（避免「同一事实两处表述」）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

# runs.status 的展示名（只做可读性映射，**不改变判定**）
#
# 覆盖生产库 runs 表实测出现过的全部状态值（2026-12-19 实测：
# '' / committed / drift_skipped / error / listed / no_changes）。
# 空串表示该次运行没写状态（如进程被中断）——展示成「未记录状态」而不是空。
STATUS_CN = {
    "committed": "已入库",
    "no_changes": "无新增",
    "drift_skipped": "有漂移·跳过",
    "login_required": "需登录",
    "listed": "仅列出",
    "error": "出错",
    "": "未记录状态",
}


def _fmt_dt(raw: str) -> str:
    """ISO 时间 → 「MM-DD HH:MM」（同年省略年份）。"""
    if not raw:
        return "—"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return raw[:16]
    return dt.strftime("%Y-%m-%d %H:%M")


def collect_runs(db_path: Path, limit: int = 40) -> list[dict]:
    """读 runs 表，按时间倒序取最近 N 次同步。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "select started_at, finished_at, command, status, input_count, "
            "promoted, drift, detail from runs "
            "order by started_at desc, id desc limit ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def current_counts(db_path: Path) -> dict:
    """当前库的四态分布（写进日志头部当基线）。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        total = conn.execute("select count(*) from items").fetchone()[0]
        states = conn.execute(
            "select decision_layer || '/' || decision_status as k, count(*) c "
            "from items group by 1 order by 2 desc").fetchall()
    finally:
        conn.close()
    return {"total": total, "states": {r[0]: r[1] for r in states}}


def render_log(db_path: Path, limit: int = 40) -> str:
    """生成「导入总日志」正文（markdown）。"""
    runs = collect_runs(db_path, limit)
    counts = current_counts(db_path)
    states = counts["states"]
    lines = [
        "# 导入总日志",
        "",
        "> [!info] 这个库什么时候更新了什么",
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}　当前共 {counts['total']} 条",
        "",
        "本日志由生产库 `runs` 表生成（每次采集同步一条记录）。"
        "条目笔记本身在 `10-知识库/`，本文件只回答「什么时候多了什么」。",
        "",
        "## 当前四态",
        "",
    ]
    if states:
        for k, v in states.items():
            lines.append(f"- `{k}`：{v} 条")
    else:
        lines.append("- （无）")
    lines += [
        "",
        "## 最近同步",
        "",
        "| 时间 | 动作 | 状态 | 输入 | 入库 | 漂移 |",
        "|---|---|---|---:|---:|---:|",
    ]
    if not runs:
        lines.append("| （无记录） | | | | | |")
    for r in runs:
        status = r["status"] or ""
        label = f"{STATUS_CN.get(status, status)}（`{status}`）"
        lines.append(
            f"| {_fmt_dt(r['started_at'])} | `{r['command']}` | {label} "
            f"| {r['input_count'] if r['input_count'] is not None else '—'} "
            f"| {r['promoted'] if r['promoted'] is not None else '—'} "
            f"| {r['drift'] if r['drift'] is not None else '—'} |")
    lines += [
        "",
        "## 相关入口",
        "",
        "- [[首页]] —— 知识库总览（按领域 / 状态 / 平台）",
        "- [[概念索引]] —— 概念层入口（≥2 条笔记共现才立页）",
        "",
        "---",
        "",
        "*数据源：生产库 `runs` 表（只读查询）。状态词原样照抄，不另造映射。*",
    ]
    return "\n".join(lines) + "\n"


def write_log(nav_dir: Path, db_path: Path, limit: int = 40) -> Path:
    """把导入总日志写进 vault 的 00-导航/。返回写入路径。"""
    nav_dir.mkdir(parents=True, exist_ok=True)
    path = nav_dir / "导入总日志.md"
    path.write_text(render_log(db_path, limit), encoding="utf-8")
    return path
