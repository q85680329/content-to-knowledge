#!/usr/bin/env python
"""模型兜底分类：关键词与模型标签都判不出领域时，让本地模型判一次。

为什么需要这一层
----------------
R27 给分类器加了「模型标签兜底」后，21-待归类 从 172 降到 107。剩下这 107 条
的标题和话题里**根本没有领域词**——「大连学区房 150 万选哪里」「它护味全价
冻干犬粮」「写材料用得上的精彩过渡句」，补多少词表都命中不了，因为它们属于
「宠物」「房产」这类**原框架里不存在的领域**，或者用的是「金二/汇文/申论」
这种圈内简称。

这一层只做兜底，不抢规则层的活：
- 规则层（关键词 + 模型标签）判得出的条目**一律不看模型**，对存量零回归；
- 只处理判不出的条目，且只收高置信度结论（默认 ≥0.7）；
- 结果写 config/state/model_classify.json（不是库），删文件即回退纯规则口径；
- 模型判 none（带货/垃圾/纯情绪）也记下来，避免每晚重复调用同一个模型。

用法
----
  python scripts/model_classify.py                # dry-run，只打印
  python scripts/model_classify.py --apply        # 写入缓存
  python scripts/model_classify.py --limit 200 --min-conf 0.7
  python scripts/model_classify.py --recheck      # 连已判过的也重判
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

import build_kb as bk  # noqa: E402
from core import schema_llm  # noqa: E402
import plan_structure as ps  # noqa: E402

HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"
CACHE = ps.MODEL_CLASSIFY_PATH
MIN_CONF = 0.7


def build_schema() -> dict:
    """领域枚举由 DOMAIN_KEYS 生成，词表加了新领域这里自动跟上。"""
    return {
        "type": "object",
        "properties": {
            "domain": {"type": "string",
                       "enum": list(ps.DOMAIN_KEYS) + ["none"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "reason": {"type": "string"},
        },
        "required": ["domain", "confidence", "reason"],
    }


def domain_menu() -> str:
    """给模型看的领域清单：中文名 + 一句边界说明，避免它凭名字猜。"""
    lines = []
    for key, words in ps.DOMAIN_KEYS.items():
        cn = ps.DOMAIN_CN.get(key, key)
        sample = "、".join(words[:6])
        lines.append(f"- {key}（{cn}）：例如 {sample}")
    return "\n".join(lines)


PROMPT = """把下面这条抖音收藏归到一个内容领域。只输出 JSON。

可选领域（键名必须严格照抄）：
{menu}

这条收藏：
标题：{title}
话题标签：{tags}
模型标签：{model_tags}
摘要：{summary}
画面文字：{ocr}

判定要求：
1. 看**内容讲的是什么**，不看平台话题（#抖音精选计划、#干货分享 这类运营标签没用）。
2. 只讲「怎么买到、多少钱、优惠」的带货内容、纯情绪文案、凑数空标题，
   一律给 domain="none"，不要硬塞一个领域。
3. 「怎么玩」的游戏内容给 game；「怎么调好」的软硬件设置给 hardware 或对应领域。
4. 学区房/买房/房价 → estate；养猫养狗/宠物用品/宠物健康 → pet；
   公文/申论/述职/竞聘/演讲稿/金句 → writing。
5. 领域只是「沾边」但主体不是它时，宁可按主体给，也不要给沾边的那个。
6. confidence 表示你的把握：主体明确 0.9；需要推测 0.6~0.7；拿不准 ≤0.5。
   **拿不准就给低分并说明原因，不要为了给出答案而抬高分数。**

容易混的几组，按这几条判：
- 桌面美化、壁纸、动态壁纸、皮肤、Rainmeter、桌面插件 → hardware，
  **不要因为软件名带「音乐」「网易云」就判 music**。
- 唱歌、演奏、编曲、混音、乐器、音箱耳机的**听感/调音** → music；
  音响均衡器在**车机里调**、讲的是车 → auto。
- 配料表、食品添加剂、食品安全、超市选购避坑 → health；
  做菜、探店、食谱 → food。
