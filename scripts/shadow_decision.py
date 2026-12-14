#!/usr/bin/env python
"""A17 Shadow 价值过滤打标（只记录，不处置）。

用户 2026-12-06 21:54 拍板「按 A17 来」，四步方案第 4 步要求「新口径先
Shadow 只记录不处置」。本脚本就是那个 Shadow：

  * **只写 v12 新增的 5 列**（decision_layer / decision_status /
    reason_codes / policy_version / decided_at）；
  * **绝不碰** keep_status / keep_score / keep_reason / transcript_status /
    bucket / 任何卷 / ima / quality_filter.py 的默认行为；
  * 不调 LLM、不重跑转录、不抽帧、零 GPU 成本，可全量跑；
  * 默认 dry-run 只出报告，``--apply`` 才写库，``--reset`` 可一键回滚。

产物 ``output/a17-shadow-report.md`` / ``.json``（只读报告，不写库）。

用法：
  python scripts/shadow_decision.py                    # dry-run 出报告
  python scripts/shadow_decision.py --apply            # 写 v12 新增列
  python scripts/shadow_decision.py --reset            # 预览回滚（不写）
  python scripts/shadow_decision.py --reset --apply    # 确认执行回滚
  python scripts/shadow_decision.py --limit 200        # 小样本调试
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from core.store import utc_now  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
REPORT_MD = ROOT / "output" / "a17-shadow-report.md"
REPORT_JSON = ROOT / "output" / "a17-shadow-report.json"
NEW_COLUMNS = (
    "decision_layer", "decision_status", "reason_codes",
    "policy_version", "decided_at",
)
# hold 的两类来源必须分开报：一类是「根本没判过」（客观弃权，历史欠账），
# 一类是「判过但理由不足」（灰区歧义，才需要人工定标）。合在一起报 42%
# 会让人误以为是模型/规则能力不足，实际是两件不同的事。
OBJECTIVE_UNJUDGED = frozenset({
    dp.R_NO_EVIDENCE, dp.R_LLM_UNAVAILABLE, dp.R_UNSCORED, dp.R_REFUSAL_ABSTAIN,
})


def _with_override(d: dp.Decision, over) -> dp.Decision:
    """人工裁定优先于算法（实现在 core.human_decide，单源）。"""
    return hd.override_decision(d, over)


def _legacy_bucket(reason: str) -> str:
    """历史 drop 的判死来源，仅供复核对照（不作为新口径的依据）。"""
    if reason.startswith("规则:游戏") or "游戏内容" in reason or "游戏领域内容" in reason:
        return "游戏（规则层）"
    if "推销" in reason:
        return "推销（规则层）"
    if reason.startswith("entertainment"):
        return "entertainment（LLM 类型）"
    if reason.startswith("shopping"):
        return "shopping（LLM 类型）"
    if reason.startswith("low("):
        return "low（LLM 低分）"
    if reason.startswith("重复内容"):
        return "重复内容"
    return "其他"

# 只读取判定所需字段；transcripts / summaries 用 status='ok' 左连，
# 缺正文的条目正好是「判得太早」要暴露的对象，不能 inner join 掉。
SELECT_SQL = """
    select i.uid, i.title, i.bucket,
           coalesce(i.keep_status, '')    as keep_status,
           coalesce(i.keep_score, -1)    as keep_score,
           coalesce(i.keep_reason, '')   as keep_reason,
           coalesce(i.transcript_status, '') as transcript_status,
           coalesce(i.media_kind, '')    as media_kind,
           coalesce(i.image_urls, '')    as image_urls,
           coalesce(i.cover_url, '')     as cover_url,
           coalesce(i.ocr_text, '')      as ocr_text,
           coalesce(i.keyframe_status, '') as keyframe_status,
           coalesce(t.text, '')          as transcript_text,
           coalesce(t.polished, '')      as polished,
           coalesce(s.summary, '')       as summary
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
    order by i.uid
