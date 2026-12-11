#!/usr/bin/env python
"""A17 分层抽样复核与人工结论写回。

A17 四步的第 3 步：原因码细化 + ``policy_version`` + **分层选样复核
（含被排除样本）** + 人工结论写回库。业界回流闭环的第一条是「分层选样
必须含被排除样本」，否则复核永远看不见误杀——本脚本按
``层/状态/legacy_keep_status`` 分层，``legacy_drop`` 的层一定会被抽到。

本脚本只写 ``decision_reviews``（v12 新建的复核台账），不改 items 任何列，
不动卷、不动 ima、不重启守护。

用法：
  python scripts/decision_review.py --sample 10              # 预览选样（不写）
  python scripts/decision_review.py --sample 10 --apply      # 写入复核台账
  python scripts/decision_review.py --verdict <uid> 改判保留  # 写回人工结论
  python scripts/decision_review.py --report                 # 出复核指标报告
  python scripts/decision_review.py                          # 打印进度（只读）

人工结论四值（命令行直接输中文，或输括号里的英文代号）：
  同意（confirm）｜改判保留（overturn_keep）｜改判排除（overturn_drop）｜
  证据不足待补（need_evidence）。
库里 ``decision_reviews.verdict`` 仍存英文代号（自检 Q10 与报告统计按代号比对），
中文只是输入别名与展示文字；写回只更新 decision_reviews，不碰 items / 卷 / ima。
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core.store import utc_now  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT_MD = ROOT / "output" / "a17-review-report.md"
SEED = 20261206          # 固定种子：同一 stratify 结果可复现，复核可追溯
VALID_VERDICTS = ("confirm", "overturn_keep", "overturn_drop", "need_evidence")

# 人工结论的中文展示名（唯一来源；报告、回显、材料都从这里取）。
VERDICT_CN = {
    "confirm": "同意",
    "overturn_keep": "改判保留",
    "overturn_drop": "改判排除",
    "need_evidence": "证据不足待补",
}

# 中文输入别名 → 库内代号。宽松匹配：去空格、转小写、允许「同意 Shadow」这类写法。
VERDICT_ALIASES: dict[str, str] = {}
for _code, _cn in VERDICT_CN.items():
    VERDICT_ALIASES[_code] = _code
    VERDICT_ALIASES[_cn] = _code
VERDICT_ALIASES.update({
    "同意shadow": "confirm",
    "同意 shadow": "confirm",
    "同意判定": "confirm",
    "保留": "overturn_keep",
    "找回": "overturn_keep",
    "排除": "overturn_drop",
    "改判为排除": "overturn_drop",
    "证据不足": "need_evidence",
    "需补证据": "need_evidence",
    "待补证据": "need_evidence",
})


def normalize_verdict(raw: str) -> str:
    """把用户输入的中文结论（或英文代号）归一化成库内代号。"""
    key = (raw or "").strip().lower()
    code = VERDICT_ALIASES.get(key)
    if code is None:
        readable = " / ".join(VERDICT_CN.values())
        raise SystemExit(
            f"人工结论只认这四个：{readable}"
            f"（也可输英文代号 {', '.join(VALID_VERDICTS)}）；收到 {raw!r}"
        )
    return code


def verdict_cn(code: str) -> str:
    """库内代号 → 中文展示名；未复核显示「（未复核）」。"""
    return VERDICT_CN.get(code, code or "（未复核）")

SELECT_SHADOW_SQL = """
    select uid, title, bucket, coalesce(keep_status,'') as legacy_keep_status,
           decision_layer, decision_status, reason_codes, policy_version
    from items
    where decision_status != ''
    order by uid
