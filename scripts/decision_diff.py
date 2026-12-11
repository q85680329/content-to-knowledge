#!/usr/bin/env python
"""判定口径差异对照（**只读**：不写库、不改任何生产字段）。

> **2026-12-08 已切生产（`a17-form-3`），本脚本的「B1 vs N」对比从此恒为 0**：
> `decide()` 与 `decide_form()` 现在是同一口径。留着它只做两件事——
> 回看历史报告、以及用 `--no-display-gate` / 显式变体重放旧口径。
> **不要再拿它判断「该不该切」**，那个决定已经做完。

三个基线，缺一个就会把「口径改了」和「证据到了」混成一笔糊涂账：

  B0 库里存的判定  —— 现在真正决定「进哪卷」的那份
  B1 旧口径重算    —— 同一份现场证据喂给 ``decide()``，与 B0 的差 = 证据漂移
  N  新口径        —— ``decide_form()``；转正后与 B1 同口径，差异应为 0
                      （不是 0 就说明有人把 ``decide()`` 改回历史分支了）

``EVIDENCE_PENDING`` 的条目不落终态，本脚本按「层/态仍等于 B0」计入，
只把 reason_codes 的变化单列，绝不把它们算成「被踢出卷」。

人工裁定（`human_decisions` 里 applied=1 的记录）三个基线一律按人工结论算，
所以「登记过的人工拍板」不会出现在差异里——这正是登记的意义。

用法：
    python scripts/decision_diff.py                 # 打印摘要 + 落盘报告
    python scripts/decision_diff.py --limit 200     # 小样本先看
    python scripts/decision_diff.py --samples 15    # 每类抽样条数
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core import human_decide as hd  # noqa: E402
from core import keyframe_text as kt  # noqa: E402
from core.forms import FORM_LABELS, from_row as form_from_row  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

# 两个待拍板的候选（R49），默认全关 → 默认跑出来的数字与现状一致。
#   _STRICT_ONSCREEN：证据只认「文字」段，不认模型的「画面」描述（319 条受影响）
#   _DISPLAY_GATE  ：① 分支是否要求标题带展示词（去掉后 285 条直接进素材层）
# 两者必须一起开：只开前者，143 条会从素材层挪进弃权卷（空壳换地方难看）；
# 只开后者，纯展示视频的描述仍被当成画面文字。
_STRICT_ONSCREEN = False
_DISPLAY_GATE = True

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_MD = ROOT / "output" / "decision-diff-20261208.md"
OUT_JSON = ROOT / "output" / "decision-diff-20261208.json"

SELECT_SQL = """
    select i.uid, i.native_id, i.title, i.bucket, i.media_kind,
           i.keyframe_status,
           coalesce(i.ocr_text, '')      as ocr_text,
           coalesce(i.image_urls, '')    as image_urls,
           coalesce(i.cover_url, '')     as cover_url,
           coalesce(i.keep_status, '')   as keep_status,
           coalesce(i.keep_score, -1)    as keep_score,
           coalesce(i.keep_reason, '')   as keep_reason,
           coalesce(i.transcript_status, '') as transcript_status,
           coalesce(i.decision_layer, '')   as decision_layer,
           coalesce(i.decision_status, '')  as decision_status,
           coalesce(i.reason_codes, '')     as reason_codes,
           coalesce(i.policy_version, '')   as policy_version,
           coalesce(i.decided_at, '')       as decided_at,
           coalesce(t.text, '')          as transcript_text,
           coalesce(t.polished, '')      as polished,
           coalesce(s.summary, '')       as summary
    from items i
    left join transcripts t on t.uid = i.uid and t.status = 'ok'
    left join summaries   s on s.uid = i.uid and s.status = 'ok'
    order by i.uid