"""


def ensure_v12(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("pragma table_info(items)")}
    missing = [c for c in NEW_COLUMNS if c not in cols]
    if missing:
        raise SystemExit(
            f"库尚未迁移到 v12，缺列 {missing}；"
            "请先用 core.store.connect() 触发迁移（本脚本不擅自改表结构）"
        )


def load_rows(conn: sqlite3.Connection, limit: int,
              only_unmarked: bool = False) -> list[sqlite3.Row]:
    """取待打标条目。

    `only_unmarked=True` 时只取 policy_version 为空的新条目——这是守护链
    增量模式的关键：存量 3387 条已打过标（其中 A17 复核结论在 decision_reviews
    另行记录），全量重跑会把 decided_at 刷新、并覆盖任何人工调整过的
    decision_* 列。增量模式永不碰存量，只补新收藏。
    """
    if only_unmarked:
        # 在 order by 之前插入 where；SELECT_SQL 末尾是 "order by i.uid"
        base = SELECT_SQL.replace("order by i.uid",
                                  "where coalesce(i.policy_version, '') = ''\n    order by i.uid")
    else:
        base = SELECT_SQL
    sql = base + (" limit ?" if limit else "")
    return conn.execute(sql, (limit,) if limit else ()).fetchall()


def analyze(rows: list[sqlite3.Row], overrides: dict | None = None) -> dict:
    """只算不改：分层×状态矩阵、与旧判定的交叉、疑似误杀/误放。"""
    layer = Counter()
    status = Counter()
    matrix = Counter()
    cross = Counter()
    reasons = Counter()
    unclassified = Counter()      # bucket='未归类' 的新分层（回答「分类选不好」）
    filtered_no_body = 0          # 先杀后审：filtered 终态且无正文
    legacy_drop = 0
    legacy_keep = 0
    hold_objective = 0            # 客观没判过（无证据 / 模型异常 / 未评分 / 拒答）
    hold_ambiguous = 0            # 判过但新口径找不到排除依据（灰区）
    legacy_drop_mix = Counter()   # 历史判死来源，仅作复核对照

    for row in rows:
        d = _with_override(dp.decide(row),
                           (overrides or {}).get(str(row["uid"])))
        legacy = str(row["keep_status"] or "")
        legacy_reason = str(row["keep_reason"] or "")
        body = str(row["transcript_text"] or "") + str(row["summary"] or "")
        ocr = str(row["ocr_text"] or "")
        has_evidence = len(body.strip()) >= dp.RAW_MIN_BODY_CHARS \
            or len(ocr.strip()) >= dp.RAW_MIN_OCR_CHARS

        layer[d.layer] += 1
        status[d.status] += 1
        matrix[(d.layer, d.status)] += 1
        cross[(legacy or "none", d.layer, d.status)] += 1
        reasons.update(d.reason_codes)
        if d.status == dp.STATUS_HOLD:
            if any(code in OBJECTIVE_UNJUDGED for code in d.reason_codes):
                hold_objective += 1
            else:
                hold_ambiguous += 1
        if legacy == "drop":
            legacy_drop_mix[_legacy_bucket(legacy_reason)] += 1
        if str(row["bucket"] or "") == "未归类":
            unclassified[(d.layer, d.status)] += 1
        if str(row["transcript_status"] or "") == "filtered" and not has_evidence:
            filtered_no_body += 1
        if legacy == "drop":
            legacy_drop += 1
        elif legacy == "keep":
            legacy_keep += 1

    total = len(rows)
    # 疑似误杀（漏放代理）：历史判死，新口径认为该保留或至少不该死。
    suspected_kill = sum(
        n for (legacy, lay, st), n in cross.items()
        if legacy == "drop" and (st == dp.STATUS_KEEP or st == dp.STATUS_HOLD)
    )
    # 疑似误放（误伤代理）：历史保留，新口径明确排除。
    suspected_allow = sum(
        n for (legacy, lay, st), n in cross.items()
        if legacy == "keep" and st == dp.STATUS_DROP
    )
    return {
        "total": total,
        "layer": dict(layer),
        "status": dict(status),
        "matrix": {f"{a}/{b}": n for (a, b), n in sorted(matrix.items())},
        "cross": {f"{a}|{b}|{c}": n for (a, b, c), n in sorted(cross.items())},
        "reasons": dict(reasons.most_common()),
        "unclassified": {f"{a}/{b}": n for (a, b), n in sorted(unclassified.items())},
        "filtered_no_body": filtered_no_body,
        "legacy_drop": legacy_drop,
        "legacy_keep": legacy_keep,
        "hold_objective": hold_objective,
        "hold_ambiguous": hold_ambiguous,
        "legacy_drop_mix": dict(legacy_drop_mix.most_common()),
        "suspected_false_kill": suspected_kill,
        "suspected_false_allow": suspected_allow,
        "abstain_rate": round(status[dp.STATUS_HOLD] / total, 4) if total else 0,
        "policy_version": dp.POLICY_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def render_md(report: dict, applied: bool) -> str:
    lines = [
        "# A17 Shadow 价值过滤打标报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 策略版本：`{report['policy_version']}`",
        f"- 模式：{'已写库（仅 v12 新增 5 列）' if applied else 'dry-run（未写库）'}",
        f"- 覆盖条目：{report['total']} 条",
        "",
        "> **口径边界（事实）**：本报告是 Shadow 复盘，只写 v12 新增列。"
        "现有 `keep_status` / `keep_score` / `keep_reason` / `transcript_status` / "
        "`bucket` / 55 卷 / ima 全部未改动，`quality_filter.py` 默认处置未改。",
        "",
        "## 结论（先看这三个数）",
        "",
        f"1. **弃权率 {report['abstain_rate']:.1%}**"
        f"（hold {report['status'].get('hold', 0)} 条）——A17 新增的正式弃权态，"
        "生产原来只有 keep/drop 两态。拆开看："
        f"**客观没判过 {report['hold_objective']} 条**（无证据/模型异常/未评分/拒答，"
        f"是历史欠账），**判过但理由不足 {report['hold_ambiguous']} 条**（灰区，"
        "才是需要人工定标的部分）。42% 超过业界 10–25% 健康区间，"
        "是**初版故意保守**（宁多留候选后置筛）的结果，不能直接拿去切生产。",
        f"2. **疑似误杀 {report['suspected_false_kill']} 条**"
        f"（历史 drop {report['legacy_drop']} 条中，新口径判 keep 或 hold）——"
        "这是「很多内容被去掉了」的量化答案，**是代理指标不是真值**，需人工复核定案。",
        f"3. **先杀后审 {report['filtered_no_body']} 条**"
        "（`transcript_status='filtered'` 且无正文）——正文还没转录就被判死，"
        "对应 A17 病灶①。",
        "",
        "## 分层 × 状态矩阵",
        "",
        "| 分层 / 状态 | 条数 | 含义 |",
        "|---|---:|---|",
    ]
    layer_desc = {
        "core": "正式卷：有可消化成文字的知识",
        "asset": "素材层：有图/可听但无文字知识，不消失、不投 ima",
        "review": "待复核：证据不足 / 矛盾 / 疑似误杀",
        "excluded": "明确排除：纯交易、讲怎么玩（留记录可复活）",
    }
    for key, n in sorted(report["matrix"].items()):
        lay, st = key.split("/")
        lines.append(f"| `{lay}` / `{st}` | {n} | {layer_desc.get(lay, '')} |")
    lines += [
        "",
        "## hold 构成（客观未判 vs 灰区歧义）",
        "",
        f"- 客观没判过：**{report['hold_objective']} 条**"
        "（NO_EVIDENCE / LLM_UNAVAILABLE / UNSCORED / REFUSAL_ABSTAIN）"
        "—— 对应「判得太早」「判得太硬」，需补转录/补评分，不是内容质量问题。",
        f"- 判过但理由不足：**{report['hold_ambiguous']} 条**"
        "（UNEXPLAINED_LEGACY_DROP / PROMO_SOFT 等）—— 才是分层抽样要定标的灰区。",
        "",
        "## 历史判死来源（仅作复核对照，不是新口径依据）",
        "",
        "| 生产当时的理由 | 条数 |",
        "|---|---:|",
    ]
    for name, n in report["legacy_drop_mix"].items():
        lines.append(f"| {name} | {n} |")
    lines += [
        "",
        "## 与现有 keep_status 的交叉（误杀/误放代理）",
        "",
        f"- 历史 `keep` {report['legacy_keep']} 条 → 新口径判 drop "
        f"**{report['suspected_false_allow']} 条**（疑似误放）",
        f"- 历史 `drop` {report['legacy_drop']} 条 → 新口径判 keep/hold "
        f"**{report['suspected_false_kill']} 条**（疑似误杀）",
        "- 注意：其中绝大多数是「**没看正文就判死**」而非「内容判错」，"
        "所以这个数应读作「需要补证据/复核的候选量」，不是「已被证实的误删量」。",
        "",
        "## 未归类 488 条在新口径下的分层",
        "",
        "| 分层 / 状态 | 条数 |",
        "|---|---:|",
    ]
    for key, n in sorted(report["unclassified"].items()):
        lines.append(f"| `{key}` | {n} |")
    lines += [
        "",
        "## 原因码 Top",
        "",
        "| 原因码 | 条数 |",
        "|---|---:|",
    ]
    for code, n in list(report["reasons"].items())[:15]:
        lines.append(f"| `{code}` | {n} |")
    lines += [
        "",
        "## 前提与风险（判断 / 假设，非结论）",
        "",
        "- `asset` 素材层目前**只有库内标记，没有物理落盘载体**，也不投 ima；"
        "正式载体需试点数据出来后单独定（A17 已登记的前提）。",
        "- 疑似误杀/误放/弃权率都是**规则代理指标**，不是人工标注真值；"
        "真值靠 `scripts/decision_review.py --sample` 分层抽样（含被排除样本）后人工写回。",
        "- 阈值 `RAW_MIN_BODY_CHARS=200` / `RAW_MIN_OCR_CHARS=100` 来自本库实测口径，"
        "业界经验值不可照搬；试点后应据复核结论重新定标并升 `policy_version`。",
        "- 放宽过滤会增加待转录量与 GPU 成本、改变 55 卷构成；"
        "ima 无删除接口，正式卷口径须在首次投递前定死。",
        "",
        "## 回滚",
        "",
        "`python scripts/shadow_decision.py --reset` 清空 5 个新增列；"
        "库快照在 `backups/catalog.sqlite3.bak-a17-*`（WAL 安全备份）。",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="A17 Shadow 价值过滤打标（只记录不处置）")
    ap.add_argument("--apply", action="store_true",
                    help="写 v12 新增 5 列；与 --reset 同用表示确认执行回滚")
    ap.add_argument("--reset", action="store_true",
                    help="预览回滚；加 --apply 才真正清空 5 个新增列")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（调试）")
    ap.add_argument("--only-unmarked", action="store_true",
                    help="增量模式：只处理 policy_version 为空的新条目，"
                         "不覆盖存量判定（守护链接入用）")
    ap.add_argument("--db", default=str(DB),
                    help="数据库路径（默认生产库；导入链带副本库调用时显式传入避免串库）")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    try:
        ensure_v12(conn)
        if args.reset:
            n = conn.execute(
                "select count(*) from items where decision_status != ''"
            ).fetchone()[0]
            if not args.apply:
                print(f"[预览] 将清空 {n} 条的 5 个新增列；加 --apply 才真正执行")
                return 0
            conn.execute(
                "update items set decision_layer='', decision_status='', "
                "reason_codes='', policy_version='', decided_at=''"
            )
            conn.commit()
            print(f"已回滚：清空 {n} 条的 5 个新增列")
            return 0

        rows = load_rows(conn, args.limit, args.only_unmarked)
        if args.only_unmarked and not rows:
            # 守护每轮都调；无新条目时静默退出，不重写报告、不刷 decided_at。
            print("[增量] 无未打标新条目，跳过")
            return 0
        overrides = hd.load_overrides(conn)
        report = analyze(rows, overrides)
        report["applied"] = bool(args.apply)

        if args.apply:
            now = utc_now()
            written = 0
            for row in rows:
                d = _with_override(dp.decide(row),
                                   overrides.get(str(row["uid"])))
                f = d.as_fields()
                conn.execute(
                    "update items set decision_layer=?, decision_status=?, "
                    "reason_codes=?, policy_version=?, decided_at=? where uid=?",
                    (f["decision_layer"], f["decision_status"], f["reason_codes"],
                     f["policy_version"], now, row["uid"]),
                )
                written += 1
                # 不调 LLM，无需每条 commit（R30 约束只针对循环内调 LLM）；
                # 但守护在跑，每 200 条释放一次写锁，避免长时间挡住流水线。
                if written % 200 == 0:
                    conn.commit()
            conn.commit()
            print(f"已写入 {written} 条（仅 v12 新增 5 列）")

        # 增量模式写独立报告，绝不覆盖全库复盘报告（那是切生产前的证据）。
        out_md = (ROOT / "output" / "a17-shadow-incremental.md"
                  if args.only_unmarked else REPORT_MD)
        out_json = (ROOT / "output" / "a17-shadow-incremental.json"
                    if args.only_unmarked else REPORT_JSON)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(render_md(report, args.apply), encoding="utf-8")
        out_json.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"覆盖 {report['total']} 条｜弃权率 {report['abstain_rate']:.1%}"
            f"｜疑似误杀 {report['suspected_false_kill']} 条"
            f"｜先杀后审 {report['filtered_no_body']} 条"
            f"｜{'已写库' if args.apply else 'dry-run 未写库'}"
        )
        print(f"报告：{out_md} / {out_json}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