- 宠物用品带货（狗粮、猫砂）→ pet，不是 food、也不是购物。
- **时事新闻、政治评论、国际冲突 → none**（库里没有新闻领域，硬塞会污染影视卷）。
- **历史事件/人物/古籍讲解 → reading**；只有影视剧剧情解说才给 movie。
- 壁纸推荐即使标题里全是歌曲名、歌手名，也归 hardware（壁纸的名字不是内容）。

reason 用一句中文说明依据（提到标题或摘要里的具体词）。"""


def ollama_ok() -> bool:
    try:
        with urllib.request.urlopen(f"{HOST}/api/tags", timeout=5) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("models"))
    except Exception:  # noqa: BLE001  探活失败一律按不可用
        return False


# 强规则兜底：模型在两类内容上反复判错（实测各错 1 条），用确定性规则压住。
# 只在模型给出的领域上做**纠正或否决**，不额外判领域——规则层与模型的分工不变。
_DESKTOP_HINTS = ("壁纸", "wallpaper", "桌面", "rainmeter", "雨滴", "皮肤美化", "主题美化", "美化插件")
_SELF_CARE_HINTS = ("洗衣液", "沐浴露", "洗发水", "洗护", "牙膏", "柔顺剂", "纸巾", "洗手液")
_TUTORIAL_HINTS = ("教程", "diy", "自制", "制作", "教你", "怎么做")


def sanitize(domain: str, title: str, tag_text: str) -> tuple[str, str]:
    """返回 (最终领域, 否决/纠正理由)。理由非空说明模型结论被改过。"""
    bare = re.sub(r"\s+", "", title or "")
    # 凑数标题（「522集。」）：模型只能靠画面文字瞎猜，最多判个领域糊上去。
    # 这类本来就该留在待归类等人工，不让它占主卷位置。
    if len(bare) <= 5 and not (tag_text or "").strip():
        return "none", "强规则否决：空标题/凑数标题（≤5 字且无话题标签）"
    low = f"{title} {tag_text}".lower()
    # 壁纸/桌面美化：壁纸标题里常出现歌曲名、歌手名（SZA-SOS），模型据此判 music
    if domain == "music" and any(k in low for k in _DESKTOP_HINTS):
        return "hardware", "强规则纠正：桌面美化/壁纸主体属数码硬件"
    # 日化带货：洗衣液被模型按「茶花香型、冲泡」判成美食
    if any(k in low for k in _SELF_CARE_HINTS) and not any(k in low for k in _TUTORIAL_HINTS):
        return "none", "强规则否决：日化带货，无教程属性"
    return domain, ""


def load_cache() -> dict:
    try:
        raw = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "items": {}, "rejected": {}}
    raw.setdefault("items", {})
    raw.setdefault("rejected", {})
    raw["version"] = 1
    return raw


def save_cache(data: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CACHE)   # 原子替换：中途崩了不会留半个坏文件


def pending_rows(rows: list[dict], content: dict, cache: dict, recheck: bool) -> list[dict]:
    """挑出「规则层判不出、且还没被模型判过」的条目。"""
    out = []
    for row in rows:
        ex = content.get(row.get("native_id") or "") or {}
        extra = ps.model_tags(ex.get("tags") or "", row.get("media_kind") or "")
        cls = ps.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra, media_kind=row.get("media_kind") or "",
        )
        if cls["domains"]:
            continue
        uid = row.get("uid") or ""
        if not uid:
            continue
        if not recheck and (uid in cache["items"] or uid in cache["rejected"]):
            continue
        out.append({"row": row, "ex": ex, "model_tags": extra, "uid": uid})
    return out


def classify_one(item: dict) -> dict | None:
    row, ex = item["row"], item["ex"]
    prompt = PROMPT.format(
        menu=domain_menu(),
        title=(row.get("title") or "")[:120],
        tags="、".join(row.get("tags") or [])[:160],
        model_tags="、".join(item["model_tags"])[:120],
        summary=(ex.get("summary") or "")[:400],
        ocr=(ex.get("ocr") or "")[:300],
    )
    return schema_llm.chat_json(
        HOST, MODEL, prompt, build_schema(),
        timeout=90, num_predict=200, num_ctx=8192,
        task="model_classify",
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="模型兜底分类")
    ap.add_argument("--apply", action="store_true", help="写入缓存（默认 dry-run）")
    ap.add_argument("--limit", type=int, default=150, help="本轮最多判多少条")
    ap.add_argument("--min-conf", type=float, default=MIN_CONF, help="最低置信度")
    ap.add_argument("--recheck", action="store_true", help="连已判过的条目也重判")
    ap.add_argument("--uids", default="", help="只重判指定 uid（逗号分隔），用于单条纠偏")
    args = ap.parse_args()

    rows = bk.load_rows()
    content = bk.load_content()
    cache = load_cache()
    todo = pending_rows(rows, content, cache, args.recheck or bool(args.uids))
    if args.uids:
        wanted = {u.strip() for u in args.uids.split(",") if u.strip()}
        todo = [t for t in todo if t["uid"] in wanted]
        print(f"指定 uid 重判：命中 {len(todo)}/{len(wanted)} 条")

    print(f"规则层判不出：{len(todo)} 条（已判过的不重判）")
    if not todo:
        print("没有需要模型兜底的条目")
        return 0
    if not ollama_ok():
        print("⚠ ollama 不可达，本轮跳过（不写缓存）")
        return 0

    todo = todo[: args.limit]
    print(f"本轮判定 {len(todo)} 条，最低置信度 {args.min_conf}\n")

    accepted = rejected = unknown = 0
    for index, item in enumerate(todo, 1):
        t0 = time.monotonic()
        try:
            result = classify_one(item)
        except Exception as exc:  # noqa: BLE001  单条异常不废整批
            print(f"  ! 异常 {type(exc).__name__}: {item['row'].get('title','')[:30]}")
            unknown += 1
            continue
        cost = time.monotonic() - t0
        uid = item["uid"]
        title = (item["row"].get("title") or "")[:34]
        domain = (result or {}).get("domain") or "none"
        try:
            conf = float((result or {}).get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        reason = str((result or {}).get("reason") or "")[:60]

        if not result:
            # 模型无输出：不写任何结论，下次还会再判（宁可重试，不可瞎记）
            unknown += 1
            print(f"  ? [{index}/{len(todo)}] {cost:.0f}s 无输出 | {title}")
            continue
        # 强规则纠正/否决（壁纸→硬件、日化带货→none），理由进缓存留痕
        domain, veto = sanitize(domain, item["row"].get("title") or "",
                                " ".join(item["row"].get("tags") or []))
        if veto:
            reason = f"{veto}｜{reason}"[:80]
        if domain in ps.DOMAIN_KEYS and conf >= args.min_conf:
            accepted += 1
            cache["items"][uid] = {
                "domain": domain,
                "confidence": round(conf, 2),
                "reason": reason,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            cache["rejected"].pop(uid, None)
            print(f"  ✓ [{index}/{len(todo)}] {cost:.0f}s {ps.DOMAIN_CN.get(domain, domain)}"
                  f"({conf:.2f}) | {title} | {reason}")
        else:
            rejected += 1
            cache["rejected"][uid] = {
                "domain": domain,
                "confidence": round(conf, 2),
                "reason": reason,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            cache["items"].pop(uid, None)
            print(f"  - [{index}/{len(todo)}] {cost:.0f}s 不收({domain} {conf:.2f}) | {title} | {reason}")
        if args.apply:
            save_cache(cache)   # 每条落盘：中途崩了不白跑

    print(f"\n完成：收录 {accepted}，判 none/低置信 {rejected}，无输出 {unknown}")
    if args.apply:
        save_cache(cache)
        print(f"缓存已写入 {CACHE.relative_to(ROOT)}（收录合计 {len(cache['items'])} 条）")
    else:
        print("dry-run：未写缓存（加 --apply 生效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
