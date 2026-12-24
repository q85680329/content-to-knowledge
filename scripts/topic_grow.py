#!/usr/bin/env python
"""自生长：主题（簇）的建立、归属判定与综述产出（Q109）。

设计前提（2026-12-05 调研 Mem0 / Graphiti / Letta / ReMe / EverOS 后的结论）：
本项目已经是「Markdown 事实源 + SQLite 索引」的形态，不引入新的记忆引擎，
缺的是**自动增量维护闭环**。本脚本补的就是这一段：

  条目 → 归属判定 → 主题簇 → 综述卷 → ima

三层归属来源，代价递增、可替换：

1. **基线归属（零成本）**：复用 build_kb 的 `classify()`——它按标签/标题/
   描述给每个条目打领域与用途分。已有主题直接命中，不花一次 LLM。
2. **LLM 判定（按需）**：基线判不出、或分值打平的条目才送 LLM。
   LLM 可以判定归属，也可以**提出新主题**——这就是「生长」本身。
3. **人工校正**：LLM 判定写进 `topic_entries`，人工改 `topics.name` 后
   旧名进 `aliases`，旧引用仍能命中（手机端收藏的链接不会因为改名而失效）。

产出：
- `topics` / `topic_entries` 两张表（schema v4，见 core/store.py）
- 综述卷 markdown 交给 build_kb 生成，落到 ima 的 `10 综述与简报` 夹

命令：
  seed     预置主题（幂等，只补不删）
  assign   归属判定（默认只处理基线判不出的）
  status   看当前主题与覆盖情况
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.llm_json import parse_llm_json  # noqa: E402
from core import store  # noqa: E402
from plan_structure import DOMAIN_GROUP, classify  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"

# 预置主题：从 build_kb 的分类体系长出来，再补几条细粒度的。
# keywords 是给 LLM 判定用的提示词，不是硬匹配规则。
SEED_TOPICS: list[dict] = [
    {"name": "AI 与效率", "keywords": "AI,大模型,提示词,Agent,自动化,效率工具,Skill,Claude,GPT,工作流",
     "desc": "AI 工具、模型用法、提示词工程与自动化工作流"},
    {"name": "音乐与乐器", "keywords": "混音,插件,乐器,编曲,录音,吉他,钢琴,母带,音频",
     "desc": "音乐制作、乐器演奏与音频技术"},
    {"name": "数码与工具", "keywords": "硬件,组装,网络,路由,数码,电脑,系统优化,软件技巧",
     "desc": "数码硬件、装机调试与工具软件技巧"},
    {"name": "购物与种草", "keywords": "好物,推荐,开箱,选购,平替,踩坑",
     "desc": "商品选购、开箱体验与消费决策"},
    {"name": "设计与影像", "keywords": "设计,排版,配色,修图,字体,视觉,摄影",
     "desc": "视觉设计、修图与影像创作"},
    {"name": "生活与形象", "keywords": "穿搭,护肤,护肤,造型,家居,好物,发型",
     "desc": "个人形象、穿搭护肤与日常生活"},
    {"name": "户外与出行", "keywords": "露营,徒步,装备,旅行,户外,自驾",
     "desc": "户外装备、露营与出行经验"},
    {"name": "影视与读书", "keywords": "电影,剧集,书,小说,文学,观影,阅读",
     "desc": "影视鉴赏与读书笔记"},
    {"name": "体育与竞技", "keywords": "健身,运动,篮球,足球,电竞,游戏,赛事",
     "desc": "体育运动、健身训练与竞技内容"},
    {"name": "知识管理", "keywords": "笔记,知识库,整理,方法论,笔记法,稍后读",
     "desc": "个人知识管理与信息整理方法"},
    # R24（2026-12-06）：新开的两个生活领域要与综述主题对齐，
    # 否则这两组的条目在综述卷里没有落点（_topic_of 会返回 None 直接跳过）。
    {"name": "健康与育儿", "keywords": "健康,用药,体检,就医,养生,育儿,宝宝,儿科,辅食",
     "desc": "健康科普、用药就医与育儿早教"},
    {"name": "家居维修", "keywords": "维修,五金,水管,电路,门窗,瓷砖,拆装,工具",
     "desc": "家居维修、五金工具与水电改造"},
    # R32（2026-12-14）：微信收藏里的两大块——PPT/演示/办公模板，以及饮料/快消/
    # 零售行业分析。前者原可归「设计与影像」但太杂，后者原先大面积判不出。
    # 用主题标签承载「办公」「商业」的可见分类，不动 ima 卷夹（删不掉）。
    {"name": "办公与演示", "keywords": "PPT,演示,模板,述职,汇报,幻灯片,版式,排版,WPS,Excel,文档,办公,封面",
     "desc": "PPT 模板、演示文稿、办公文档与排版设计"},
    {"name": "商业与零售", "keywords": "饮料,快消,零售,商超,经销商,渠道,品牌,营销,市场,财报,门店,终端,年报,大盘",
     "desc": "消费品、饮料快消、零售行业分析与商业经营"},
]

ASSIGN_PROMPT = """判断这条收藏属于哪些主题，或是否值得开一个新主题。

