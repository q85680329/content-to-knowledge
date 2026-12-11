#!/usr/bin/env python
"""bge-m3 零样本分类：给「规则+模型标签都判不出」的条目判领域。

为什么用描述句而非领域单词（参考 sentence-transformers / BERTopic zero-shot）：
  「情感」这个词向量离「古风文案 苍天不解人情暖」很远；但一句
  「情感语录、古风文案、人生感悟」的描述就落在同一语义区。实测 24 条
  待归类里，旧 22 域硬套置信度 0.40-0.58（错配），新四类 0.53-0.75。

边界（严格遵守，别越）：
- 只处理 bk.classify_item_with_fallback() 判不出领域的条目——存量零回归；
- 词表空的新领域只靠这里写缓存；删缓存即回退纯规则口径；
- 不写库、不改 decide()、POLICY_VERSION、四态；只更新 model_classify.json；
- 与 model_classify.py 共用同一个缓存文件与字段结构（domain/confidence/reason）。

用法：
  python scripts/classify_bge.py            # dry-run，只打印
  python scripts/classify_bge.py --apply    # 写入缓存
  python scripts/classify_bge.py --min 0.45 --gap 0.01
      # 门槛默认值故意压低：bge-m3 中文短文本绝对分普遍 0.4-0.6，
      # 用 0.55 会把「relens 软件→ai 0.575 vs hardware 0.559」这类
      # 明显有归属的也弃掉。留待归类对用户 = 没分类，代价更大。
      # 置信度原样写进缓存 reason，可随时按门槛复核。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import build_kb as bk  # noqa: E402
import plan_structure as ps  # noqa: E402

HOST = "http://127.0.0.1:11434"
MODEL = "bge-m3"
CACHE = ps.MODEL_CLASSIFY_PATH

# 全部领域的描述句：新四类 + 旧 22 类。旧类也在列是为了让 bge 有机会
# 纠正「其实能归到旧领域」的条目（例如气象科普→健康），但只有当前
# 判不出的条目才会走到这里，所以不会抢规则层的活。
DOMAIN_DESC = {
    "music": "音乐、乐器演奏、唱歌、编曲、乐理、声乐教学",
    "ai": "人工智能工具、AI 软件、编程、提示词、效率工具、网站推荐",
    "hardware": "电脑硬件、手机、数码设备、装机、系统设置、软件推荐",
    "design": "设计、摄影、修图、排版、配色、审美、字体",
    "video": "视频剪辑、拍摄、运镜、调色、剪映",
    "fashion": "穿搭、美妆、护肤、发型、饰品挂件、送礼好物",
    "home": "家居、收纳、清洁、家电、居家好物、生活小妙招",
    "food": "美食、探店、食谱、做饭、咖啡奶茶",
    "auto": "汽车、车主、驾驶、改装、新能源车",
    "outdoor": "露营、徒步、旅行、户外、景点",
    "fitness": "健身、减脂、增肌、体态、瑜伽、跑步",
    "business": "副业、创业、职场、销售、学历提升、考试、股票投资、商业",
    "game": "电子游戏、游戏攻略、主机、手游",
    "sports": "足球篮球等真实体育赛事、球员、球迷、比赛",
    "movie": "电影、影视、纪录片、动漫、剧集解说",
    "reading": "读书、书单、文学、诗词、历史、古文",
    "craft": "手工、编织、针线、文玩、手串、手作",
    "health": "健康、医学、养生、心理、育儿、宝宝、科普",
    "fixit": "维修、五金、水电、家装工具、修东西",
    "pet": "宠物、猫狗、猫粮狗粮、养猫养狗",
    "estate": "房产、买房、学区房、装修房子",
    "writing": "写作、文案、写材料、公文、过渡句",
    "emotion": "情感语录、古风文案、人生感悟、心情随想、情感故事",
    "info": "时事资讯、国家大事、阅兵、爱国、社会新闻、人物纪录片",
    "fun": "搞笑段子、情侣日常、趣味萌物、玩梗、娱乐互动",
    "taste": "审美趣味、艺术鉴赏、颓废美学、小众文化、收藏癖好",
}


def embed(texts: list[str]) -> list[list[float]]:
    data = json.dumps({"model": MODEL, "input": texts}).encode()
    req = urllib.request.Request(f"{HOST}/api/embed", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["embeddings"]


def cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b)) / (
        (sum(x * x for x in a) ** 0.5) * (sum(y * y for y in b) ** 0.5) or 1
    )


def pick_pending() -> list[dict]:
    rows = bk.load_rows()
    for r in rows:
        bk.clean_row(r)
    content = bk.load_content()
    out = []
    for r in rows:
        if not (r.get("decision_layer") == "core" and r.get("decision_status") == "keep"):
            continue
        tags = bk.model_tags((content.get(r.get("native_id") or "") or {}).get("tags") or "",
                             r.get("media_kind") or "")
        cls = bk.classify_item_with_fallback(
            r["title"], desc=r["desc"], tags=r["tags"], extra_tags=tags,
            media_kind=r.get("media_kind") or "", uid=r.get("uid") or "")
        if not cls["domains"]:
            out.append({"uid": r["uid"], "title": r["title"], "desc": r["desc"], "tags": tags})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min", type=float, default=0.45)
    ap.add_argument("--gap", type=float, default=0.01)
    args = ap.parse_args()

    pending = pick_pending()
    if not pending:
        print("没有判不出领域的条目，无需处理")
        return 0
    print(f"待分类 {len(pending)} 条（现码判不出的）")

    labels = [k for k in DOMAIN_DESC if k in ps.DOMAIN_KEYS]
    vecs = embed([p["title"] for p in pending] + [DOMAIN_DESC[k] for k in labels])
    tvecs, dvecs = vecs[:len(pending)], vecs[len(pending):]

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    accepted, rejected = [], []
    raw = {}
    if CACHE.exists():
        raw = json.loads(CACHE.read_text(encoding="utf-8"))
    items = raw.setdefault("items", {})
    rej = raw.setdefault("rejected", {})

    for p, tv in zip(pending, tvecs):
        ranked = sorted(((cos(tv, dv), k) for k, dv in zip(labels, dvecs)), reverse=True)
        score, domain = ranked[0]
        second = ranked[1][0] if len(ranked) > 1 else 0.0
        ok = score >= args.min and (score - second) >= args.gap
        line = f"  {p['title'][:44]}  → {domain} ({score:.3f}, 次 {ranked[1][1]}={second:.3f}) {'OK' if ok else '弃'}"
        if ok:
            accepted.append(line)
            record = {"domain": domain, "confidence": round(score, 3),
                      "reason": f"bge-m3 零样本：置信 {score:.3f}，次高分 {second:.3f}，描述句语义匹配",
                      "at": now, "by": "bge-m3"}
            if args.apply:
                items[p["uid"]] = record
                rej.pop(p["uid"], None)
        else:
            rejected.append(line)
            if args.apply:
                rej[p["uid"]] = {"domain": "none", "confidence": round(score, 3),
                                 "reason": f"bge-m3 置信不足或差距过小：{score:.3f} vs {second:.3f}",
                                 "at": now, "by": "bge-m3"}
                items.pop(p["uid"], None)

    print("\n收下：")
    for line in accepted:
        print(line)
    print("\n弃权：")
    for line in rejected:
        print(line)
    print(f"\n收 {len(accepted)} / 弃 {len(rejected)}，门槛 {args.min}")

    if args.apply:
        raw["version"] = raw.get("version", 1)
        CACHE.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        ps.reload_model_classify()
        print(f"已写入 {CACHE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
