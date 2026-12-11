"""OCR 判定多信号交叉验证：只读对照报告（2026-12-08）。

背景：吉他谱「结婚口琴 solo」OCR 568 字但汉字仅 17 个（其余是品位数字），
被 RAW_MIN_OCR_CHARS=100 的「文本长度当证据」判成无证据——单一判据把
「图文本身就是内容」误杀。开源主流（MiniCPM-OCR Jev / consensus-entropy /
RAG 文档质量路由）都用多信号交叉，长度只作弱信号，质量与价值解耦。

本脚本**只读**：不改库、不重建、不投递。对当前非 core/keep 的条目计算
三路价值信号，保守口径「任一命中即判有内容」，输出旧判定 vs 新判定的
差异清单与分档统计，供人工看过再决定是否写库。

三路价值信号（都用现有函数/常量，不新造判据）：
  ① 证据侧：有原图链接 且 OCR 非空（哪怕字符数是品位数字）；
  ② 语义侧：标题或 OCR 命中 TEACH_WORDS / TUNING_WORDS / 谱面元信息
     （Standard tuning / 制谱 / 拍号 / 调号 / =速度）；
  ③ 结构侧：detect_graphic_ocr() 判为谱面/图表/版面（知识在图形里）。

人工结论（decision_reviews.verdict）**不是价值信号，是排除项**：
  confirm = 人工同意当时的判定，而对照池里 41 条 confirm 同意的全是
  asset/keep / excluded/drop / review/hold（不进主卷），没有一条同意进主卷。
  曾把它当第 4 路「放行」信号，方向完全反了（等于拿人工结论当反证）。
  故凡有人工 verdict 的条目，不论票数多少一律不进自动放行候选，尊重人工真值。

用法：
  python scripts/cross_validation_report.py
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import decision_policy as dp  # noqa: E402
from core.ocr_shape import detect_graphic_ocr  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT = ROOT / "output" / "ocr-cross-validation-20261208.md"

# 谱面元信息：这些词出现在 OCR 里说明「这是谱/图表」，不是乱码
SCORE_META = re.compile(
    r"standard tuning|drop d|制谱|tabbed|arrange|"
    r"=\s*\d{2,3}|[1-7]\s*/\s*[48]|J\s*=\s*\d|拍|弦|品位|指板|和弦",
    re.IGNORECASE,
)
# 明确低价值的历史理由——这些不算误杀信号
LOW_VALUE_REASON = re.compile(r"无信息量|情绪化随拍|纯展示|无实质|水贴")


def signals(row: sqlite3.Row) -> dict:
    ocr = row["ocr_text"] or ""
    title = row["title"] or ""
    blob = title + "\n" + ocr
    has_image = bool(row["image_urls"]) and row["image_urls"] != "[]"

    s: dict[str, bool] = {}
    # ① 证据侧：原图 + OCR 非空
    s["evidence"] = has_image and bool(ocr.strip())
    # ② 语义侧：教程/调校词 或 谱面元信息
    s["semantic"] = (dp._has_knowledge_signal(blob) or dp._has_tuning_signal(blob)
                     or bool(SCORE_META.search(ocr)))
    # ③ 结构侧：图形/谱面识别
    try:
        shape = detect_graphic_ocr(ocr)
        s["structure"] = bool(shape.graphic_blocks) or (shape.kind or "") not in ("", "text", "plain")
    except Exception:
        s["structure"] = False
    # ④ 历史侧曾经用 verdict=confirm 当「放行信号」——方向是反的：
    #    confirm 是「同意当时判定」，对照池里的 confirm 全是同意不进主卷。
    #    现只把「有人工结论」当排除标记（见 main 的 manual 字段），不计入票数。
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="同时输出机器可读 JSON")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "select i.uid, i.native_id, i.title, i.ocr_text, i.image_urls,"
        " i.media_kind, i.decision_layer, i.decision_status, i.reason_codes,"
        " i.keep_reason, i.bucket, coalesce(r.verdict,'') verdict"
        " from items i left join decision_reviews r on r.uid=i.uid"
        " where not (i.decision_layer='core' and i.decision_status='keep')"
        " order by i.seq"
    ).fetchall()

    flipped = []
    sig_count = Counter()
    by_layer = Counter()
    manual_hits = 0
    for row in rows:
        s = signals(row)
        for k, v in s.items():
            if v:
                sig_count[k] += 1
        hits = [k for k in ("evidence", "semantic", "structure") if s[k]]
        if hits:
            # 人工已裁定（confirm/overturn_drop）= 排除项，尊重人工真值，
            # 不计入自动放行候选，但仍列在差异清单供人工核对。
            manual = bool((row["verdict"] or "").strip())
            if manual:
                manual_hits += 1
            flipped.append((row, hits, manual))
            by_layer[(row["decision_layer"], row["decision_status"])] += 1

    # 分档：命中信号数 = 置信票数；自动放行候选额外要求无人工结论
    votes = Counter(len(h) for _, h, _ in flipped)
    auto_votes = Counter(len(h) for _, h, manual in flipped if not manual)

    lines = [
        "# OCR 判定多信号交叉验证 · 只读对照报告",
        "",
        "> 生成：2026-12-08 · 纯只读，未改库、未重建、未投递。",
        "> 口径：保守——三路价值信号任一命中即判「有内容，不应过滤」；",
        "> 有人工结论（decision_reviews.verdict）者一律排除，不进自动放行候选。",
        "",
        "## 一、为什么做这个对照",
        "",
        "现有 `decide()` 用 `len(ocr.strip()) >= 100` 当「有证据」判据。",
        "吉他谱「结婚口琴 solo」OCR 568 字但汉字仅 17 个（其余是 6/8/9/H 品位数字），",
        "被判无证据。开源主流（MiniCPM-OCR Jev、consensus-entropy、RAG 质量路由）",
        "都用多信号交叉，长度只作异常弱信号，质量分与价值分解耦。",
        "",
        "## 二、全局统计",
        "",
        f"- 当前非 core/keep 条目：**{len(rows)}** 条",
        f"- 保守口径下命中任一价值信号：**{len(flipped)}** 条（{len(flipped)*100//max(1,len(rows))}%）",
        "- 各信号命中数（可重叠）：",
    ]
    for k in ("evidence", "semantic", "structure"):
        lines.append(f"  - {k}：{sig_count[k]}")
    lines += [f"  - 人工已裁定（排除项，不计票）：{manual_hits} 条",
              "", "- 命中信号票数分布（票数越多越可信）："]
    for n in sorted(votes):
        lines.append(f"  - {n} 票：{votes[n]} 条（其中可自动放行 {auto_votes[n]} 条）")
    lines += ["", "- 被翻案条目的原判定层："]
    for (layer, status), n in by_layer.most_common():
        lines.append(f"  - {layer}/{status}：{n} 条")
    lines += [
        "",
        "## 三、逐条差异清单（保守口径翻案）",
        "",
        "| 原判定 | 命中信号 | 人工裁定 | bucket | 标题 |",
        "|---|---|---|---|---|",
    ]
    for row, hits, manual in flipped:
        title = (row["title"] or "").replace("|", "\\|")[:52]
        lines.append(f"| {row['decision_layer']}/{row['decision_status']} "
                     f"| {'+'.join(hits)} | {row['verdict'] or '—'} "
                     f"| {row['bucket'] or ''} | {title} |")

    lines += [
        "",
        "## 四、判断与风险",
        "",
        "- **事实**：信号命中 ≠ 该进主卷。三路信号各有边界：",
        "  - `semantic` 只认关键词，标题带「怎么/设置」但正文空洞也会命中；",
        "  - `structure` 只认「有图示块」，PPT 截图/信息图同样算，不等于有价值；",
        "  - `evidence` 只认原图+OCR 非空，纯展示图也会命中。",
        "- **已修正的两次假阳性（规则跑通但规则错）**：",
        "  ① 初版把 `keep_reason` 非空当历史信号 → 1274/1346 假放行（该字段绝大多数是",
        "  「LLM异常/推销/游戏攻略」弃权理由）；",
        "  ② 二版把人工 `confirm` 当「价值放行信号」→ 方向反了：confirm 是「同意当时判定」，",
        "  对照池 41 条 confirm 同意的全是 asset/keep / excluded/drop / review/hold，",
        "  无一同意进主卷。现人工结论一律作**排除项**，不进自动放行候选。",
        "- **判断**：高票数（≥3 票）且无人工结论者最值得优先放行；其中混音插件/说唱风格",
        "  等确有价值，但「周董MV彩蛋」「销售总结PPT」靠 structure 命中，需人工判定。",
        "  1 票多为纯语义关键词命中，风险高，不建议直接放行。",
        "- **落地建议**：只对「≥3 票且无人工结论」自动放行；有人工结论的",
        "  一律尊重人工；其余进人工队列。先备份 + 重建 + 双解释器自检，首投前定死。",
        "- **风险**：本报告不写库，零风险；落地时须逐条核对清单，不能按票数一刀切。",
        "",
    ]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写出：{OUT}")
    print(f"非core/keep {len(rows)} 条，保守口径命中 {len(flipped)} 条（人工裁定 {manual_hits} 条排除）")
    print("信号命中", dict(sig_count))
    print("票数分布", dict(sorted(votes.items())))
    print("可自动放行", dict(sorted(auto_votes.items())))
    print("原判定层", dict(by_layer))

    if args.json:
        jout = OUT.with_suffix(".json")
        payload = [{
            "uid": r["uid"], "native_id": r["native_id"], "title": r["title"],
            "layer": r["decision_layer"], "status": r["decision_status"],
            "bucket": r["bucket"], "hits": h, "verdict": r["verdict"],
        } for r, h, _ in flipped]
        jout.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON 已写出：{jout}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