已有主题：
{topics}

这条收藏：
标题：{title}
作者：{author}
标签：{tags}
内容摘要：{summary}
画面文字：{ocr}

输出 JSON（不要围栏不要解释）：
{{"topics": ["主题名"], "new_topic": null, "score": 0-10, "reason": "一句话"}}
- topics：从已有主题里选 1-2 个最贴的；都不贴就给空数组。
- new_topic：确实没有合适主题、且这条内容自成一类时才给
  {{"name":"新主题名","keywords":"关键词1,关键词2"}}；否则给 null。
  不要为一条内容就开新主题，宁可归到最接近的。
- score：这条内容的信息价值 0-10。
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)
    return conn


def seed(conn: sqlite3.Connection) -> int:
    """预置主题。幂等：已存在就补 keywords/desc，不改 id。"""
    added = 0
    now = store.utc_now()
    for t in SEED_TOPICS:
        row = conn.execute("select id from topics where name=?", (t["name"],)).fetchone()
        if row:
            conn.execute(
                "update topics set keywords=?, desc=? where id=?",
                (t["keywords"], t["desc"], row["id"]),
            )
            continue
        conn.execute(
            "insert into topics(name, aliases, keywords, desc, entry_count,"
            " created_at, last_seen) values (?, '', ?, ?, 0, ?, '')",
            (t["name"], t["keywords"], t["desc"], now),
        )
        added += 1
    conn.commit()
    return added


def load_topics(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "select id, name, aliases, keywords, desc from topics order by id"
    ).fetchall()
    return [dict(r) for r in rows]


def topic_lines(topics: list[dict]) -> str:
    out = []
    for t in topics:
        alias = f"（旧名：{t['aliases']}）" if t["aliases"] else ""
        out.append(f"- {t['name']}{alias}：{t['desc']}；关键词 {t['keywords']}")
    return "\n".join(out)


def find_topic(topics: list[dict], name: str) -> dict | None:
    """按名字找主题，兼容旧名/别名。"""
    key = (name or "").strip()
    if not key:
        return None
    for t in topics:
        if t["name"] == key:
            return t
    for t in topics:
        aliases = [a.strip() for a in (t["aliases"] or "").split(",") if a.strip()]
        if key in aliases:
            return t
    return None


def ensure_topic(conn: sqlite3.Connection, topics: list[dict], name: str,
                 keywords: str = "") -> dict:
    """拿到或新建一个主题。新建时记进 topics 并回填本地列表。"""
    hit = find_topic(topics, name)
    if hit:
        return hit
    now = store.utc_now()
    cur = conn.execute(
        "insert into topics(name, aliases, keywords, desc, entry_count,"
        " created_at, last_seen) values (?, '', ?, '', 0, ?, '')",
        (name, keywords, now),
    )
    conn.commit()
    row = conn.execute("select id, name, aliases, keywords, desc from topics where id=?",
                        (cur.lastrowid,)).fetchone()
    new = dict(row)
    topics.append(new)
    print(f"  + 新主题「{name}」")
    return new