"""


def ensure_v12(conn: sqlite3.Connection) -> None:
    tables = {r[0] for r in conn.execute(
        "select name from sqlite_master where type='table'"
    )}
    if "decision_reviews" not in tables:
        raise SystemExit("缺 decision_reviews 表；请先用 core.store.connect() 迁移到 v12")


def groups_for_sampling(conn: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    rows = conn.execute(SELECT_SHADOW_SQL).fetchall()
    if not rows:
        raise SystemExit(
            "items 里没有 Shadow 判定；请先跑 "
            "`python scripts/shadow_decision.py --apply`"
        )
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        try:
            codes = tuple(json.loads(row["reason_codes"] or "[]"))
        except (ValueError, TypeError):
            codes = ()
        d = dp.Decision(
            layer=row["decision_layer"],
            status=row["decision_status"],
            reason_codes=codes,
            policy_version=row["policy_version"],
        )
        groups[dp.stratum_of(d, str(row["legacy_keep_status"] or ""))].append(row)
    return dict(groups)


def sample(conn: sqlite3.Connection, per_stratum: int, apply: bool) -> int:
    groups = groups_for_sampling(conn)
    rng = random.Random(SEED)
    picked: list[sqlite3.Row] = []
    plan: list[tuple[str, int, int]] = []
    for name in sorted(groups):
        members = sorted(groups[name], key=lambda r: r["uid"])
        rng.shuffle(members)
        take = members[:per_stratum]
        picked.extend(take)
        plan.append((name, len(members), len(take)))

    drop_sampled = sum(
        1 for r in picked if str(r["legacy_keep_status"] or "") == "drop"
    )
    excluded_sampled = sum(1 for r in picked if r["decision_layer"] == dp.LAYER_EXCLUDED)
    print(f"分层 {len(groups)} 个｜选样 {len(picked)} 条"
          f"｜其中历史 drop（被排除样本）{drop_sampled} 条"
          f"｜excluded 层 {excluded_sampled} 条")
    for name, total, take in plan:
        print(f"  {name}: {take}/{total}")
    if not apply:
        print("[预览] 未写库；加 --apply 才写入 decision_reviews")
        return 0
    if drop_sampled == 0:
        print("[警告] 本次选样没有抽到任何历史 drop 条目，复核无法发现误杀")

    now = utc_now()
    written = 0
    for r in picked:
        cur = conn.execute(
            """
            insert into decision_reviews
                (uid, stratum, decision_layer, decision_status, reason_codes,
                 policy_version, legacy_keep_status, bucket, title, sampled_at)
            values (?,?,?,?,?,?,?,?,?,?)
            on conflict(uid) do update set
                stratum=excluded.stratum,
                decision_layer=excluded.decision_layer,
                decision_status=excluded.decision_status,
                reason_codes=excluded.reason_codes,
                policy_version=excluded.policy_version
            where decision_reviews.verdict = ''
            """,
            (r["uid"], dp.stratum_of(
                dp.Decision(r["decision_layer"], r["decision_status"],
                            tuple(json.loads(r["reason_codes"] or "[]"))),
                str(r["legacy_keep_status"] or "")),
             r["decision_layer"], r["decision_status"], r["reason_codes"],
             r["policy_version"], r["legacy_keep_status"], r["bucket"],
             r["title"], now),
        )
        written += cur.rowcount
    conn.commit()
    print(f"已写入/更新 {written} 条（已复核的行不覆盖人工结论）")
    return 0


def write_verdict(conn: sqlite3.Connection, uid: str, verdict: str,
                  note: str, reviewer: str) -> int:
    code = normalize_verdict(verdict)          # 中文 → 库内代号；库里仍存英文
    if code not in VALID_VERDICTS:
        raise SystemExit(f"内部代号异常：{code!r}")
    row = conn.execute(
        "select uid from decision_reviews where uid=?", (uid,)
    ).fetchone()
    if not row:
        raise SystemExit(
            f"{uid} 不在复核台账；先 --sample N --apply 抽样，或确认 uid 是否正确。\n"
            f"提示：外扩清单里的条目多数不在 74 条样本中，"
            f"要用 --sample 把它们纳入样本后才能写结论。"
        )
    conn.execute(
        "update decision_reviews set verdict=?, note=?, reviewed_at=?, reviewer=? "
        "where uid=?",
        (code, note, utc_now(), reviewer, uid),
    )
    conn.commit()
    print(f"已写回：{uid} → {verdict_cn(code)}" + (f"（{note}）" if note else ""))
    print("  只更新 decision_reviews，items / 卷 / ima 均未改动")
    return 0


def report(conn: sqlite3.Connection) -> int:
    total_decided = conn.execute(
        "select count(*) from items where decision_status != ''"
    ).fetchone()[0]
    hold = conn.execute(
        "select count(*) from items where decision_status='hold'"
    ).fetchone()[0]
    rows = conn.execute("select * from decision_reviews order by stratum, uid").fetchall()
    by_stratum = Counter(str(r["stratum"] or "") for r in rows)
    by_verdict = Counter(str(r["verdict"] or "") for r in rows)
    reviewed = sum(1 for r in rows if str(r["verdict"] or ""))
    overturn = by_verdict["overturn_keep"] + by_verdict["overturn_drop"]
    drop_sampled = sum(
        1 for r in rows if str(r["legacy_keep_status"] or "") == "drop"
    )
    rate = (overturn / reviewed) if reviewed else 0.0
    abstain_note = (f"（弃权率 {hold / total_decided:.1%}）"
                    if total_decided else "")

    lines = [
        "# A17 分层复核指标报告",
        "",
        f"- 生成时间：{utc_now()}",
        f"- 策略版本：`{dp.POLICY_VERSION}`",
        f"- 已 Shadow 判定：{total_decided} 条｜hold {hold} 条{abstain_note}",
        "",
        "> **口径边界（事实）**：`decision_reviews` 只记录选样与人工结论，"
        "不改 items 任何列、不改卷、不投递。代理指标（疑似误杀/误放/弃权率）"
        "来自规则，**真值只能来自人工复核**；本报告的改判率是唯一基于人工结论的数。",
        "",
        "## 复核进度",
        "",
        f"- 抽样总数：**{len(rows)} 条**，分 {len(by_stratum)} 层",
        f"- 含历史 drop（被排除样本）：**{drop_sampled} 条**"
        "（A17 硬要求：选样不含被排除样本就永远看不见误杀）",
        f"- 已写回人工结论：**{reviewed} 条**",
        f"- 申诉改判率：**{rate:.1%}**（改判 {overturn} / 已复核 {reviewed}）"
        + ("（尚无人工结论，此数为 0 是「未测」不是「没改判」）" if not reviewed else ""),
        "",
        "## 各层抽样 / 人工结论分布",
        "",
        "| 层 | 抽样数 |",
        "|---|---:|",
    ]
    for name, n in sorted(by_stratum.items()):
        lines.append(f"| `{name}` | {n} |")
    lines += ["", "| 人工结论 | 条数 |", "|---|---:|"]
    for name, n in sorted(by_verdict.items()):
        lines.append(f"| {verdict_cn(name)} | {n} |")
    lines += [
        "",
        "## 下一步（判断，需用户确认）",
        "",
        "1. 人工逐条复核样本，用 `--verdict <uid> <中文结论> --note ...` 写回；"
        "四个结论：同意 / 改判保留 / 改判排除 / 证据不足待补。"
        "重点看 `legacy_drop` 层里被判 keep/hold 的条目是否真被误杀。",
        "2. 复核结论回流：按改判集中的原因码调阈值/规则，"
        "**升 `policy_version`** 后重跑 Shadow，比较两版弃权率与改判率。",
        "3. 只有复核数据支持，才考虑切换生产（改 `quality_filter.py` 默认处置、"
        "重启守护）；当前生产链路与 55 卷一字未动。",
        "",
    ]
    REPORT_MD.parent.mkdir(parents=True, exist_ok=True)
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(f"抽样 {len(rows)} 条｜已复核 {reviewed} 条｜改判率 {rate:.1%}"
          f"｜含被排除样本 {drop_sampled} 条")
    print(f"报告：{REPORT_MD}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="A17 分层抽样复核与人工结论写回")
    ap.add_argument("--sample", type=int, default=0, metavar="N",
                    help="每层抽 N 条（默认预览，加 --apply 才写库）")
    ap.add_argument("--apply", action="store_true", help="确认写入复核台账")
    ap.add_argument("--verdict", nargs=2, metavar=("UID", "中文结论"),
                    help="写回人工结论：同意 / 改判保留 / 改判排除 / 证据不足待补"
                         "（也可输英文代号）")
    ap.add_argument("--note", default="", help="复核备注")
    ap.add_argument("--reviewer", default="", help="复核人标记")
    ap.add_argument("--report", action="store_true", help="出复核指标报告")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    try:
        ensure_v12(conn)
        if args.verdict:
            return write_verdict(conn, args.verdict[0], args.verdict[1],
                                 args.note, args.reviewer)
        if args.sample:
            return sample(conn, args.sample, args.apply)
        if args.report:
            return report(conn)
        return report(conn)   # 无参数也出只读进度报告
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
