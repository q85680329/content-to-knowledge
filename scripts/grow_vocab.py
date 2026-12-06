# -*- coding: utf-8 -*-
"""统计生成「可增长词表」：config/domain_vocab.json。

思路（不靠人想词，靠库里的数据）：
  1. 取**已确定归类**的条目（base 分类 d_score ≥ 8）当种子，每类都有几百条
  2. 候选词 = 话题标签 + 模型标签（都是短词，不是从标题里切 n-gram，避免噪声）
  3. 一个词能进某领域，必须同时满足：
       - 出现 ≥ MIN_COUNT 次
       - 纯度 ≥ MIN_PURITY（该词出现在这个领域的占比）——防「教程」「推荐」这类泛词
       - 不在任何领域现有词表里（一词两主会让判定摇摆）
  4. 落盘到 config/domain_vocab.json，由 plan_structure.load_vocab_layer()
     在启动时并入 DOMAIN_KEYS。代码基线不动，可随时重生成/回退。

用法：
    python scripts/grow_vocab.py                 # dry-run 看候选
    python scripts/grow_vocab.py --apply         # 写 config/domain_vocab.json
    python scripts/grow_vocab.py --apply --reset # 从现有基线上重算（先清空数据层）
"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

import build_kb as bk  # noqa: E402
import plan_structure as ps  # noqa: E402
from core.textutil import extract_tags  # noqa: E402

VOCAB = ROOT / "config" / "domain_vocab.json"
MIN_COUNT = 4
MIN_PURITY = 0.75
SEED_SCORE = 8

# 泛词：跨领域都出现，不能当归类词（它们回答「是什么性质」，不是「属于哪个领域」）
GENERIC = {
    "教程", "教学", "技巧", "方法", "步骤", "分享", "推荐", "干货", "攻略", "指南",
    "知识", "科普", "日常", "记录", "生活", "实测", "测评", "合集", "保姆级",
    "手把手", "新手", "入门", "进阶", "原理", "案例", "经验", "避坑", "盘点",
    "必看", "收藏", "点赞", "关注", "抖音", "视频", "原创", "创作", "内容",
    "涨知识", "小技巧", "实用", "高效", "好用", "神器", "工具", "软件", "app",
    "提升自己", "抖音汽车", "抖出健康知识宝藏",
}

# 平台运营标签：是抖音的活动名/账号名，不是内容词。混进词表会把整卷拉歪
CAMPAIGN = ("新星计划", "创作者", "扶持", "征集", "挑战赛", "研究所", "实验室",
            "大赏", "大赛", "计划", "联盟", "上热门", "热点宝", "小助手",
            "今日分享", "有点东西", "流量", "涨粉")


def normalize(token: str) -> str:
    """统一写法：去空格、英文小写。

    「AI 工具」和「AI工具」在库里是同一个词，按两种写法各算一次会把
    count 拆半、纯度算歪，词表里也会出现两条互相冗余的项。
    """
    return token.replace(" ", "").replace("　", "").lower()


def tokens_of(row: dict, extra: dict) -> set[str]:
    """候选词：话题标签 + 模型标签。"""
    raw_tags = list(row["tags"]) + ps.model_tags(
        extra.get("tags") or "", row.get("media_kind") or "")
    raw_tags += extract_tags(row["title"] or "")
    out = set()
    for t in raw_tags:
        t = normalize((t or "").strip().strip("#"))
        if len(t) < 2 or len(t) > 12:
            continue
        if t.isdigit() or t in GENERIC:
            continue
        if any(word in t for word in CAMPAIGN):
            continue
        out.add(t)
    return out


def collect() -> tuple[dict[str, Counter], Counter]:
    rows = bk.load_rows()
    content = bk.load_content()
    per_domain: dict[str, Counter] = defaultdict(Counter)
    overall = Counter()
    seeds = 0
    for row in rows:
        extra = content.get(row.get("native_id") or "") or {}
        extra_tags = ps.model_tags(extra.get("tags") or "", row.get("media_kind") or "")
        cls = ps.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra_tags, media_kind=row.get("media_kind") or "",
        )
        if not cls["domains"] or cls["d_score"] < SEED_SCORE:
            continue
        seeds += 1
        domain = cls["domains"][0]
        toks = tokens_of(row, extra)
        per_domain[domain].update(toks)
        overall.update(toks)
    print(f"种子条目 {seeds}（d_score ≥ {SEED_SCORE}）\n")
    return per_domain, overall


def propose(per_domain: dict[str, Counter], overall: Counter) -> dict[str, list[str]]:
    existing = {w for words in ps.DOMAIN_KEYS.values() for w in words}
    out: dict[str, list[str]] = {}
    for domain, counter in per_domain.items():
        # ai 领域故意不增长：它的漏判不在「缺词」，而在工具名/新模型层出不穷，
        # 加词的唯一效果是把别处的设计/剪辑内容抢进 AI 卷（实测 14 条改判、
        # 收益 0）。真要补 AI 词，应该是白名单式的工具名评审，不是统计生成。
        if domain == "ai":
            continue
        picked = []
        for token, count in counter.most_common():
            if count < MIN_COUNT:
                break
            if token in existing or token in ps.INTENT_KEYS.get("learn", ()):
                continue
            purity = count / max(overall[token], 1)
            if purity < MIN_PURITY:
                continue
            # 「AI 工具 / AIGC / 人工智能」这类词对 ai 领域没有区分度：
            # ai 判定本来就靠它们打分，把它们再塞进 ai 词表，只会让
            # 「AI 海报设计」「AIGC 人物设计」从设计与影像被抢到 AI 卷。
            # 实测加词前 14 条设计内容因此改判，收益却是 0。
            if domain == "ai" and ("ai" in token or "aigc" in token or "智能" in token):
                continue
            picked.append(token)
            if len(picked) >= 25:
                break
        if picked:
            out[domain] = picked
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写入 config/domain_vocab.json")
    ap.add_argument("--reset", action="store_true", help="清空数据层后按当前基线重算")
    ap.add_argument("--show", type=int, default=12, help="每类展示的词数")
    args = ap.parse_args()

    per_domain, overall = collect()
    props = propose(per_domain, overall)

    total = 0
    for domain, words in sorted(props.items(), key=lambda kv: -len(kv[1])):
        total += len(words)
        cn = ps.DOMAIN_CN.get(domain, domain)
        print(f"[{cn}] {len(words)} 个候选")
        print("   " + "、".join(words[: args.show]))
    print(f"\n合计候选 {total} 个")

    if not args.apply:
        print("（dry-run，未写文件）")
        return 0

    old = {}
    if VOCAB.exists() and not args.reset:
        try:
            old = (json.loads(VOCAB.read_text(encoding="utf-8")).get("added") or {})
        except (json.JSONDecodeError, OSError):
            old = {}
    merged: dict[str, list[str]] = {}
    for domain, words in old.items():
        merged[domain] = list(dict.fromkeys([str(w) for w in words]))
    for domain, words in props.items():
        merged.setdefault(domain, [])
        merged[domain] = list(dict.fromkeys(merged[domain] + words))
    VOCAB.parent.mkdir(parents=True, exist_ok=True)
    VOCAB.write_text(
        json.dumps({"version": 1, "added": merged}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    added = sum(len(v) for v in merged.values())
    print(f"已写入 {VOCAB.relative_to(ROOT)}：{len(merged)} 个领域 / {added} 个词")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