def call_llm(topics: list[dict], item: dict) -> dict | None:
    payload = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": ASSIGN_PROMPT.format(
                topics=topic_lines(topics),
                title=(item.get("title") or "")[:120],
                author=(item.get("author") or "")[:40] or "（未知）",
                tags=(item.get("tags") or "")[:120] or "（无）",
                summary=(item.get("summary") or "")[:400] or "（无）",
                ocr=(item.get("ocr") or "")[:400] or "（无）",
            ),
        }],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0.1, "num_predict": 200, "num_ctx": 4096},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        data = json.loads(response.read().decode("utf-8"))
    return parse_llm_json((data.get("message") or {}).get("content", "") or "")


def load_items(conn: sqlite3.Connection) -> list[dict]:
    """取保留的条目（图文/视频都算），带上判定需要的信号。"""
    rows = conn.execute(
        "select i.uid, i.native_id, i.title, i.author, i.media_kind, i.ocr_text,"
        " (select s.tags from summaries s where s.uid = i.uid and s.status='ok') as tags,"
        " (select s.summary from summaries s where s.uid = i.uid and s.status='ok') as summary"
        " from items i where " + store.in_volume_where('i')
        + " order by i.uid"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = d.get("tags") or ""
        d["summary"] = d.get("summary") or ""
        d["ocr"] = (d.get("ocr_text") or "").strip()
        out.append(d)
    return out


def baseline_topic(item: dict, topics: list[dict]) -> tuple[dict | None, float]:
    """零成本归属：用 build_kb 的领域判定映射到主题。

    返回 (主题, 置信度)。置信度 < 阈值说明这条值得送 LLM 复核。
    """
    row = {
        "title": item.get("title") or "",
        "desc": item.get("title") or "",
        "tags": [t for t in (item.get("tags") or "").split(",") if t],
    }
    cls = classify(row)
    domains = cls.get("domains") or []
    # 用途判为「买」的条目归「购物与种草」——与 build_kb 的口径一致：
    # 只有真购物才进 17 夹，工具测评/素材模板仍跟领域走。
    if cls.get("intent") == "buy":
        topic = find_topic(topics, "购物与种草")
        if topic:
            return topic, 0.9
    if not domains:
        return None, 0.0
    group = DOMAIN_GROUP.get(domains[0], "")
    name = {
        "AI与效率": "AI 与效率", "音乐乐器": "音乐与乐器",
        "数码与工具": "数码与工具", "设计与影像": "设计与影像",
        "生活与形象": "生活与形象", "户外与出行": "户外与出行",
        "影视与读书": "影视与读书", "体育与竞技": "体育与竞技",
        "健康与育儿": "健康与育儿", "家居维修": "家居维修",
    }.get(group)
    if not name:
        return None, 0.0
    topic = find_topic(topics, name)
    if not topic:
        return None, 0.0
    return topic, float(cls.get("d_score") or 0) / 3.0


# R282（2026-12-20）：主题归属每 5 分钟跑一次，库里有 3 条「图片收藏 /
# 无效链接」条目既无正文也无 OCR，LLM 每次都返回空 → 每轮白烧 3 次推理，
# 且永远停在「未归属 3」。它们不是判不出，而是**根本没有可判的文本**。
# 这些标记来自 summaries 自己对无效转录的描述（静态文案，不是业务判据）。
_NO_SIGNAL_MARKERS = (
    "图片收藏", "图片占位", "无效转录", "无效链接", "无效内容", "无效数据",
    "占位符", "未提取到", "未取得文章正文", "仅包含一张图片",
)


def _text_has_signal(value: object) -> bool:
    """单个文本字段是否含可判内容：排除空值、纯链接、无效转录占位文案。"""
    s = str(value or "").strip()
    if not s or s.lower().startswith(("http://", "https://")):
        return False
    return not any(marker in s for marker in _NO_SIGNAL_MARKERS)


def has_assignable_signal(item: dict) -> bool:
    """是否值得送 LLM 判主题。四个信号全空/全是占位文案 → 不送。

    注意放在 baseline 之后：规则层能判的条目仍按基线归属，不受此限制。
    """
    return any(_text_has_signal(item.get(k)) for k in ("title", "tags", "summary", "ocr"))


def pending_assignable_count(conn: sqlite3.Connection) -> int:
    """真正还能被归属的条目数——与 assign() 同源的待办口径（R320）。

    条件与 assign() 逐条一致：进卷（load_items）+ 未归属 +（基线可命中
    或 has_assignable_signal）。排除 R282 无文本信号条目，它们既不会被基线
    命中、送 LLM 也必定空返；计入待办只会让守护每 5 分钟刷「N 批无进展」。
    算数与判据均来自本模块，守护只调用此函数，不再另写第二遍过滤条件。
    """
    assigned = {r["uid"] for r in conn.execute("select uid from topic_entries")}
    topics = load_topics(conn)
    count = 0
    for item in load_items(conn):
        if item["uid"] in assigned:
            continue
        topic, conf = baseline_topic(item, topics)
        if (topic and conf >= 0.5) or has_assignable_signal(item):
            count += 1
    return count


def assign(conn: sqlite3.Connection, *, limit: int = 0, use_llm: bool = True,
           force: bool = False) -> dict:
    topics = load_topics(conn)
    items = load_items(conn)
    # 先清掉已 drop 条目的旧归属：assign 只给「没归属过的条目」写，
    # 被丢弃的条目不会被重处理，但旧归属还在——综述卷的索引会照样把它列出来。
    purged = purge_dropped(conn)
    if purged:
        print(f"已清理 {purged} 条已 drop 条目的主题归属")
    assigned = {r["uid"] for r in conn.execute("select uid from topic_entries")}

    stats = {"baseline": 0, "llm": 0, "new_topic": 0, "unassigned": 0, "failed": 0}
    llm_used = 0
    for item in items:
        uid = item["uid"]
        if uid in assigned and not force:
            continue
        topic, conf = baseline_topic(item, topics)
        if topic and conf >= 0.5:
            conn.execute(
                "insert into topic_entries(uid, topic_id, score, reason, assigned_at)"
                " values (?, ?, ?, ?, ?)"
                " on conflict(uid) do update set topic_id=excluded.topic_id,"
                " score=excluded.score, reason=excluded.reason,"
                " assigned_at=excluded.assigned_at",
                (uid, topic["id"], conf, "基线：领域判定命中", store.utc_now()),
            )
            stats["baseline"] += 1
            continue
        # R282：无文本信号就别送 LLM——实测这 3 条每轮必定空返，白烧积分。
        if not has_assignable_signal(item):
            stats["unassigned"] += 1
            continue
        if not use_llm:
            stats["unassigned"] += 1
            continue
        if limit and llm_used >= limit:
            stats["unassigned"] += 1
            continue
        llm_used += 1
        try:
            result = call_llm(topics, item)
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            print(f"  ? {(item.get('title') or '')[:30]} → LLM 失败 {type(exc).__name__}")
            continue
        if not result:
            stats["failed"] += 1
            continue
        names = result.get("topics") or []
        new_topic = result.get("new_topic") or {}
        if isinstance(new_topic, str):
            new_topic = {"name": new_topic}
        if new_topic.get("name"):
            t = ensure_topic(conn, topics, str(new_topic["name"]).strip(),
                             str(new_topic.get("keywords") or ""))
            names.append(t["name"])
            stats["new_topic"] += 1
        chosen = [find_topic(topics, str(n)) for n in names]
        chosen = [t for t in chosen if t]
        if not chosen:
            stats["unassigned"] += 1
            continue
        score = float(result.get("score") or 0) / 10.0
        reason = str(result.get("reason") or "")[:120]
        for t in chosen:
            conn.execute(
                "insert into topic_entries(uid, topic_id, score, reason, assigned_at)"
                " values (?, ?, ?, ?, ?)"
                " on conflict(uid) do update set topic_id=excluded.topic_id,"
                " score=excluded.score, reason=excluded.reason,"
                " assigned_at=excluded.assigned_at",
                (uid, t["id"], score, reason, store.utc_now()),
            )
        stats["llm"] += 1
    conn.commit()

    # 主题计数与最后出现时间
    for t in topics:
        n = conn.execute(
            "select count(*) from topic_entries where topic_id=?", (t["id"],)
        ).fetchone()[0]
        last = conn.execute(
            "select max(assigned_at) from topic_entries where topic_id=?", (t["id"],)
        ).fetchone()[0] or ""
        conn.execute("update topics set entry_count=?, last_seen=? where id=?",
                     (n, last, t["id"]))
    conn.commit()
    return stats


OVERVIEW_PROMPT = """你是个人知识库的编辑，为这个主题写一段综述。

主题：{name}
主题说明：{desc}
条目数：{count}
标签分布：{tags}

条目样例（标题｜标签｜摘要首句）：
{samples}

写一段 200-400 字的综述，说明这个主题下收藏了什么、有哪些主线、值得注意的坑。
要求：只用给定材料里的信息，不要编造；不要逐条复述；用中文；直接输出正文，
不要标题、不要列表、不要markdown 标记。
"""


def call_overview_llm(topic: dict, count: int, tag_dist: str, samples: str) -> str | None:
    payload = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": OVERVIEW_PROMPT.format(
                name=topic["name"], desc=topic["desc"], count=count,
                tags=tag_dist, samples=samples,
            ),
        }],
        "stream": False,
        "think": False,
        # 2026-12-06 R33：与同脚本 call_llm 统一为 0.1（体检 F1）。
        # 综述要求「只用给定材料、不编造」，更低的采样温度更贴合，也便于复现排查。
        "options": {"temperature": 0.1, "num_predict": 700, "num_ctx": 8192},
    }
    request = urllib.request.Request(
        f"{HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        data = json.loads(response.read().decode("utf-8"))
    text = (data.get("message") or {}).get("content", "") or ""
    text = text.strip()
    return text or None


def rule_overview(topic: dict, count: int, tag_dist: str, authors: list[tuple[str, int]]) -> str:
    """规则降级：模型挂了也要出稿，不能断更。"""
    lines = [f"本主题收录 {count} 条收藏。"]
    if tag_dist:
        lines.append(f"主要涉及：{tag_dist}。")
    if authors:
        top = "、".join(f"{name}（{n} 条）" for name, n in authors[:5])
        lines.append(f"贡献最多的作者：{top}。")
    lines.append("（本段为规则生成的占位综述，模型不可用时用于保证不断更。）")
    return "\n\n".join(lines)


def topic_samples(conn: sqlite3.Connection, topic_id: int, limit: int = 24) -> tuple[str, str, list[tuple[str, int]]]:
    """取主题下的标签分布、作者分布与条目样例，供综述生成用。

    【2026-12-10 体检修复】只采样进卷条目：excluded/drop 的旧归属还在
    topic_entries（purge 只看 keep_status 快照，漏掉 keep_status=keep 的
    excluded 游戏），会把已排除的游戏攻略写进综述。用 in_volume_where 唯一
    判据（与 load_items 同口径），层态才是权威，不看采集期 keep_status。
    """
    rows = conn.execute(
        "select i.title, i.author, i.ocr_text,"
        " (select s.tags from summaries s where s.uid = i.uid and s.status='ok') as tags,"
        " (select s.summary from summaries s where s.uid = i.uid and s.status='ok') as summary"
        " from topic_entries e join items i on i.uid = e.uid"
        " where e.topic_id = ? and " + store.in_volume_where("i")
        + " order by e.assigned_at desc, i.uid",
        (topic_id,),
    ).fetchall()

    tag_count: dict[str, int] = {}
    author_count: dict[str, int] = {}
    samples: list[str] = []
    for r in rows:
        for t in (r["tags"] or "").split(","):
            t = t.strip()
            if t:
                tag_count[t] = tag_count.get(t, 0) + 1
        a = (r["author"] or "").strip()
        if a:
            author_count[a] = author_count.get(a, 0) + 1
        if len(samples) < limit:
            summary = (r["summary"] or "").strip().split("\n")[0][:80]
            head = (r["ocr_text"] or "").strip().split("\n")[0][:80]
            samples.append(
                f"{(r['title'] or '')[:60]}｜{(r['tags'] or '')[:40]}｜{summary or head or '（无摘要）'}"
            )
    tag_dist = "、".join(f"{k}({v})" for k, v in
                         sorted(tag_count.items(), key=lambda kv: -kv[1])[:12])
    authors = sorted(author_count.items(), key=lambda kv: -kv[1])
    return tag_dist, authors, samples


def generate_overviews(conn: sqlite3.Connection, *, force: bool = False) -> dict:
    """为每个主题生成综述，存进 app_state 供 build_kb 读取。

    只在主题条目数变化时重写——否则守护每轮都重生成 10 篇综述，
    白烧 10 次 LLM 调用，还会让卷内容无意义地抖动。
    """
    stats = {"llm": 0, "rule": 0, "skipped": 0}
    for t in load_topics(conn):
        # 与 topic_samples 同口径：只数进卷条目（见该函数 2026-12-10 注）。
        # 否则综述开头「收录 N 条」含已排除条目，而下采样已排除，数字自相矛盾。
        n = conn.execute(
            "select count(*) from topic_entries e join items i on i.uid = e.uid"
            " where e.topic_id = ? and " + store.in_volume_where("i"),
            (t["id"],),
        ).fetchone()[0]
        if n == 0:
            continue
        key = f"topic_overview:{t['name']}"
        count_key = f"topic_overview_count:{t['name']}"
        seen = store.get_app_state(conn, count_key)
        if not force and seen is not None and str(n) == seen \
                and store.get_app_state(conn, key):
            stats["skipped"] += 1
            continue
        tag_dist, authors, samples = topic_samples(conn, t["id"])
        text = None
        try:
            text = call_overview_llm(t, n, tag_dist, "\n".join(samples))
        except Exception:  # noqa: BLE001
            text = None
        if text:
            stats["llm"] += 1
        else:
            text = rule_overview(t, n, tag_dist, authors)
            stats["rule"] += 1
        store.set_app_state(conn, key, text)
        store.set_app_state(conn, count_key, str(n))
        print(f"  ✓ {t['name']}（{n} 条）"
              + ("LLM 综述" if stats["llm"] else "规则降级综述"))
    return stats


def purge_dropped(conn) -> int:
    """清掉已 drop 条目的主题归属，并重算主题计数。

    为什么必须清：assign 只给「没归属过的条目」写 topic_entries，已 drop 的
    条目不会被重新处理，但它的旧归属还在——于是被丢弃的游戏攻略照样出现在
    「综述与简报」的全量索引里。ima 不可删，索引里挂着一条已判废的条目，
    就是永久污染。

    【2026-12-10 拉锯修复】判废口径必须用 decision_*（现码四态），不能用
    keep_status（采集期快照）。两者会分叉：实测 keep=drop 的 1295 条里 1027 条
    现码判 core/keep(634)/asset/keep(323)/hold(70) 仍在卷，旧口径每轮 purge 掉
    其中 624 条归属、assign 又原样写回——白烧 LLM 且循环不收敛。反过来真 drop
    (decision=drop) 有 7 条 keep_status=keep 被漏清，综述残留根因。
    与 assign/baseline 的 in_volume_where 口径同源，避免互相打架。
    """
    cur = conn.execute(
        "delete from topic_entries where uid in "
        " (select uid from items where decision_status='drop')"
    )
    removed = cur.rowcount or 0
    topic_ids = [r[0] for r in conn.execute("select id from topics").fetchall()]
    for tid in topic_ids:
        n = conn.execute(
            "select count(*) from topic_entries where topic_id=?", (tid,)
        ).fetchone()[0]
        last = conn.execute(
            "select max(assigned_at) from topic_entries where topic_id=?", (tid,)
        ).fetchone()[0] or ""
        conn.execute("update topics set entry_count=?, last_seen=? where id=?",
                     (n, last, tid))
    conn.commit()
    return removed


def status(conn: sqlite3.Connection) -> None:
    print("【主题】")
    for r in conn.execute(
        "select t.id, t.name, t.entry_count, t.last_seen,"
        " (select count(*) from topic_entries e where e.topic_id = t.id) as real_count"
        " from topics t order by real_count desc, t.id"
    ):
        print(f"  [{r['id']:>2}] {r['name']:<12} 条目 {r['real_count']:>4}"
              f"   最近 {r['last_seen'][:16] or '—'}")
    total = conn.execute("select count(*) from topic_entries").fetchone()[0]
    items = conn.execute(
        "select count(*) from items where " + store.in_volume_where('')
    ).fetchone()[0]
    print(f"\n已归属 {total} / 保留条目 {items}")
    un = conn.execute(
        "select count(*) from items i where " + store.in_volume_where('i')
        + " and not exists (select 1 from topic_entries e where e.uid = i.uid)"
    ).fetchone()[0]
    print(f"未归属 {un}")


def main() -> int:
    parser = argparse.ArgumentParser(description="主题自生长")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_seed = sub.add_parser("seed", help="预置主题")
    p_seed.add_argument("--dry-run", action="store_true")

    p_assign = sub.add_parser("assign", help="归属判定")
    p_assign.add_argument("--limit", type=int, default=0, help="本次最多送 LLM 多少条")
    p_assign.add_argument("--no-llm", action="store_true", help="只做基线归属")
    p_assign.add_argument("--force", action="store_true", help="重判已归属条目")

    sub.add_parser("status", help="看当前状态")
    sub.add_parser("purge", help="清理已 drop 条目的主题归属")
    p_over = sub.add_parser("overview", help="生成主题综述")
    p_over.add_argument("--force", action="store_true", help="重写已有综述")

    args = parser.parse_args()
    conn = connect()

    if args.cmd == "seed":
        if args.dry_run:
            print(f"将预置 {len(SEED_TOPICS)} 个主题")
            for t in SEED_TOPICS:
                print(f"  - {t['name']}：{t['desc']}")
            return 0
        added = seed(conn)
        print(f"主题就绪（新增 {added} 个）")
        return 0

    if args.cmd == "assign":
        stats = assign(conn, limit=args.limit, use_llm=not args.no_llm, force=args.force)
        print(f"基线归属 {stats['baseline']}，LLM 判定 {stats['llm']}，"
              f"新主题 {stats['new_topic']}，未归属 {stats['unassigned']}，"
              f"失败 {stats['failed']}")
        return 0

    if args.cmd == "purge":
        purged = purge_dropped(conn)
        print(f"已清理 {purged} 条已 drop 条目的主题归属")
        return 0

    if args.cmd == "overview":
        stats = generate_overviews(conn, force=args.force)
        print(f"综述生成：LLM {stats['llm']}，规则降级 {stats['rule']}，"
              f"未变跳过 {stats['skipped']}")
        return 0

    status(conn)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