"""

IN_VOLUME = {("core", "keep"), ("review", "hold")}
MAIN = ("core", "keep")


def _key(layer: str, status: str) -> str:
    return f"{layer or '(空)'}/{status or '(空)'}"


def _codes(raw: str) -> tuple[str, ...]:
    try:
        val = json.loads(raw or "[]")
        return tuple(val) if isinstance(val, list) else ()
    except (ValueError, TypeError):
        return ()


def _effect(d: dp.Decision, layer: str, status: str) -> tuple[str, str]:
    """待补证据的条目不落层，实际生效的层仍是库里那份。"""
    return (layer, status) if d.pending else (d.layer, d.status)


def main() -> int:
    global _STRICT_ONSCREEN, _DISPLAY_GATE
    ap = argparse.ArgumentParser(description="判定口径差异对照（只读）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--samples", type=int, default=8, help="每类抽样条数")
    ap.add_argument("--strict-onscreen", action="store_true",
                    help="证据只认「文字」段（已于 a17-form-3 转正，此开关现为冗余）")
    ap.add_argument("--no-display-gate", action="store_true",
                    help="① 不再要求标题带展示词（已于 a17-form-3 转正默认生效，此开关现为冗余）")
    ap.add_argument("--legacy-gate", action="store_true",
                    help="用带展示词前置门的旧行为（a17-form-2）算 N 列，仅作回溯对照")
    args = ap.parse_args()
    _STRICT_ONSCREEN = args.strict_onscreen
    # 默认与生产一致（display_gate=False）。此前默认 True 是「转正前」的写法，
    # 转正后不改会让 N 列算成旧口径、和 B1 差出一批本不存在的差异。
    _DISPLAY_GATE = args.legacy_gate and not args.no_display_gate

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma busy_timeout=30000")
    rows = conn.execute(SELECT_SQL + (" limit ?" if args.limit else ""),
                        (args.limit,) if args.limit else ()).fetchall()
    overrides = hd.load_overrides(conn)
    side = {
        "llm_error": conn.execute(
            "select count(*) from items where keep_reason like 'LLM异常%'"
        ).fetchone()[0],
        "human_total": conn.execute(
            "select count(*) from human_decisions where applied=1 and undone=0"
        ).fetchone()[0],
        "unscored": conn.execute(
            "select count(*) from items where keep_score=-1").fetchone()[0],
    }
    conn.close()

    mat = {"b0_n": Counter(), "b1_n": Counter(), "b0_b1": Counter()}
    layers = {"b0": Counter(), "n": Counter()}
    reason_only = 0
    pending_n = pending_in_vol = 0
    gap = 0                      # 夹缝：旧判无证据、新判有证据
    form_of: Counter = Counter()
    lost_main = 0
    lost_why: Counter = Counter()
    rescued_n = 0
    pinned = 0
    samples: dict[str, list[dict]] = defaultdict(list)

    for row in rows:
        b0_layer = str(row["decision_layer"] or "")
        b0_status = str(row["decision_status"] or "")
        b0_codes = _codes(row["reason_codes"])
        legacy = str(row["keep_status"] or "") or "none"

        over = overrides.get(str(row["uid"]))
        pinned_row = over is not None
        # 严格证据：先把「画面」描述剔掉，再判形态与证据。纯字符串预清洗，
        # 不动 core.forms / core.evidence 的默认行为——生产与卷层零影响。
        src = row
        if _STRICT_ONSCREEN:
            src = dict(row)
            src["ocr_text"] = kt.onscreen_only(str(row["ocr_text"] or ""))
        d_old = hd.override_decision(dp.decide(row), over)
        d_new = hd.override_decision(
            dp.decide_form(src, display_gate=_DISPLAY_GATE), over)
        form = form_from_row(src)
        form_of[form.name] += 1
        if pinned_row:
            pinned += 1

        k0 = _key(b0_layer, b0_status)
        k1 = _key(d_old.layer, d_old.status)
        kn = _key(*_effect(d_new, b0_layer, b0_status))

        layers["b0"][k0] += 1
        layers["n"][kn] += 1
        if k0 != kn:
            mat["b0_n"][f"{k0} → {kn}"] += 1
        if k1 != kn:
            mat["b1_n"][f"{k1} → {kn}"] += 1
        if k0 != k1:
            mat["b0_b1"][f"{k0} → {k1}"] += 1
        if k0 == kn and not pinned_row and b0_codes != d_new.reason_codes:
            reason_only += 1

        if d_new.pending:
            pending_n += 1
            pending_in_vol += (b0_layer, b0_status) in IN_VOLUME
        if dp.R_LEGACY_DROP_RESCUED in d_new.reason_codes:
            rescued_n += 1
        if dp.R_NO_EVIDENCE in d_old.reason_codes and form.has_text:
            gap += 1
        if (b0_layer, b0_status) == MAIN and kn != k0:
            lost_main += 1
            lost_why[f"{kn} {', '.join(d_new.reason_codes)}"] += 1

        key = "" if pinned_row else (
            f"{k0} → {kn}" if k0 != kn
            else ("仅原因码变化" if b0_codes != d_new.reason_codes else ""))
        if key and len(samples[key]) < args.samples:
            samples[key].append({
                "title": (row["title"] or "")[:46],
                "form": d_new.form,
                "legacy_keep": legacy,
                "old": f"{k0} {list(b0_codes)}",
                "new": f"{kn} {list(d_new.reason_codes)}",
                "pending": d_new.pending,
            })

    report = {
        "total": len(rows),
        "variant": {
            "strict_onscreen": _STRICT_ONSCREEN,
            "display_gate": _DISPLAY_GATE,
        },
        "layers": {k: dict(v.most_common()) for k, v in layers.items()},
        "gap": gap,
        "pending": pending_n,
        "pending_in_volume": pending_in_vol,
        "rescued": rescued_n,
        "reason_only": reason_only,
        "lost_main": lost_main,
        "lost_why": dict(lost_why.most_common()),
        "pinned": pinned,
        "side": side,
        "forms": dict(form_of.most_common()),
        "matrices": {k: dict(v.most_common()) for k, v in mat.items()},
        "samples": dict(samples),
    }
    # 候选变体落单独文件，绝不覆盖「现状」那份——两份要能并排比。
    suffix = ("-strict" if _STRICT_ONSCREEN else "") + \
             ("-nogate" if not _DISPLAY_GATE else "")
    out_md = OUT_MD.with_name(OUT_MD.stem + suffix + OUT_MD.suffix)
    out_json = OUT_JSON.with_name(OUT_JSON.stem + suffix + OUT_JSON.suffix)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    out_md.write_text(render_md(report), encoding="utf-8")

    lb, ln = layers["b0"], layers["n"]
    print(f"全库 {report['total']} 条（人工裁定锁定 {pinned} 条）")
    for k in ("core/keep", "review/hold", "asset/keep", "excluded/drop"):
        print(f"  {k:<14}{lb.get(k, 0):>5} → {ln.get(k, 0):>5}")
    print(f"  夹缝 {gap}｜证据待补 {pending_n}｜历史放行 {rescued_n}"
          f"｜仅原因码变 {reason_only}")
    print(f"  主卷被打回 {lost_main} 条")
    print(f"报告：{out_md}")
    return 0


def render_md(r: dict) -> str:
    def table(title: str, m: dict, note: str) -> list[str]:
        out = [f"### {title}", "", note, "", "| 变化 | 条数 |", "| --- | --- |"]
        out += [f"| {k} | {v} |" for k, v in m.items()] or ["| （无） | 0 |"]
        out.append("")
        return out

    lb, ln, s = r["layers"]["b0"], r["layers"]["n"], r["side"]
    lines = [
        "# 判定口径差异对照（dry-run，未写库）",
        "",
        f"- 当前口径：`{dp.POLICY_VERSION}`（`decide()` 与 `decide_form()` 同口径，"
        "N 列与 B1 列的差异应为 0）",
        f"- 覆盖条目：{r['total']} 条（其中 **{r['pinned']} 条**已登记人工裁定，"
        "三个基线一律按人工结论算，不计入差异）",
        "- **边界**：零写库。`decision_layer` / `decision_status` / "
        "`reason_codes` / `policy_version` / 全部卷 / ima 均未改动。",
        "",
        "## 一、结论",
        "",
        "| 分层 | 库里现状 B0 | 新口径 N |",
        "| --- | --- | --- |",
    ]
    for k in ("core/keep", "review/hold", "asset/keep", "excluded/drop"):
        lines.append(f"| {k} | {lb.get(k, 0)} | {ln.get(k, 0)} |")
    lines += [
        "",
        f"1. **夹缝消除 {r['gap']} 条**：旧口径判「无证据」，现场证据其实够"
        "（有效字 40/20 与卷层同源）。这是决策层与卷层两套门槛的唯一修复方式。",
        f"2. **证据待补 {r['pending']} 条**（关键帧未抽）：既不判死也不落库"
        "（不写 `policy_version`，下一轮还会被选中），证据到货自动重判；"
        f"其中 {r['pending_in_volume']} 条当前已在卷内，不会掉出去。",
        f"3. **主卷被打回 {r['lost_main']} 条**，逐码原因见下表——"
        "按规则真排除的只有个位数，其余是「模型评过低分 / 从没评过」的弃权，"
        "本来就该待在弃权卷（正是用户留着的 C 类裁定池）。",
        f"4. **历史放行 {r['rescued']} 条**（`LEGACY_DROP_RESCUED`）：历史被判死、"
        "但规则明确保留的（推广标题 + 正文讲方法）。人工拍板过的那批走人工裁定表，"
        "不在这里重复计算。",
        f"5. **只换原因码 {r['reason_only']} 条**：层/态不变，主要是 "
        "`NO_EVIDENCE` → `EVIDENCE_PENDING`、`UNEXPLAINED_LEGACY_DROP` → "
        "`LLM_LOW_VALUE`（后者更诚实：模型确实评过，不是「无排除依据」）。",
        "",
        "### 主卷被打回的具体原因（逐码计数）",
        "",
        "| 新判定 + 原因码 | 条数 |",
        "| --- | --- |",
    ]
    for k, v in r["lost_why"].items():
        lines.append(f"| {k} | {v} |")
    lines += [
        "",
        "> `LLM_UNAVAILABLE` / `UNSCORED` 这类跟证据无关：读的是 "
        "`keep_reason` / `keep_score`——**生产字段，quality_filter 每轮都在改写**。"
        "库里那份判定算于旧字段值之上，重算自然对不上（见「证据漂移」）。"
        "这不是新口径的错，是**判定依赖了会变的生产字段**这个设计债；"
        f"补跑 `--retry-errors` 之后 `LLM异常` 残留已降到 {s['llm_error']} 条。",
        "",
        "## 二、六形态分布（现场判）",
        "",
        "| 形态 | 含义 | 条数 |",
        "| --- | --- | --- |",
    ]
    for k, v in r["forms"].items():
        lines.append(f"| `{k}` | {FORM_LABELS.get(k, k)} | {v} |")
    lines.append("")

    lines += table("B0（库里存量判定）→ 新口径", r["matrices"]["b0_n"],
                   "面板与卷会变成什么样，看这张表。")
    lines += table("B1（旧口径 + 现场证据）→ 新口径：纯口径变化",
                   r["matrices"]["b1_n"],
                   "扣掉证据漂移后，真正由「改判定」带来的变化。")
    lines += table("B0 → B1（证据漂移，与改口径无关）", r["matrices"]["b0_b1"],
                   "库里判定算于证据到货之前（78% 的 decided_at 停在 12-06 及更早）。"
                   "说明**重判机制本身缺失**——切生产必须同时补触发条件。")

    lines += [
        "## 三、现状盘点（与改口径无关，但决定重跑是否可信）",
        "",
        f"1. **人工裁定 {s['human_total']} 条已登记并生效**（三来源：12-08 批量"
        "改判 678、OCR 三桶 61、面板人工丢弃 18）。`human_decisions` 之前是"
        "**0 条**——人工结论只写在 `keep_reason` 文本里，任何重跑都会覆盖。",
        f"2. **`LLM异常` 残留 {s['llm_error']} 条**：214 条已用 "
        "`quality_filter.py --retry-errors` 补判（keep 95 / drop 112）。"
        "但守护调用 `quality_filter` 时**没带 `--retry-errors`**，以后还会攒，"
        "要把它加进守护参数或加进自检。",
        f"3. **`keep_score=-1` 仍 {s['unscored']} 条**：未评分不等于低分，"
        "新口径给 `UNSCORED` 的处置是弃权；前提是这批要能被真正打分。",
        "",
        "## 四、抽样（每条变化各取若干）",
        "",
    ]
    for key, items in r["samples"].items():
        lines += [f"### {key}", "",
                  "| 形态 | 标题 | 旧判定 | 新判定 | 存量 |",
                  "| --- | --- | --- | --- | --- |"]
        for it in items:
            lines.append(f"| {it['form']} | {it['title']} | {it['old']} | "
                         f"{it['new']} | {it['legacy_keep']} |")
        lines.append("")

    lines += [
        "## 五、切生产要一起做的事（**2026-12-08 已完成，保留作回溯**）",
        "",
        "1. `POLICY_VERSION` 升到 `a17-form-3`（已做），全库跑 `redecide_stale.py "
        "--apply`（现役写法；`shadow_decision.py` 已退为影子打标工具）。",
        "2. `shadow_decision` 已接 `human_decisions` 覆盖（`_with_override`），"
        "人工裁定不会被重跑冲掉；自检 Q135 逐条对齐。",
        "3. **证据指纹 → 重判触发**：`core.forms.fingerprint()` 已就绪，需接进"
        "守护循环（指纹变了才重判，不调 LLM，毫秒级），否则 `decided_at` 继续陈旧，"
        "今天的漂移还会重演。",
        "4. 重跑后必须重建卷：`build_briefing --all` → `build_kb --export` → "
        "`topic_grow overview` → `build_preview`。",
        "",
        "## 六、回滚",
        "",
        "`shadow_decision.py --reset --apply` 清空 5 列；`human_decisions` 可整表"
        "清空或按 `undone=1` 撤销；库快照在 `backups/catalog.sqlite3.bak-*`"
        "（WAL 安全备份）。",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
