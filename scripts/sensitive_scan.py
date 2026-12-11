#!/usr/bin/env python
"""投 ima 前的敏感内容候选扫描（只读）。

只做三件事：
1. 从 items / summaries / transcripts 取标题、摘要、要点、价值、标签、正文；
2. 用确定性规则（正则 + 关键词）找疑似敏感片段；
3. 输出候选清单供人工过目。

严格约束：
- 数据库以 mode=ro 打开，不写任何表；
- 不修改云端 review_queue / decision；
- 命中只是"值得看一眼"，绝不是"内容有问题"的结论。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from core import store  # noqa: E402  进卷口径唯一来源（A17）

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "output"

# 严重度：high = 上传前务必人工确认；medium = 建议确认；low = 仅提示
# 每条命中都必须是可解释的：记录命中的字段名与原文片段，便于人工判断。
PATTERNS: list[tuple[str, str, str, re.Pattern[str]]] = [
    # 凭据 / 密钥：只显示掩码后的片段，避免报告本身泄露密钥
    ("密钥令牌", "high", "credential", re.compile(
        r"(?:api[_-]?key|access[_-]?token|secret[_-]?key|私钥)\s*[:：=]\s*\S{6,}|"
        r"\bsk-[A-Za-z0-9]{16,}\b|\bSCT[A-Za-z0-9]{20,}\b", re.I)),
    ("明文密码", "medium", "password", re.compile(
        r"(?:password|passwd|密码)\s*[:：=]\s*\S{6,}", re.I)),
    # 个人隐私
    ("手机号", "high", "privacy", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("身份证号", "high", "privacy", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("邮箱", "medium", "privacy", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b")),
    ("微信号QQ号", "medium", "privacy", re.compile(
        r"(?:微信|wx|weixin|qq)\s*[:：]?\s*[a-zA-Z][a-zA-Z0-9_-]{5,19}", re.I)),
    ("详细住址", "medium", "privacy", re.compile(
        r"(?:省|市|区|县)[一-龥]{2,8}(?:路|街|巷|大道)[一-龥0-9]{1,8}号|"
        r"[一-龥]{2,8}(?:小区|花园|公寓|新村)[一-龥0-9]{1,8}(?:号|栋|室)")),
    # 金融投资：承诺收益、内幕、杠杆类
    ("投资承诺", "high", "finance", re.compile(
        r"稳赚|保本|包赚|必涨|内幕消息|内幕交易|荐股|跟着买|翻倍收益|年化\d{2,}%|躺赚")),
    ("币圈杠杆", "medium", "finance", re.compile(
        r"合约爆仓|杠杆\d+倍|量化搬砖|空气币|杀猪盘")),
    # 医疗健康：疗效承诺、处方药剂量
    ("疗效承诺", "medium", "health", re.compile(
        r"根治|治愈率\d+|包治|特效药|祖传秘方|偏方治好|停药|自行服药")),
    ("处方药剂量", "medium", "health", re.compile(
        r"(?:处方药|抗生素|激素)\b.{0,30}\d+\s*(?:mg|毫升|片|粒)")),
    # 违法 / 灰产
    ("违法灰产", "high", "illegal", re.compile(
        r"赌博|博彩|色情(?:网站|内容|视频|资源|信息|产业|服务)|涉黄|成人网站|裸聊|约炮|卖淫|毒品|吸毒|诈骗|刷单|洗钱|"
        r"盗号|售卖外挂|外挂购买|提供外挂|翻墙|走私|枪支")),
    # "跑分"在数码圈是性能测试，只有和资金语境共现才算灰产；"破解版"单独列 medium
    ("资金跑分", "high", "illegal", re.compile(
        r"(?:银行卡|转账|收款|洗钱|冻卡).{0,20}跑分|跑分.{0,20}(?:银行卡|转账|收款|洗钱|冻卡)")),
    ("破解盗版", "medium", "piracy", re.compile(r"破解版|盗版资源|破解软件|激活码共享")),
    # 时政：只提示真正的时政信号，避免"香港旅游""政府客户"这类日常内容刷屏
    ("时政提示", "low", "political", re.compile(
        r"选举|抗议|游行|示威|政治|外交部|台独|港独|疆独|藏独|总统选|大选")),
    # 未成年人 + 社交/交友组合
    ("未成年人社交", "medium", "minor", re.compile(
        r"(?:小学生|初中生|未成年人|儿童).{0,20}(?:加微信|私聊|交友|联系方式)|"
        r"(?:加微信|私聊|交友).{0,20}(?:小学生|初中生|未成年人|儿童)")),
]

FIELDS = [
    ("title", "items", "title"),
    ("summary", "summaries", "summary"),
    ("points", "summaries", "points"),
    ("value", "summaries", "value"),
    ("tags", "summaries", "tags"),
    # load_rows 已把 polished 优先、text 兜底合并为 text
    ("text", "transcripts", "text"),
]

SEV_ORDER = {"high": 0, "medium": 1, "low": 2}


def mask_secret(s: str) -> str:
    """凭据类命中不完整回显，防止报告本身成为泄露源。"""
    s = re.sub(r"(sk-|SCT)[A-Za-z0-9]{16,}", lambda m: m.group(1) + "***(已掩码)", s)
    s = re.sub(r"(?:api[_-]?key|access[_-]?token|secret[_-]?key|password|passwd|密码)\s*[:：=]\s*\S+",
               lambda m: m.group(0).split(":", 1)[0].split("：", 1)[0].split("=", 1)[0] + ":***(已掩码)",
               s, flags=re.I)
    # 手机号 / 身份证也只保留前3后2，够人工定位即可
    s = re.sub(r"(?<!\d)(1[3-9]\d{9})(?!\d)", lambda m: m.group(1)[:3] + "****" + m.group(1)[-2:], s)
    s = re.sub(r"(?<!\d)(\d{17}[\dXx])(?!\d)", lambda m: m.group(1)[:4] + "**********" + m.group(1)[-3:], s)
    return s


def clean(s: object) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def snippet(text: str, start: int, end: int, width: int = 34) -> str:
    lo = max(0, start - width)
    hi = min(len(text), end + width)
    return ("…" if lo > 0 else "") + text[lo:hi] + ("…" if hi < len(text) else "")


def load_rows(limit: int = 0) -> list[dict]:
    uri = f"file:{DB.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    sql = f"""
        select i.uid, i.title, i.author, i.bucket, i.keep_status,
               s.summary, s.points, s.value, s.tags,
               coalesce(t.polished, t.text, '') as text
        from items i
        left join summaries s on s.uid = i.uid and s.status = 'ok'
        left join transcripts t on t.uid = i.uid
        where {store.in_volume_where('i')}
        order by i.uid
    """
    rows = [dict(r) for r in conn.execute(sql)]
    conn.close()
    return rows[:limit] if limit else rows


def scan(rows: list[dict]) -> tuple[list[dict], Counter]:
    results: list[dict] = []
    cat_count: Counter = Counter()
    for row in rows:
        hits: list[dict] = []
        for field, _table, *names in FIELDS:
            text = clean(row.get(names[0]) if names else row.get(field))
            if not text:
                continue
            # 正文很长，截断会漏命中；这里全量扫，但片段只回显命中附近
            for label, sev, cat, pat in PATTERNS:
                for m in pat.finditer(text):
                    hits.append({
                        "category": label,
                        "severity": sev,
                        "code": cat,
                        "field": field,
                        "snippet": mask_secret(snippet(text, m.start(), m.end())),
                    })
        if not hits:
            continue
        # 同一类别同一字段最多留 3 条，避免超长正文刷屏
        grouped: dict[tuple[str, str], int] = defaultdict(int)
        kept = []
        for h in sorted(hits, key=lambda x: (SEV_ORDER[x["severity"]], x["category"])):
            key = (h["category"], h["field"])
            if grouped[key] >= 3:
                continue
            grouped[key] += 1
            kept.append(h)
        sev = min((h["severity"] for h in kept), key=lambda s: SEV_ORDER[s])
        cats = sorted({h["category"] for h in kept})
        for c in cats:
            cat_count[c] += 1
        results.append({
            "uid": row["uid"],
            "title": clean(row.get("title"))[:120],
            "bucket": clean(row.get("bucket")),
            "severity": sev,
            "categories": cats,
            "hits": kept,
        })
    results.sort(key=lambda r: (SEV_ORDER[r["severity"]], r["uid"]))
    return results, cat_count


def render(results: list[dict], cat_count: Counter, total: int) -> str:
    sev_count = Counter(r["severity"] for r in results)
    lines = [
        "# 敏感内容候选清单（只读扫描）",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 扫描条目：{total}（已排除 keep_status=drop）",
        f"- 命中条目：{len(results)}（high {sev_count['high']} / medium {sev_count['medium']} / low {sev_count['low']}）",
        "- 说明：命中只代表\"值得人工看一眼\"，**不等于内容有问题**。规则会误报（如\"跑分\"在数码圈只是性能测试）。",
        "- 凭据、手机号、身份证号在报告中已掩码；原文仍留在本地库，未做任何改动。",
        "",
        "## 类别分布（同一条可多类）",
        "",
        "| 类别 | 条数 |",
        "|---|---:|",
    ]
    for cat, n in cat_count.most_common():
        lines.append(f"| {cat} | {n} |")
    lines += ["", "## 候选明细", ""]
    for i, r in enumerate(results, 1):
        lines += [
            f"### {i}. [{r['severity']}] {r['title'] or '(无标题)'}",
            "",
            f"- uid：`{r['uid']}`　分类：{r['bucket'] or '未归类'}　类别：{'、'.join(r['categories'])}",
        ]
        for h in r["hits"][:8]:
            lines.append(f"  - {h['category']}（{h['field']}）：{h['snippet']}")
        if len(r["hits"]) > 8:
            lines.append(f"  - …另有 {len(r['hits']) - 8} 处命中，见 JSON 明细")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只扫前 N 条（调试）")
    ap.add_argument("--min-severity", choices=["high", "medium", "low"], default="low",
                    help="报告只显示该严重度及以上，默认全部")
    args = ap.parse_args()

    rows = load_rows(args.limit)
    results, cat_count = scan(rows)
    floor = SEV_ORDER[args.min_severity]
    results = [r for r in results if SEV_ORDER[r["severity"]] <= floor]

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    OUT_DIR.mkdir(exist_ok=True)
    md_path = OUT_DIR / f"sensitive-scan-{stamp}.md"
    json_path = OUT_DIR / f"sensitive-scan-{stamp}.json"
    md_path.write_text(render(results, cat_count, len(rows)), encoding="utf-8")
    json_path.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "scanned": len(rows),
        "results": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    sev = Counter(r["severity"] for r in results)
    print(f"扫描 {len(rows)} 条，命中 {len(results)} 条 "
          f"(high {sev['high']} / medium {sev['medium']} / low {sev['low']})")
    print(f"报告：{md_path}")
    print(f"明细：{json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
