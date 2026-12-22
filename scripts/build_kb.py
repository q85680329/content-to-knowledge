#!/usr/bin/env python
"""知识库构建器：把分类结果落成「文件夹 + 卷」，默认只规划不上传。

为什么要单独一个 builder
----------------------
ima 有三条硬约束，决定了「先规划、后上传」是唯一安全的顺序：

1. 没有 delete。夹建错了删不掉。
2. 只有一级文件夹，且 move_knowledge 对文件夹无效。
   文件归属只能在上传那一刻用 folder_id 决定，传完就改不了。
3. 没有「更新文件内容」，只能改名，然后重新上传一份新的。

所以每次上传都是一次不可逆的写入。这里把「判类 → 分卷 → 建夹 → 上传」
拆成 dry-run 与 --apply 两段，dry-run 出来的计划先给人看，看对了再动手。

结构
----
文件夹按「平台 + 用途 + 领域」命名，号段写死保证稳定（ima 改不了名）：

    00-总览与综述        L1 综述、工具清单、正文样本
    11-抖音-知识-音乐乐器  按领域分夹，只放「学知识」类
    12-抖音-知识-AI与效率
    13-抖音-知识-数码与工具
    14-抖音-知识-设计与影像
    15-抖音-知识-生活与形象
    16-抖音-知识-户外与出行
    17-抖音-购物与工具     按用途分夹，跨领域
    18-抖音-灵感与娱乐
    19-抖音-其他知识       小众领域合并区，将来长到 MIN_GROUP 会自动独立

「智能生成」体现在：某个领域条数不够就不建夹，什么时候够了什么时候自动出现。
号段不压缩，所以新夹出现不会让老夹的号变。

接第二个平台时改哪里、号段怎么排、长文档为什么不能攒卷，见
`docs/platform-bands.md`。当前脚本只处理抖音，十位号段写死在 GROUP_SLOT。

用法
----
  python scripts/build_kb.py                 # dry-run，只出计划
  python scripts/build_kb.py --remote         # 顺带查一次远端已有文件夹
  python scripts/build_kb.py --apply          # 真建夹 + 真上传
  python scripts/build_kb.py --apply --only 11-抖音-知识-音乐乐器
  python scripts/build_kb.py --export         # 把卷写到 ima-export/ 但不联网
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")

from plan_structure import (  # noqa: E402
    DOMAIN_CN,
    DOMAIN_GROUP,
    INTENT_CN,
    classify_item_with_fallback,
    model_tags,
)

# 用途只决定卷内分节顺序，不决定进不进 ima。
# 旧写法要求「领域 + 用途」都判出来才收，结果 770 条领域判对的被误丢
# （典型：「电脑必做的五个系统优化」领域=数码，用途判不出）。
INTENT_SECTIONS = ("learn", "tool", "make", "buy", "unjudged", "inspire", "watch", "log")
INTENT_SECTION_CN = {**INTENT_CN, "unjudged": "未标注用途"}


def volume_section_label(row: dict) -> str:
    """卷内分节名。asset 按标题归到领域卷后仍单列，避免和干货正文混排。"""
    if row.get("_asset_in_domain"):
        return TITLE_GALLERY
    intent = (row.get("_cls") or {}).get("intent") or ""
    return INTENT_SECTION_CN.get(intent, intent)

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
OUT_DIR = ROOT / "ima-export"
PLAN_FILE = OUT_DIR / "plan.json"
# 上传台账：记每卷的内容指纹与远端 media_id，是「断点续传」和「内容更新」的唯一依据。
# 不落这个文件，重跑就只能靠标题猜，猜错就是重复文件（ima 删不掉）。
# Q98：卷投递台账放在 config/state/（与其他台账同处）。
# 此前在 ima-export/ 里——那是「要投递的卷」目录，容易被误当成卷的一部分。
STATE_FILE = ROOT / "config" / "state" / "ima_upload_state.json"

sys.path.insert(0, str(ROOT))
from core import store  # noqa: E402
from core import concept_filter  # noqa: E402  P2：Excel 错误值过滤（单源）
from core import entry_format  # noqa: E402  2026-12-05：条目结构化呈现
from core import image_link  # noqa: E402  2026-12-06：图片直链有效期判定（Q101）
from core import md_design  # noqa: E402  2026-12-05：按 ima 实测的排版规范
from core.ima_target import kb_id as resolve_kb_id  # noqa: E402  Q90：kb_id 单一来源
from core.hallucination import drift_only_note  # noqa: E402  R23：数字漂移不隔离
from core.ocr_shape import render_ocr  # noqa: E402  图形化 OCR 的识别与标注
from core.loop_fold import fold_loops  # noqa: E402  ASR 卡带就地折叠
from core.hallucination import strip_boilerplate  # noqa: E402  ASR 幻觉句剔除
from core.hallucination import effective_chars  # noqa: E402  剔幻觉后的有效正文长度
from core.hallucination import mentions_boilerplate  # noqa: E402  派生问句的污染过滤
from core.textutil import ocr_lead  # noqa: E402
from core.textutil import JUNK_MARKS, JUNK_TAIL, strip_junk_tail  # noqa: E402  标题平台尾巴（单源）
from core.evidence import (  # noqa: E402  R36 单源判据 + 单源阈值
    ocr_evidence_chars, has_verifiable_body,
    MIN_SPEECH_CHARS, MIN_OCR_EVIDENCE,
)
from core.upload_gate import require_confirm  # noqa: E402

# 阈值不再在本文件另写数字：与 evidence / abstain 共用同一个常量。
# 低于这个数的口播基本是 ASR 幻觉句或纯音乐，任何据此生成的摘要都不可核验。
NO_VERIFIABLE_MIN_CHARS = MIN_SPEECH_CHARS
OCR_GUIDE_MIN_CHARS = MIN_OCR_EVIDENCE

# ---------------------------------------------------------------- 切卷参数
MAX_ENTRIES = 600          # 单卷条数上限：ima 的检索在大文件上会变钝，600 条是实测可用的量级
MAX_BYTES = 300_000        # 单卷字节上限：纯目录约 250 字节/条，600 条约 150KB；
                           # 带正文的条目会迅速顶到这里，所以两个上限都要看
MIN_GROUP = 25             # 一个领域不足这个数就不单独建夹，并进 19-其他知识
# R24：这两个生活领域是用户明确要求独立成卷的（「新开 2 个生活领域」）。
# 实测只有 20 出头，按全局 25 的门槛会被并进「20-其他」，等于没开——
# 所以给它们单独的低门槛。等条目涨上来后这个覆盖不影响任何判断。
# R293：长尾三组并入生活与形象后，门槛覆盖表随之清空
# （原为「健康与育儿」「家居维修」各降到 10 条才独立建卷）。
MIN_GROUP_OVERRIDE: dict[str, int] = {}


def group_slot_min(group_name: str) -> int:
    """取某个卷组的最小条目门槛（默认 MIN_GROUP，个别组可覆盖）。"""
    return MIN_GROUP_OVERRIDE.get(group_name, MIN_GROUP)

MAX_TRANSCRIPT = 12_000    # 单条口播上限，超长转录截断，避免一条吃掉半卷
MAX_OCR = 6_000            # 单条画面文字上限。实测最长 4831 字，留一点余量
# 【R264 2026-12-19】原此处有 `MAX_IMAGE_LINKS = 12`（"单条最多列 12 个原图
# 地址"）——**从未生效**，且与实际口径矛盾：图片内嵌数由 core/md_design.py
# 的 `MAX_EMBED = 3` 唯一决定（渲染处 `images[:md_design.MAX_EMBED]`），
# 其余图片走「原图链接清单」形式保留，不内嵌。库内实测图片数分布
# 0 张 3054 / 1 张 41 / 2 张 38 / 3 张 209 —— 从未超过 3 张，12 这个阈值
# 没有任何对象。两个数字并存会让人以为「可以有 12 张内嵌」。
# 故删除，真相源只剩 md_design.MAX_EMBED 一处。

# 图文条目画面文字短于这个长度时，整条信息只有图上几个字。分节渲染会让
# 「画面文字」标题 + 每字一行占掉六七行版面（实测一条 OCR 全文 18 字，
# 渲染成「[图 01.jpg]/改/珠/搭/配」六行），信息量却没变。改为一行呈现。
SHORT_OCR_CHARS = 60

# ---------------------------------------------------------------- 固定号段
# 号段按远端实测状态写死（2026-12-03 核对）：
#   11-AI与效率 / 12-音乐与乐器 / 13-数码与工具 / 17-购物与种草 已存在。
# ima 没有删除，一个夹建错就永久占位，所以号只增不改、不压缩——
# 漏掉的号空着，比让老夹换号安全。
#
# 【R264 2026-12-19】原此处有 `FOLDER_TOTAL = (0, "00-总览与综述")` —— **死常量**：
#   ① 全项目零引用；
#   ② 号段 0 与实际不符——综述/简报实际落在 `10-综述与简报-*`（另有
#      `01-每日简报` / `02-每周简报` / `03-知识库画像` / `08-工具清单`），
#      目录 `ima-export/00-总览与综述` **不存在**；
#   ③ 号 0 若真被用上，与「ima 没有删除、一夹建错就永久占位」的规则相悖。
# 保留它会让人以为综述卷的号是 0 —— 故删除。
GROUP_SLOT = {
    "AI与效率": 11,
    "音乐乐器": 12,
    "数码与工具": 13,
    "设计与影像": 14,
    "生活与形象": 15,
    "户外与出行": 16,
    "影视与读书": 18,
    # R293（2026-12-21）：体育与竞技(19) / 健康与育儿(22) / 家居维修(23)
    # 三个长尾卷组合并进「生活与形象」(15)，槽位**保留空置不回收**——
    # ima 的夹建出来删不掉，回收号会与历史夹的 folder_id 语义冲突。
    # 空置不影响逻辑：GROUP_SLOT 是显式映射表，缺号即无对应卷。
    # R207（2026-07-15）：business 从 AI与效率 拆出独立卷组，接 24。
    "商业职场": 24,
}
# 槽位 → 卷组名（reverse 查表，用于门槛判定与日志）
SLOT_GROUP = {slot: name for name, slot in GROUP_SLOT.items()}
SLOT_BUY_TOOL = 17
SLOT_OTHER = 20            # 装「条数不够单独建夹」的小领域，也留给以后的新平台溢出
SLOT_REVIEW = 29           # 待复核隔离卷：幻觉/摘要抽检不合格的条目，不混入主卷
# 【A17 切生产 2026-12-07】review/hold 弃权条目独立卷，进 ima 供用户在手机上自己判断。
# 与 SLOT_REVIEW(29) 是两批：29 = 正文不可信的幻觉 suspect（不进 ima）；
# 30 = 证据不足/模型没判的弃权（进 ima）。两批分开，综述索引都排除。
SLOT_HOLD = 30
# 【R50 2026-12-08】素材与图集：asset/keep 的兜底归宿。
# 为什么必须有这一卷：asset 的判据是「读不出可核验正文」，而**不等于没内容**。
# 实测 65 条真教程（吉他六线谱、摄影构图、编绳接线、壶铃九动作、PPT 模板、
# 43 种代码动画）因为知识载体是画面，被判进 asset；而 asset 此前不进卷
# ——等于从知识库里静默消失。这类内容读者要的是「看原图 + 目录可检索」，
# 不需要可核验正文，所以独立成节，而不是硬塞进主卷冒充干货。
# 【2026-12-09】标题/标签能判出领域的 asset 归到对应领域卷的「素材与图集」节，
# 只有判不出领域的才落这个兜底卷；编号仍统一用 31 前缀，跨卷也认得出是素材。
# **不纳入质检**（in_volume_where 默认不含 asset），否则会产生永远做不完的假待办。
SLOT_GALLERY = 31
SLOT_OVERVIEW = 10         # 综述与清单：自生长产出的主题综述卷（Q109）
SLOT_TOOLS = 8             # 工具清单：跨条目聚合的「收藏里提到过的工具」（用户要求）
# Q110 批次 F：简报文件（由 scripts/build_briefing.py 生成）。
# 它们不在 folders 体系里（不是条目集合），但要与卷一起投递、一起免于过期清理。
BRIEFING_FILES = ("01-每日简报.md", "02-每周简报.md", "03-知识库画像.md")
SLOT_UNSORTED = 21         # 待归类：领域判不出但内容是干货的条目（用户要求「放一边」）

# 二级分类名（ima 里是「抖音」平台夹下的子夹）。带序号由 Folder.folder_name 拼。
# 注意：这些夹建出来删不掉，只能改名重用，所以拼写一次定死。
GROUP_TITLE = {
    "AI与效率": "AI 与效率",
    "商业职场": "商业与职场",
    "音乐乐器": "音乐与乐器",
    "数码与工具": "数码与工具",
    "设计与影像": "设计与影像",
    "生活与形象": "生活与形象",
    "户外与出行": "户外与出行",
    "影视与读书": "影视与读书",
}
# 17 号沿用旧名「购物与种草」，避免同义重复夹（ima 删不掉夹）
NAME_BUY_TOOL = "购物与种草"

GROUP_DESC = {
    "AI与效率": "大模型、智能体、编程、自动化工作流与效率工具",
    "商业职场": "销售与营销、管理汇报、副业变现、商业分析与职场方法",
    "音乐乐器": "吉他、钢琴、声乐、编曲、混音、音源与效果器",
    "数码与工具": "电脑硬件、外设、NAS、装机、游戏主机与软件工具",
    "设计与影像": "平面与 UI 设计、PPT、剪辑、调色、拍摄运镜",
    "生活与形象": ("穿搭、护肤、家居、收纳、美食、手工、健身与健康；"
                    "R293 起并入运动赛事、健康养生育儿、家居维修维修"),
    "户外与出行": "露营、徒步、骑行、自驾、旅行路线与汽车",
    "影视与读书": "电影剧集解说、观影记录、书籍与诗词文化",
    # R293：生活与形象的描述扩容——原长尾三组的内容并入这里，
    # 描述必须真的覆盖它们，否则卷说明与卷内实际内容不符。
}
DESC_BUY_TOOL = "测评、开箱、平替、推荐、避坑、价格与链接"
TITLE_GALLERY = "素材与图集"
DESC_GALLERY = ("没有可核验正文、但内容本身有价值的条目：演奏示范、穿搭与壁纸、"
                "操作演示、图表与模板截图。保留标题、摘要、画面文字与原图，"
                "供翻阅与检索——「读不出字」不等于「没有内容」，所以不丢弃。")
DESC_OTHER = "领域归属偏小众、样本还不足以单独建夹的内容"
TITLE_OVERVIEW = "综述与简报"
DESC_OVERVIEW = ("按主题（簇）自动生成的综述卷。主题由自生长流程维护："
                 "新增收藏自动归属到主题，主题一变，综述跟着重写。"
                 "每个卷 = 一个主题的综述正文 + 最近新增 + 全量索引。")


def human_bytes(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def human_chars(n: int) -> str:
    return f"{n / 10000:.1f} 万字" if n >= 10000 else f"{n} 字"


# ---------------------------------------------------------------- 条目装载

# rows.json 是早期导出的一次性快照，字段比 md 少（没 source_url、没时间），
# 而且和库会各自漂移。现在改成：条目清单查 catalog.sqlite3，内容细节读 md，
# 快照只作为历史文件留着，不再参与构建。
_DESC_RE = re.compile(r"###\s*原始描述\s*\n+(.+?)(?:\n+##\s|\Z)", re.S)
_TAG_RE = re.compile(r"#([^\s#@]+)")


def _read_desc(path: Path) -> str:
    """md 里「原始描述」那一段。读不到就回退空串，由调用方用标题兜底。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    hit = _DESC_RE.search(text)
    return hit.group(1).strip() if hit else ""


def _extract_tags(title: str, desc: str) -> list[str]:
    """从标题与描述里提 # 话题，保序去重。

    与旧快照的提取规则实测等价率 98.7%，42 条差异全是 `@小助手` 这类尾部噪声，
    对分类结果的影响为 0（已逐条核对），所以直接采用这一版。
    """
    return list(dict.fromkeys(_TAG_RE.findall(f"{title or ''} {desc or ''}")))


def parse_images(raw: str) -> list[str]:
    """解析 items.image_urls：JSON 数组字符串 → 图片地址列表。

    库里存的是 JSON 文本（如 '["https://…","https://…"]'）。历史上有过
    裸换行分隔的脏数据，所以 JSON 失败时退回按行拆，脏格式不该让整卷构建失败。
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(u).strip() for u in data if str(u).strip()]
        if isinstance(data, str) and data.strip():
            return [data.strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return [line.strip() for line in raw.splitlines() if line.strip()]


def load_rows() -> list[dict]:
    """从编目库重建条目清单，字段与旧的 rows.json 兼容，额外带 collected。"""
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)
    store.ensure_seq(conn)  # Q59：稳定序号，一次性分配、只增不改
    items = conn.execute(
        "select uid, native_id, title, author, bucket, note_path, first_seen, "
        "source_url, seq, media_kind, platform, decision_layer, decision_status from items"
        # 【A17 切生产 2026-12-07】进卷口径从 keep_status 两态切到 decision_*：
        #   core/keep  → 主卷（正式分类卷）
        #   review/hold→ 30 弃权卷（进 ima，用户自己判断）
        #   asset/keep → 有领域则进对应领域卷的素材小节，判不出领域进 31 素材与图集卷
        #   excluded/drop → 不进卷（明确排除）
        # 旧口径只认 keep_status!='drop'（2228 条），会把 937 条「生产 drop 但
        # A17 判 hold」的条目挡在外面——那是切生产要救回的主体，必须放行。
        # keep_status 仍保持两态不动（文档 §2.4 铁律：hold 不得写进生产字段），
        # 守护的 filtered 终态 / pick 选条 / drop 排除全部不受影响。
        #
        # Q68（2026-12-05）：gone_at 非空的条目（用户取消收藏 / 视频被删）
        # 也不进卷——它们已经不在 ima 里了，继续出现就是「ima 里找不到的条目」。
        f" where {store.in_volume_where('', include_asset=True)}"
        " and (gone_at is null or gone_at = '')"
    ).fetchall()
    conn.close()

    # P0 闸门：用户填在 review/01-敏感内容清单.md 的关键词黑名单。
    # 抖音侧实测零敏感，默认空列表 = 全部放行；填了就按标题+正文命中排除。
    from core.sensitive_filter import hits_blocklist, load_blocklist
    blocklist = load_blocklist()

    rows: list[dict] = []
    for it in items:
        note_path = Path(it["note_path"]) if it["note_path"] else None
        title = (it["title"] or "").strip()
        desc = _read_desc(note_path) if note_path else ""
        if blocklist and hits_blocklist(title + " " + desc, blocklist):
            continue
        rows.append(
            {
                "uid": it["uid"],
                # Q59：稳定序号，编号 = 领域号-seq，与排序位置解耦
                "seq": it["seq"],
                "file": note_path.name if note_path else "",
                "native_id": str(it["native_id"]),
                "title": title,
                "author": it["author"] or "",
                "desc": desc or title,
                "tags": _extract_tags(title, desc or title),
                "bucket": it["bucket"] or "",
                "source_url": it["source_url"] or "",
                # media_kind 决定这条是「视频」还是「纯图文」——图文没有口播，
                # 它的正文载体是画面 OCR，渲染时要分开处理（见 render_entry）
                "media_kind": it["media_kind"] or "",
                # 【A17 切生产】分流来源：core/keep→主卷，review/hold→弃权卷
                "decision_layer": it["decision_layer"] or "",
                "decision_status": it["decision_status"] or "",
                # first_seen 是「我们抓到的时刻」，不是「用户收藏的时刻」。
                # 抖音收藏页不暴露收藏时间，雪花 ID 推出来的发布时间又对不上，
                # 所以只如实标注收录月份，不假装是发布时间。
                "collected": (it["first_seen"] or "")[:7],
            }
        )
    return rows


# ---------------------------------------------------------------- 内容装载


def _write_intent_source(rows: list[dict]) -> dict[str, int]:
    """把分类器判出的 intent_source 写回 items 表（Q67）。

    顺带做一次统计并打印——「意图未判」能出数、default 来源占比能单列，
    这正是 Q67 的验收标准。
    """
    import sqlite3 as _sq

    counter: dict[str, int] = {}
    payload: list[tuple[str, str]] = []
    for row in rows:
        src = (row.get("_cls") or {}).get("intent_source") or ""
        counter[src or "(未标)"] = counter.get(src or "(未标)", 0) + 1
        payload.append((src, row.get("uid") or ""))
    if not payload:
        return counter
    conn = _sq.connect(DB, timeout=60)
    try:
        store.migrate(conn)
        conn.executemany(
            "update items set intent_source=? where uid=?", payload)
        conn.commit()
    except Exception as exc:      # noqa: BLE001  写不进去不该让构建挂掉
        print(f"  ! 意图来源写库失败：{exc}")
    finally:
        conn.close()
    if counter:
        print("意图来源：" + "，".join(f"{k} {v}" for k, v in sorted(
            counter.items(), key=lambda kv: -kv[1])))
    return counter


def load_content() -> dict[str, dict]:
    """按 native_id 取源链接、口播全文与智能总结。没有就走纯目录条目。"""
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    out: dict[str, dict] = {}

    # 【A17 切生产】与 load_rows 同口径：core/keep + review/hold 才取正文。
    # 937 条「生产 drop 但 A17 判 hold」的条目有 521 条带正文/OCR，
    # 若沿用 keep_status!='drop' 会让弃权卷变成空壳，用户手机上无从判断。
    # 【R50】加 asset/keep：素材与图集卷也要正文（画面文字是它唯一的正文载体）。
    for row in conn.execute(
        "select native_id, source_url, author, bucket, media_kind, ocr_text,"
        " image_urls, cover_url from items"
        f" where {store.in_volume_where('', include_asset=True)}"
        " and (gone_at is null or gone_at = '')"
    ):
        out[row["native_id"]] = {
            "source_url": row["source_url"] or "",
            "text": "",
            "chars": 0,
            "summary": "",
            "points": "",
            "value": "",
            "tools": [],
            "tags": "",
            # 画面文字：图文条目唯一的正文载体，视频条目是关键帧补充信息。
            # 2026-12-05 实测 288/289 图文条目、1951/1951 视频条目已有 OCR，
            # 断点一直在下游（build_kb 没读这个字段），不是采集缺失。
            "media_kind": row["media_kind"] or "",
            "ocr": (row["ocr_text"] or "").strip(),
            "images": parse_images(row["image_urls"]),
            "cover_url": row["cover_url"] or "",
        }

    # 有纠错就用纠错版：原始 ASR 的错字会原封不动进 ima，检索和阅读都受影响
    for row in conn.execute(
        "select t.native_id, t.text, t.polished, t.chars, t.halluc_status, t.halluc_note"
        " from transcripts t"
        " join items i on i.uid = t.uid"
        " where t.status='ok' and t.chars > 0"
        " and ((i.decision_layer='core' and i.decision_status='keep')"
        "      or (i.decision_layer='review' and i.decision_status='hold'))"
    ):
        slot = out.setdefault(row["native_id"], {})
        body = (row["polished"] or "").strip() or (row["text"] or "")
        slot["text"] = body
        slot["chars"] = row["chars"] or 0
        if row["halluc_status"] == "suspect":
            if drift_only_note(row["halluc_note"] or ""):
                # R23【2026-12-06】：只有「数字漂移」的标记不隔离。
                # 隔离卷的语义是「正文不可信」；数字漂移是纠错把个别数字
                # 调整/标准化过，正文本身可用，性质与忠实度待核同级 →
                # 留主卷，打一句提示，让读者知道数字要核对口播原文。
                # 实测 9 条吉他内容仅因「456」被写成「4、5、6」就被隔离。
                slot["number_warn"] = "个别数字经纠错调整、自动复核存疑，建议核对口播原文"
            else:
                # 幻觉是**最严重**的标记——转录本身可能是编的，
                # 正文不可信 → 必须隔离，不参与「keep 优先」回主卷。
                slot["suspect_reason"] = "转录疑似幻觉，人工复核后回主卷"

    # 摘要必须挂在「有正文」的条目上。2026-12-05 发现：40 条无口播条目的正文
    # 被清空成 empty，摘要却仍是 ok，这条查询不看正文，于是渲染出一批
    # 「只有摘要、没有正文」的条目 —— 摘要只能靠标题猜，等于假知识。
    for row in conn.execute(
        "select s.native_id, s.summary, s.points, s.value, s.tags, s.tools,"
        " s.questions, s.concepts, s.evidence, s.faith_status, s.faith_note"
        " from summaries s join transcripts t on t.uid = s.uid"
        " where s.status='ok' and t.status='ok' and coalesce(t.chars,0) > 0"
        " and trim(coalesce(t.text,'')) != ''"
    ):
        slot = out.setdefault(row["native_id"], {})
        slot["summary"] = row["summary"] or ""
        slot["points"] = row["points"] or ""
        slot["value"] = row["value"] or ""
        slot["tags"] = row["tags"] or ""
        slot["questions"] = [q for q in (row["questions"] or "").split("|") if q.strip()]
        slot["evidence"] = row["evidence"] or ""
        if row["faith_status"] in ("suspect", "insufficient"):
            # 【2026-12-05 用户决定：「keep 优先」放回主卷】
            # 忠实度 suspect = 摘要里可能写了原文没有的话，但**正文（口播）本身
            # 是真的**。所以不再隔离，而是：
            #   - 条目回主卷（价值过滤已判 keep，内容有价值）
            #   - 在条目上标「⚑ 摘要待核」，读者知道这段摘要要核对
            # 依据：全库 660+152 条 keep 且只带忠实度/纠错标记。
            # 幻觉标记（转录本身可疑）仍然隔离——那是正文不可信，性质不同。
            #
            # 【2026-12-07 区分两种情况】「无有效口播」不是「摘要待核」——
            # 那类条目的正文只有音乐/画面，摘要**全部来自标题推测**，
            # 没有任何原文可核。一律写「待核」会让读者以为再核对一下就行，
            # 实际是根本无据可查。两种情况必须给不同的话。
            #
            # 【R262，2026-12-18】'insufficient'（证据不足）走**同一分支**。
            # 状态词变了，但卷内呈现必须一字不变——否则读者会看到「原本有
            # 提示、现在提示没了」的退化。判据仍用 note 字面量「正文无有效口播」
            # （此处是**渲染层**选择文案，不是判定层分类，用字面量无妨；
            # 判定层的分类已改用现码重算，见 scripts/mark_insufficient.py）。
            note = row["faith_note"] or ""
            if "正文无有效口播" in note or "正文无可核验内容" in note:
                slot["summary_warn"] = (
                    "本条无有效口播（以音乐/画面为主），摘要仅据标题推测，"
                    "不宜当事实引用")
                # 【2026-12-08】要点与 FAQ 同样是模型从标题编的——留着比删掉
                # 更糟：实测 29 卷挂着「哪里可以找到明镜与点点栏目的其他内容？」
                # 这类由 ASR 幻觉句衍生出来的问句，看起来像真内容。
                # 无原文可核的字段一律不渲染，只保留标题与那句来源说明。
                slot["questions"] = []
                slot["points"] = ""
                slot["value"] = ""
            else:
                slot["summary_warn"] = "摘要忠实度待核（可能写了原文没有的话）"
            # 转录层已经判过幻觉的话，suspect_reason 还在，保持隔离。
            # 这里只在「没有幻觉标记」时补一个轻量提示，不覆盖隔离理由。
            if not slot.get("suspect_reason"):
                slot["suspect_reason"] = ""

        for key in ("tools", "concepts"):
            raw = row[key]
            if raw:
                try:
                    slot[key] = json.loads(raw) or []
                except (json.JSONDecodeError, TypeError):
                    slot[key] = []

    # 图文条目的「口播」不可信：抖音图文带音轨但基本是背景音乐，ASR 出来
    # 是歌词（「我要去看的最远的地方和你收租到了梦想像从来没有事…」），
    # 拿它当正文与摘要，卷里就会出现一段莫名其妙的「口播原文」，
    # 摘要也变成「转录内容语义混乱，无法提取具体要点或工具」。
    # 图文的知识在画面里，所以：清掉口播与转录衍生的字段，导读改用 OCR。
    for native_id, slot in out.items():
        if slot.get("media_kind") != "image":
            continue
        slot["text"] = ""
        slot["chars"] = 0
        slot["summary"] = ocr_lead(slot.get("ocr") or "")
        slot["points"] = ""
        slot["value"] = ""
        slot["questions"] = []
        slot["concepts"] = []
        slot["tools"] = []
        slot["evidence"] = ""
        # R26：标签也要清。图文条目的音轨是背景音乐，ASR 出来的歌词让摘要
        # 模型编出「社会人心、江湖争斗、口播转录」这类与内容无关的标签，
        # 而 related_map 会拿它算「相关条目」——配饰内容被连到江湖故事上。
        # 真实标签在 row["tags"]（从标题 # 提的），不受影响。
        slot["tags"] = ""

    # 【R35 2026-12-08】「有没有可核验正文」改由正文直接算，不再依赖
    # faith_note 里是否写过「正文无有效口播」。存量实测还有 55 条
    # faith=ok 的假摘要：正文剔除 ASR 幻觉句后不足 40 字，摘要全靠标题编
    # （「出了山海关就别回头」那条甚至编出了作者名），旧判定只看 faith
    # 状态就把它们放进主卷当事实；p5 的阈值规则只对新判定生效，存量没重判。
    #
    # 口径与判定侧同源（自检 Q123 守两边相等）：
    #   ① 口播剔幻觉后 ≥40 字 → 有正文；
    #   ② 否则画面文字导读 ≥20 有效字 → 有正文（图文/关键帧的知识在画面）；
    #   ③ 两者都不够 → 无可核验正文，卷里只留标题 + 画面文字原文，
    #      摘要 / 要点 / 问句 / 概念 / 工具一律不渲染（它们都是拿标题编的）。
    #
    # 图文条目上面已把口播清空，靠 ② 判；视频有关键帧文字时也走 ②，
    # 不会误伤「没口播但截图里有教程步骤」的条目。
    for native_id, slot in out.items():
        speech = effective_chars(strip_boilerplate(slot.get("text") or "")[0])
        # R36：判证据必须看 L1 原文（ocr_evidence_chars），不能拿 ocr_lead
        # 的有损导读字数——后者会在「怎么办？？？」处提前收尾，实测误杀 8 条
        # 有教程的干货（3 条已在 core/keep）。与 abstain / shadow 共用此函数。
        ocr_chars = ocr_evidence_chars(slot.get("ocr") or "")
        # R70：第三类证据源（画面标签清单）在 has_verifiable_body 内部单源判定
        has_body = has_verifiable_body(speech, slot.get("ocr") or "")
        slot["no_verifiable_body"] = not has_body
        # 视频有画面文字但没有有效口播：摘要仍可对照画面，只是要提醒读者
        # 别把「口播」当来源。图文本来就无口播，元信息已写明，不再重复提示。
        slot["weak_speech"] = bool(
            has_body and slot.get("media_kind") != "image"
            and speech < NO_VERIFIABLE_MIN_CHARS and ocr_chars >= OCR_GUIDE_MIN_CHARS)

    conn.close()
    return out


def related_map(entries: list[tuple[dict, dict]], top: int = 3) -> dict[int, list[int]]:
    """夹内两两算标签重叠，返回 {夹内序号: [相关条目序号]}。

    标签取摘要 tags（质量高）与采集 tags（覆盖广）的并集。判定用
    「特异性共同标签 ≥1」：先统计标签频率，出现在 1/5 以上条目的大词
    （ai、推荐这类）不参与判定，避免两个条目仅共有一个大词就乱连。
    条目没有标签时不参与，开销 O(n²) 但单夹上限千级，亚秒级完成。
    """
    tagsets: list[set[str]] = []
    for row, extra in entries:
        merged: set[str] = set()
        for src in (extra.get("tags") or "", row.get("tags") or []):
            items = [t for t in str(src).split("|")] if isinstance(src, str) else src
            for t in items or []:
                t = t.strip()
                if t:
                    merged.add(t.lower())
        tagsets.append(merged)

    # 高频大词黑名单：比例超过 1/5 且绝对数量 ≥30 才算大词——
    # 只看比例的话，小夹里 suno 出现 5 次也会被误当成大词剔除
    freq: Counter[str] = Counter()
    for s in tagsets:
        freq.update(s)
    n = max(len(tagsets), 1)
    broad = {t for t, c in freq.items() if c * 5 >= n and c >= 30}

    out: dict[int, list[int]] = {}
    for i, a in enumerate(tagsets):
        a_sig = a - broad
        if not a_sig:
            continue
        scored: list[tuple[int, int]] = []
        for j, b in enumerate(tagsets):
            if i == j:
                continue
            shared = len(a_sig & (b - broad))
            if shared >= 1:
                scored.append((shared, j))
        scored.sort(key=lambda x: -x[0])
        if scored:
            out[i] = [j + 1 for _, j in scored[:top]]  # 序号转夹内编号
    return out


# ---------------------------------------------------------------- 渲染


def md_slug(text: str) -> str:
    """标题 → markdown 锚点。

    目录要能点（Q91）：ima 渲染的是标准 markdown，锚点按 GitHub 规则
    取标题的小写、去标点、空格转连字符。中文保留（多数渲染器按字保留）。
    """
    s = (text or "").strip().lower()
    s = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", s)
    s = re.sub(r"\s+", "-", s)
    return s.strip("-")


def split_paragraphs(text: str, limit: int = 300, min_sentences: int = 4) -> str:
    """长口播分段。

    ASR 没带时间戳（transcripts 表只有正文），所以只能在句子边界硬断，
    保证打开不是一整堵墙。断句点优先用句末标点，其次换行。

    【2026-12-05 修】原来只看字数（limit=300），可 271 字的口播整段返回、
    不分——但实测 ima 里 271 字连成一段读起来就是一堵墙（而且 ima 会把
    不空行的连续行拆开，拆出来的位置还不是语义边界）。

    改成**按句子数分段**：每段至少 min_sentences 句，或超过 limit 字就断。
    这样 271 字、10 句的口播会被切成 3 段，读起来有呼吸。
    """
    text = (text or "").strip()
    if not text:
        return ""
    sentences = [s for s in re.split(r"(?<=[。！？!?；;\n])", text) if s]
    # 【2026-12-05 修】原来这里有个早退：`if len(sentences) <= min_sentences: return text`。
    # 那会让「整段没有句末标点」的口播（ASR 把循环字幕转成
    # 「Five O'clockFive O'clock…」523 字的一整段）**原样返回**，
    # 后面的分段逻辑全被跳过——实测这类内容在 ima 里就是一堵 500 字的墙。
    # 现在只对「本来就短」早退，超长的继续往下切。
    if len(sentences) <= min_sentences and len(text) <= limit:
        return text

    out: list[str] = []
    buf = ""
    count = 0
    for sentence in sentences:
        if buf.strip() and (
            len(buf) + len(sentence) > limit or count >= min_sentences
        ):
            out.append(buf.strip())
            buf = ""
            count = 0
        buf += sentence
        count += 1
    if buf.strip():
        out.append(buf.strip())

    # 【2026-12-05 补】单句超长时也要断。
    # 口播里常有一整句不带标点的话（ASR 把一整段话当成一句），
    # 上面按句断完还是一整段 800 字——ima 里就是一堵墙。
    # 这里对超过 limit 的段落，再按逗号/顿号断一次。
    final: list[str] = []
    for para in out:
        if len(para) <= limit:
            final.append(para)
            continue
        buf = ""
        for piece in re.split(r"(?<=[，,、])", para):
            if not piece:
                continue
            if len(buf) + len(piece) > limit and buf.strip():
                final.append(buf.strip())
                buf = ""
            buf += piece
        if buf.strip():
            final.append(buf.strip())
    # 【2026-12-05 补】仍超长的（整段没有标点可断，ASR 常见）：
    # 按固定长度硬切。总比一堵 500 字的墙好——ima 会把它当成一行渲染。
    hard: list[str] = []
    for para in final:
        if len(para) <= limit:
            hard.append(para)
            continue
        for i in range(0, len(para), limit):
            piece = para[i:i + limit]
            if piece.strip():
                hard.append(piece.strip())
    return "\n\n".join(hard)


def render_entry(no: str, row: dict, extra: dict) -> str:
    """一条收藏的正文块。有总结先给总结，再给口播原文——顺序影响检索权重。

    Q59：no = 领域号-稳定seq（如 12-0417），不再用排序位置。

    【2026-12-05 排版重做】按 ima 实测结果改写，依据见
    docs/ima-markdown-rendering.md（探针投进 ima 后读回 chunk 得到）：
      - 表格 ✅ 保留（含 <br> 换行、空表头）→ 元信息改用表格
      - 引用块 ✅ 保留（多行都在）→ 提示用引用块
      - **粗体** ❌ 标记被剥掉 → 原来的「**讲了什么**：」全是无效强调
      - `- 列表` ❌ 符号消失 → 并列内容改用「· 」前缀的独立段落
      - 图片按容器宽度铺满 → 竖长原图内嵌会变成细长条，改成限宽/给链接
    """
    title = (row["title"].strip() or "（无标题）")
    lines = [f"### {no}｜{entry_format.short_title(title)}", ""]
    # R45：提前算好「是否呈现模型派生内容」——元信息表的「依据」行也用它。
    # R35：没有可核验正文时，摘要/要点/问句/概念/工具全是模型拿标题编的，
    # 一律不渲染；标题、元信息表、画面文字原文、原图仍照常保留。
    show_derived = not extra.get("no_verifiable_body")

    # R31：结论优先（渐进式披露）。元信息表是溯源用的，不该占第一屏；
    # 开头先给一句人话结论，读者忘了内容也能 3 秒看懂这条在讲什么。
    # 引用块是 ima 实测唯一稳定保留的容器（docs/ima-markdown-rendering.md）。
    # R35：没有可核验正文时，这句「一眼结论」本身就是拿标题编的，
    # 放在第一屏比摘要更误导——宁可留白，只给标题与来源说明。
    lead = entry_format.one_liner(extra.get("summary") or "")
    # R45：引导句超 120 字会被 one_liner 截断加「…」。此时若再让
    # summary_after_lead 删整句，首句 120 字之后的内容就丢了（实测 6 条）。
    # 标记截断，摘要区保留全文，宁可重复也不丢信息。
    lead_truncated = lead.endswith("…")
    if lead and not extra.get("no_verifiable_body"):
        lines += [f"> {lead}", ""]

    images = extra.get("images") or []
    ocr = (extra.get("ocr") or "").strip()

    # ---- 元信息表（实测 ima 渲染表格）----
    meta_rows: list[tuple[str, str]] = [
        ("作者", (row.get("author") or "未知")[:40]),
    ]
    if row.get("collected"):
        meta_rows.append(("收录", str(row["collected"])[:10]))
    if extra.get("source_url"):
        # B11/H6：本地 file:// 路径压成可读末段；库里的原值不动。
        meta_rows.append(("来源", md_design.display_source(extra["source_url"])))
    if extra.get("chars"):
        meta_rows.append(("口播", f"{extra['chars']} 字"))
    if extra.get("media_kind") == "image":
        # R35：画面文字若是水印/碎片/乱码，就不能再写「知识在画面里」——
        # 那是在替一段读不懂的 OCR 背书。如实说明只保留原图与标题。
        shape = (f"图文 {len(images)} 张（无有效画面文字，仅保留原图与标题）"
                 if extra.get("no_verifiable_body")
                 else f"图文 {len(images)} 张（无口播，知识在画面里）")
        meta_rows.append(("形态", shape))
    elif ocr:
        meta_rows.append(("形态", f"视频，画面文字 {len(ocr)} 字"))
    if not extra.get("chars") and not ocr:
        meta_rows.append(("形态", "仅标题与链接"))
    # 【2026-12-07 修】「状态」与「提示」分成两条正交信息，不再共用一条 elif 链。
    #
    # 原来 hold_reason / suspect_reason / number_warn / summary_warn 是 if-elif，
    # 一条同时「弃权」又「摘要待核」的条目只显示「弃权待判断」，忠实度提示被吞。
    # 实测 A 轮重判后有 50 条处于这种状态——读者完全看不到「这段摘要可能不忠实」。
    #
    # 语义上两者本就不同：
    #   状态 = 这条在哪个卷、要不要人工拍板（互斥，只能有一个）
    #   提示 = 内容里哪一块要核对（可叠加：数字漂移与摘要待核可能是两回事）
    if extra.get("hold_reason"):
        # 【A17 切生产】弃权条目：没有判死也没有放行，提示读者自己判断。
        meta_rows.append(("状态", "⚑ 弃权待判断（证据不足，请你自己看）"))
    elif extra.get("suspect_reason"):
        # Q92：正文里不写内部状态词（keep_status / transcripts / faith_status），
        # 读者只需要知道「这条待复核」，具体原因在控制台与库里查。
        meta_rows.append(("状态", "⚑ 待复核（内容待人工确认）"))

    # 提示类信息合并成一行（同一行里用「；」分隔），避免元信息表出现
    # 重复的「提示」label；两者可能同时成立（数字漂移 + 摘要待核）。
    hints: list[str] = []
    if extra.get("number_warn"):
        # R23：只有数字漂移的条目留主卷，标一句提示（不隔离）。
        hints.append(extra["number_warn"])
    # R35：正文层统一判定优先于 faith 判定历史。
    # 注意 Q112：状态与提示必须正交，number_warn / summary_warn 一律独立
    # append，绝不共用 elif 链——弃权卷里「既待判又摘要待核」的条目会丢提示。
    if extra.get("no_verifiable_body"):
        # 只有「本来挂着摘要、这一轮被隐去」的条目才需要强提示。全库约
        # 700 条纯目录条目本来就没有摘要，元信息表的「形态」已经说明，
        # 再逐条挂一遍「不宜当事实引用」只会把警示变成噪音（R35 排版反馈）。
        if extra.get("summary"):
            hints.append("本条无可核验正文（无有效口播，画面文字也不足以还原内容），"
                         "原有摘要已隐去，仅保留标题与画面文字，不宜当事实引用")
    elif extra.get("weak_speech"):
        hints.append("本条无有效口播，内容以画面文字为准，摘要仅供参考")
    # 旧文案来自 faith_note，与新提示语义重复；只有两者都没命中时才补，
    # 但用独立 if 而不是 elif，保证「数字漂移 + 摘要待核」仍能同时显示。
    if extra.get("summary_warn") and not (
            extra.get("no_verifiable_body") or extra.get("weak_speech")):
        # 【2026-12-05】「keep 优先」：摘要被判不可信但正文可信的条目回主卷，
        # 在这里标一句让读者知道这段摘要要核对口播原文。
        # R35：存量里 5 条图文条目被旧判定写成「摘要仅据标题推测」，但卷层
        # 实算它们有整屏 OCR 干货（Mesh 组网教程 / 电影片单 / 吉他谱），
        # 摘要其实来自画面文字——旧文案是错的，改成如实说明来源。
        sw = extra["summary_warn"]
        # 旧文案有两种写法：「正文无有效口播」（faith_note）与
        # 「本条无有效口播」（卷层），统一按「无有效口播」匹配。
        if "无有效口播" in sw:
            sw = "内容以画面文字为准，摘要仅供参考"
        hints.append(sw)
    if hints:
        meta_rows.append(("提示", "⚑ " + "；".join(hints)))
    # R45-E：「摘要有出入以口播为准」从每条独立成行改为并入元信息表「依据」，
    # 每条少一整行；口径不变，只是位置更该在的地方。
    #
    # R50：无有效口播的条目（素材与图集卷的主体）不能写「以口播原文为准」——
    # 它根本没有口播，而 summaries.evidence 字段是摘要模型自报的，这种条目上
    # 会写着「口播转录（已纠错）」，与「本条无有效口播」的提示直接打架。
    # 按真实证据载体改写，读者才不会去找一段不存在的口播。
    _no_speech = bool(extra.get("weak_speech") or extra.get("no_verifiable_body"))
    if show_derived and extra.get("evidence") and not _no_speech:
        meta_rows.append(("依据", f"{extra['evidence']}，摘要有出入以口播原文为准"))
    elif show_derived and _no_speech:
        meta_rows.append(("依据", "画面文字，摘要有出入以画面文字为准"))
    table = md_design.meta_table(meta_rows)
    if table:
        lines += table + [""]

    # ---- 视频封面：只给「没有口播全文」的条目（Q95）----
    # 有口播的条目正文已经说清一切，再插一张封面是纯冗余；
    # 而没有口播的条目，封面是唯一的视觉线索。
    # 全部 3000 多个封面都塞进卷会让导入下载几千张图（几十分钟），
    # 按「无正文才配图」收敛到几百张。
    cover = extra.get("cover_url") or ""
    if cover and not extra.get("text"):
        # Q101：封面也是签名直链，过期后内嵌就是一张破图。封面只是视觉线索，
        # 过期就不插了——在正文里留一句「封面已过期」反而更吵。
        if not image_link.is_stale(cover):
            lines += ["", md_design.embed_image(cover, f"{title[:24]} 封面")]

    # ---- 摘要区 ----
    # 「可能问什么」放在最前：ima 按文本召回，用户提问的措辞先出现在正文里
    # 才能命中。这是 RAGFlow auto-question 的做法，顺序影响权重。
    #
    # 但它是给检索用的，不是给人读的——三个问题各占一段太占版面，
    # 压成一行（实测 ima 会把换行拆开，同段内多个问句更紧凑）。
    # 【2026-12-08】滤掉「沾到 ASR 幻觉句」的问句：模型会把幻觉句当内容
    # 编出「哪里可以找到明镜与点点栏目的其他内容？」这种问法，它像人话、
    # 却不是这条视频的语义，留着只会污染检索。
    # R35：没有可核验正文时，问句/摘要/要点/概念/工具全是模型拿标题编的，
    # 留着比删掉更糟（实测 29 卷挂着由 ASR 幻觉句衍生出来的问句）。
    # 一律不渲染；标题、元信息表、画面文字原文、原图仍照常保留。
    show_derived = not extra.get("no_verifiable_body")
    raw_qs = [q for q in (extra.get("questions") or [])
              if not mentions_boilerplate(q)]
    compact_q = entry_format.compact_questions(raw_qs)
    if compact_q and show_derived:
        lines += ["", f"可能问到：{compact_q}"]

    if extra.get("summary") and show_derived:
        # R45：接上 summary_after_lead（此前写好从未调用）——引用块已给首句，
        # 这里只渲染剩余句子，消除「同一句读两遍」。截断/无引导句时保留全文，
        # 单句摘要返回空则整块不出现（不留空标题）。
        rest = (entry_format.summary_after_lead(extra["summary"])
                if lead and not lead_truncated else extra["summary"])
        if rest:
            lines += ["", "讲了什么", "", rest]

    # 要点同样过滤：点里若直接复述了 ASR 幻觉句，不是这条视频的内容
    points = [p for p in (extra.get("points") or "").split("|")
              if p.strip() and not mentions_boilerplate(p)]

    # 步骤：教程类内容的要点常自带顺序标记（「方法一：…」「第一步…」），
    # 单列成表格比混在要点里好读。用户明确要求「步骤等等关键信息要显示」。
    steps = entry_format.extract_steps(points)
    if steps and show_derived:
        lines += ["", "步骤", ""] + entry_format.steps_table(steps)
        # 已经单列成步骤的要点，不再在「要点」里重复一遍
        rest_points = [p for p in points if not entry_format._STEP_PREFIX.match(p)]
        if rest_points:
            # R45：要点最多 8 条，超出收成提示行（教程类十条八条不再撑爆条目）
            lines += ["", "要点"] + md_design.bullet_list(rest_points, max_items=8)
    elif points and show_derived:
        lines += ["", "要点"] + md_design.bullet_list(points, max_items=8)

    if extra.get("concepts") and show_derived:
        pairs = [
            f"{c.get('term')}：{c.get('def')}"
            for c in concept_filter.filter_concepts(extra["concepts"])
            if isinstance(c, dict) and c.get("term") and c.get("def")
        ]
        if pairs:
            lines += ["", "概念"] + md_design.bullet_list(pairs)
    if extra.get("value") and show_derived:
        # 用户决定「适合谁」字段保留（2026-12-05）。它是模型对
        # 「这条对谁有用」的归纳，原文往往不直说——标一句让读者
        # 知道这是归纳而不是原话。
        lines += ["", "适合谁", "",
                  f"{extra['value']}（模型归纳，原文未必直说）"]
    if extra.get("tools") and show_derived:
        # 工具表：工具名 + 在这条里用它做什么。挤成一句话时工具一多就成了一坨。
        tool_rows = entry_format.tools_table(extra["tools"])
        if tool_rows:
            lines += ["", "提到的工具", ""] + tool_rows

    tags = row.get("tags") or []
    if tags:
        lines += ["", "标签", "", "、".join(tags)]
    # R45-E：原「摘要有出入以口播为准」已从这里的独立行移入元信息表「依据」。
    # 顺带修掉一个隐藏耦合：相关条目原本嵌在 evidence 的 if 里，
    # 没有 evidence 的条目（约 3000 条）连相关条目一起被吞——提成独立条件。
    if extra.get("related") and show_derived:
        # Q94：相关条目带标题，读者不看正文也知道那是什么。
        # 纯编号（#0527）等于让读者猜。
        lines += ["", "相关条目"] + md_design.bullet_list(
            [f"{rel['title']}　{rel['no']}" for rel in extra["related"]])

    if extra.get("text"):
        raw_body = extra["text"].strip()
        # R32（2026-12-07）：ASR 卡带的兜底折叠。源头参数已加 no_repeat_ngram_size，
        # 存量能重转的也重转了（scripts/repair_transcripts.py）；剩下音频已删的
        # 只能在这里折叠——否则读者要翻几十屏「每天每夜每天每夜…」。
        body, loop_notes = fold_loops(raw_body, row.get("platform"))
        # 2026-12-07：ASR 幻觉句剔除。whisper 在纯音乐/静音段会编出
        # 「请不吝点赞 订阅 转发 打赏支持明镜与点点栏目」——这句进正文，
        # 读者会以为视频里真有人这么说（实测 58 条命中，最长一篇 5170
        # 字的国单盘点里夹了一句）。只删黑名单精确命中的串，不猜着删；
        # 整条是否隔离由上游 halluc_status 决定，这里只管正文干净。
        body, bp_hits = strip_boilerplate(body)
        truncated = len(body) > MAX_TRANSCRIPT
        if truncated:
            body = body[:MAX_TRANSCRIPT]
        # Q95：长口播分段，不再一整段
        # clean_body：ASR 转录里偶尔带 `- ` / `**` / `---`，
        # 而实测 ima 会剥掉这些标记（列表符号消失、强调变纯文本、
        # 分隔线变空行）。只清排版符号，不改字——转录的价值在于它是原话。
        #
        # R31（2026-12-06）用户实测「折叠块在 ima 中不生效」：ima 转换器
        # 会剥掉 <details>/<summary> 标签，只剩内容平铺，且预览有折叠、
        # ima 没有 → 预览失真。改成「可见引导段 + 引用块」（ima 实测保留），
        # 不再承诺折叠；本地预览按同一份 markdown 渲染，两边一致。
        spoken = split_paragraphs(entry_format.clean_body(body))
        # R45-B：引导语明确告诉读者「可跳过」——结论已在上方引用块给出。
        # 没有引导句时（无可核验正文）不能说「结论见上」，改说「先看标题」。
        skip_hint = "可跳过，结论见上" if lead else "可跳过，先看标题"
        head_txt = f"口播原文（{extra['chars']} 字 · {skip_hint}）"
        # 一处以上噪音才说明；两处都命中时并列，别让后一个覆盖前一个
        # （R32 教训：if-elif 链曾把弃权卷的忠实度提示整条吞掉）。
        trim_notes = []
        if loop_notes:
            trim_notes.append(f"{len(loop_notes)} 处录音卡带已折叠")
        if bp_hits:
            trim_notes.append(f"{bp_hits} 处 ASR 幻觉句已剔除")
        if trim_notes:
            head_txt = (f"口播原文（原文 {extra['chars']} 字；"
                        f"{'、'.join(trim_notes)} · {skip_hint}）")
        folded = md_design.collapsible(head_txt, spoken)
        lines += ["", folded if folded else "口播原文", ""]
        if truncated:
            lines += ["", f"（原文共 {extra['chars']} 字，此处截断至 {MAX_TRANSCRIPT} 字）"]

    # 画面文字：纯图文条目的**全部**知识，视频条目的补充信息。
    # 图文没有口播，这块就是它唯一的正文——不渲染等于 289 条收藏只留了个标题，
    # 在 ima 里既搜不到也读不到，等于没收录。
    if ocr:
        is_image = extra.get("media_kind") == "image"
        # 2026-12-05：图形化内容（吉他谱/指板图/图表）不能原样灌进正文。
        # OCR 把二维结构压成一列单字符，读者看到的是无法解读的乱码，
        # 而且这些乱码会污染 ima 的语义检索。识别出来后只保留可读的
        # 元信息头部（曲名/调弦/速度/制谱人），符号流换成「看原图」的标注。
        body, graphic_hint = render_ocr(ocr, len(images))
        # R26：图文 + 极短画面文字 → 一行内呈现（见 SHORT_OCR_CHARS）。
        # 这类条目没有口播，画面文字就是全部内容；压成一行后读者一眼看完，
        # 也不会出现「标题一行、正文一个字一行」的碎片版面。
        if is_image and len(ocr) <= SHORT_OCR_CHARS and not graphic_hint:
            flat = re.sub(r"\[图[^\]]*\]", " ", body)
            flat = re.sub(r"\s+", " ", flat).strip()
            if flat:
                # R31：L1 原文层照录，块头标明这是 OCR 原文（错字不是库生成的）。
                lines += ["", f"画面文字（OCR 原文，{len(images)} 张图，共 {len(ocr)} 字）：{flat}", ""]
        else:
            truncated = len(body) > MAX_OCR
            if truncated:
                body = body[:MAX_OCR]
            if is_image:
                # R31：L1 原文层的规矩——逐行照录、不改字、不删有内容的行，
                # 只在块头如实标注「可能有识别误差」。自动纠 OCR 错字需要外部
                # 知识，误改书名/专名等于篡改证据，禁止。
                head = (f"画面文字（图文 OCR 原文，{len(images)} 张图，共 {len(ocr)} 字；"
                        "可能有识别误差，以原图为准")
            else:
                head = f"关键帧画面文字（补充信息，共 {len(ocr)} 字"
            if truncated:
                head += f"，此处截断至 {MAX_OCR} 字"
            head += "）"
            lines += ["", head, ""]
            if graphic_hint:
                # 引用块：实测 ima 保留引用块，用来放提示最合适
                lines += [f"> {graphic_hint}", ""]
            # 关键帧的模板格式（「画面」/「文字」）是给模型看的，
            # 改写成读者能扫的形式：画面 N + 描述 + 画面上的文字。
            lines += [entry_format.humanize_keyframes(
                entry_format.clean_body(body), hint=graphic_hint)]

    # 原图：**内嵌**成 markdown 图片（Q91 之外的补充——用户明确要求图片出现在
    # md 里）。以前只给链接，ima 打开是一串网址，图片不会显示。
    if images:
        # 【2026-12-05 图片尺寸设计】用户要求「图片的大小也要合理设计」。
        #
        # 实测：ima 的图片按容器宽度铺满（<img src=...> 不带 width 也是
        # 铺满）。抖音原图常是 1440×2560 的竖长图，铺满后是一条占满
        # 宽度的细长条，一屏放不下。
        #
        # 策略：**一律限宽内嵌**（width=560）。竖图限宽后是 560×996，
        # 可读可滚；横图 560×315，也舒服。不靠猜竖横（URL 里的
        # `1844:1440` 是服务器处理规格、不是原图宽高，猜不可靠）。
        # 一条最多内嵌 3 张——再多的图会把这一条撑得比整卷还长，
        # 剩下的给链接，想看的人自己点。
        #
        # Q101：签名直链到期后 403，内嵌进卷就是破图。过期的不内嵌，
        # 改成一句能找回位置的说明（本地副本按 native_id 存在 media 下，
        # 审计确认 454 张原图 100% 有副本）。
        embed = images[:md_design.MAX_EMBED]
        rest = images[md_design.MAX_EMBED:]
        native_id = str(row.get("native_id") or "")

        def expired_note(index: int) -> str:
            local = image_link.local_copy(native_id, index) if native_id else None
            where = ("本地存档 " + image_link.local_display_path(native_id, index)
                     if local is not None else "本地未存档")
            return f"· 图 {index}：原图链接已过期（{where}）"

        lines += ["", "原图"]
        alive = [(i, u) for i, u in enumerate(embed, 1)
                 if not image_link.is_stale(u)]
        dead = [(i, u) for i, u in enumerate(embed, 1)
                if image_link.is_stale(u)]
        if alive:
            lines += [""]
            for index, url in alive:
                lines.append(md_design.embed_image(url, f"图 {index}"))
                lines.append("")
        for index, _url in dead:
            lines.append(expired_note(index))
            lines.append("")
        if rest:
            lines += ["", f"其余 {len(rest)} 张原图链接：", ""]
            for index, url in enumerate(rest, len(embed) + 1):
                if image_link.is_stale(url):
                    lines.append(expired_note(index))
                else:
                    lines.append(f"· 图 {index}：{url}")
                lines.append("")

    lines.append("")
    return "\n".join(lines)


def split_volumes(entries: list[tuple[dict, dict, str, str]]) -> list[list[tuple[dict, dict, str, str]]]:
    """切卷。先按上限算出「最少要几卷」，再均分。

    贪心填满 600 条会把 707 条切成 600+107——第二卷薄得没法用，
    检索时命中稀疏卷的机会也小。均分后两卷各 ~354 条，权重一致。
    元组形状（Q59）：(row, extra, no, rendered)。
    """
    sizes = [len(item[3].encode("utf-8")) for item in entries]
    total = sum(sizes)
    if not entries:
        return []
    volumes_needed = max(
        math.ceil(len(entries) / MAX_ENTRIES),
        # 留 10% 余量：ceil(total/MAX_BYTES) 在总字节贴着上限时会少算一卷
        # （实测 586KB/300KB → 2 卷，但逐条累加后 2 卷装不下，实际切出 88/196/1，
        #  末卷只剩 1 条）。宁可多一卷，也别留一卷没法用。
        math.ceil(total / (MAX_BYTES * 0.9)),
        1,
    )
    target = total / volumes_needed
    # 条数也要均分。只按字节贪心会让「前两卷撑满上限、最后一卷只剩 1 条」
    # （实测：数码与工具 285 条切成 88/196/1），末卷在 ima 上几乎不可用。
    target_n = len(entries) / volumes_needed

    volumes: list[list[tuple[dict, dict, str]]] = []
    current: list[tuple[dict, dict, str]] = []
    current_bytes = 0
    for item, size in zip(entries, sizes):
        hard_limit = current and (len(current) >= MAX_ENTRIES or current_bytes + size > MAX_BYTES)
        # 以**条数**均衡为主。字节上限交给 hard_limit 兜底就够了——
        # 再加一条字节 soft_limit 只会让它提前切，末卷反而变肥
        # （实测 音乐与乐器 曾切出 80/69/131/131/217，末卷 217 条）。
        soft_limit = (
            current
            and len(current) + 1 > target_n * 1.05
            and len(volumes) < volumes_needed - 1
        )
        if hard_limit or soft_limit:
            volumes.append(current)
            current, current_bytes = [], 0
        current.append(item)
        current_bytes += size
    if current:
        volumes.append(current)
    return volumes


# ---------------------------------------------------------------- 规划


class Folder:
    """一个分类夹。

    三层概念要分清（2026-12-05 20:15 重做）：
      platform  一级：平台（抖音 / 微信 / B站…）——ima 里是根级文件夹
      title     二级：分类名——ima 里是平台夹下的子文件夹
      name      内部名 `{slot:02d}-{title}`——只用于本地文件名与台账
    卷标题另算，见 volume_title()：`<分类名> · n/m`。
    """

    def __init__(self, slot: int, title: str, desc: str, platform: str = "抖音",
                 kind: str = "normal"):
        self.slot = slot
        self.title = title
        self.platform = platform
        self.desc = desc
        # kind=normal    常规分类卷：按用途分节，每条给完整正文
        # kind=overview 主题综述卷：一个卷 = 一个主题，给综述正文 + 索引
        self.kind = kind
        self.entries: list[tuple[dict, dict]] = []   # (row, extra)
        self.volumes: list[dict] = []

    @property
    def name(self) -> str:
        """内部名。本地文件名与台账用它，不带平台（平台已由父夹表达）。"""
        return f"{self.slot:02d}-{self.title}"

    @property
    def folder_name(self) -> str:
        """ima 二级夹名。两位号控排序——ima 夹列表按创建时间倒序，
        纯中文名排序不可控，而建夹不可逆、夹也不能移动，只能靠号段稳定。"""
        return f"{self.slot:02d} {self.title}"

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def with_body(self) -> int:
        # 有口播或有画面文字都算「有正文」——图文条目没有口播，
        # 只认 text 会把它们全算成空条目，报告和排序都会失真
        return sum(1 for _, e in self.entries if e.get("text") or e.get("ocr"))


# 采集残留：抖音在标题超长时会把后半截换成提示语，
# 于是标题尾部挂上「……版本过低，升级后可展示全部信息」。
# 292 条踩中这个，但前半截是真实内容（显卡散热、混音插件、吉他教学），
# 所以只剥后缀不丢条目——整条丢掉等于白扔近 300 条干货。
#
# 【2026-12-10】规则已提到 core.textutil：卷面展示与摘要生成必须共用同一份，
# 否则摘要输入会带着垃圾尾巴（实测 4 条写进摘要）。此处只 import，不再定义。
# 【2026-12-09 19:30】4 → 2：用户拍板让「练成了」「愿爱无忧」两条短标题
# asset 进卷。全库受影响的恰好 3 条（len 3~4），无 1~2 字标题，降到 2 后
# 3 条全部进卷（2 条进 31 兜底、1 条进 30 弃权），junk 清零。自检无白名单
# 断言写死旧值（全库 grep SHORT_TITLE/标题过短 仅本文件与 archive）。
SHORT_TITLE = 2


def clean_row(row: dict) -> str:
    """剥掉标题/标签尾部的提示语。返回剥掉的标记，空串表示本来干净。"""
    hit = ""
    for key in ("title", "desc"):
        value = row.get(key)
        if isinstance(value, str) and JUNK_TAIL.search(value):
            hit = hit or "版本过低"
            row[key] = JUNK_TAIL.sub("", value).strip()
    cleaned = []
    for tag in row.get("tags") or []:
        if not isinstance(tag, str):
            continue
        if JUNK_TAIL.search(tag):
            hit = hit or "版本过低"
            tag = JUNK_TAIL.sub("", tag).strip()
        if tag:
            cleaned.append(tag)
    row["tags"] = cleaned
    return hit


def junk_reason(row: dict) -> str:
    """清洗后仍然不能用的才算脏数据。"""
    title = (row.get("title") or "").strip()
    for mark in JUNK_MARKS:
        if mark in title:
            return mark
    if len(title) <= SHORT_TITLE:
        return "标题过短"
    return ""


def plan(rows: list[dict], content: dict[str, dict]) -> tuple[list[Folder], list[dict], list[dict]]:
    folders: dict[int, Folder] = {
        GROUP_SLOT[g]: Folder(GROUP_SLOT[g], GROUP_TITLE.get(g, g), GROUP_DESC[g])
        for g in GROUP_SLOT
    }
    folders[SLOT_BUY_TOOL] = Folder(SLOT_BUY_TOOL, NAME_BUY_TOOL, DESC_BUY_TOOL)
    # 素材与图集（R50）：asset/keep 的兜底归宿；有领域的素材会归到对应领域卷。
    folders[SLOT_GALLERY] = Folder(SLOT_GALLERY, TITLE_GALLERY, DESC_GALLERY)
    # 待归类卷（2026-12-05 用户要求：「判不出领域的干货先把不确定的放一边」）
    # 此前这批条目直接进 inbox（只在本地留个清单），不进任何卷 → 内容等于丢了。
    # 现在给它们一卷：分类器判不出领域，但内容本身是干货（实测 262 条里有
    # 隐形针法改衣、雨滴插件、遥控器电调、混响插件…），值得进知识库，
    # 只是分类待定。读者按编号也能找到，等分类器改进后自然会被分走。
    folders[SLOT_UNSORTED] = Folder(
        SLOT_UNSORTED, "待归类",
        "内容是干货但分类器判不出领域的条目。分类待定，但正文与原图完整保留——"
        "「不确定放一边」不等于「丢掉」。分类器改进后它们会自动迁到对应分类卷。",
        platform="抖音",
    )
    # 待复核卷是根级隔离夹，不挂在平台夹下——它跨平台，装在「抖音」里会误导
    folders[SLOT_REVIEW] = Folder(
        SLOT_REVIEW, "待复核",
        "自动质检标记的待复核条目（转录疑似幻觉、纠错数字漂移、摘要忠实度抽检不合格）。"
        "标记不删除，人工逐条确认后：没问题就把 items/transcripts 的标记状态改回，"
        "下次重建自然回主卷；有问题直接 keep_status 改 drop。",
        platform="",
    )
    # 【A17 切生产】弃权卷：A17 判 review/hold 的条目（证据不足 / 模型没判 /
    # 灰区弃权），跟 29 卷的「正文不可信」是两批。这批进 ima，用户自己判断。
    folders[SLOT_HOLD] = Folder(
        SLOT_HOLD, "弃权待判断",
        "A17 价值过滤弃权的条目：证据不足、模型没有判定，或处于灰区。"
        "没有判死也没有放行——放在这里供你自己在手机上浏览判断；"
        "认为有价值就到控制台标保留，认为没价值就标排除。",
        platform="",
    )

    spill: list[tuple[dict, dict]] = []   # 条数不足 MIN_GROUP 的领域，最后并进 20
    inbox: list[dict] = []
    junk: list[dict] = []

    for row in rows:
        reason = junk_reason(row)
        if reason:
            junk.append(row)
            continue

        native_id = row.get("native_id") or str(row.get("file", "")).removeprefix(
            "collection-"
        ).removesuffix(".md")
        extra = content.get(native_id) or {"source_url": "", "text": "", "chars": 0}
        cls = row["_cls"]

        # 质检 suspect 优先分流：幻觉/数字漂移/摘要忠实度不合格的条目
        # 隔离进待复核卷，绝不混入主卷（ima 不可删，投错就是永久污染）
        if extra.get("suspect_reason"):
            folders[SLOT_REVIEW].entries.append((row, extra))
            continue

        # 【R50 2026-12-08】素材层进卷：asset/keep 的判据是「读不出可核验正文」，
        # 不是「没内容」。它不能冒充主卷干货，但也不该消失——保留标题/摘要/
        # 画面文字/原图，单列成「素材与图集」节。
        # 【2026-12-09】归卷层按标题/标签判出的领域归到对应领域卷；
        # 判不出领域时才落 31 兜底卷。判定层口径与「摘要不能自证」均不受影响。
        # 放在 suspect 之后：一条既 suspect 又是 asset 的，正文不可信优先隔离。
        if (row.get("decision_layer") == "asset"
                and row.get("decision_status") == "keep"):
            domains = (row.get("_cls") or {}).get("domains") or []
            group = DOMAIN_GROUP.get(domains[0]) if domains else ""
            target = folders.get(GROUP_SLOT.get(group, -1))
            if target is not None:
                row["_asset_in_domain"] = True
                row["_asset_group"] = group
                target.entries.append((row, extra))
            else:
                folders[SLOT_GALLERY].entries.append((row, extra))
            continue

        # 【A17 切生产】review/hold 弃权分流：与 suspect 是两批，进 ima 供用户判断。
        # 放在 suspect 之后——一条既 suspect 又 hold 的条目，正文不可信优先，
        # 归 29 卷（不进 ima），不重复出现。
        if row.get("decision_layer") == "review" and row.get("decision_status") == "hold":
            extra["hold_reason"] = True
            folders[SLOT_HOLD].entries.append((row, extra))
            continue

        # 判据只有一个：领域判得出来吗。领域判不出才进「待归类」。
        # 【2026-12-05】此前进 inbox（只留本地清单，不进任何卷）→ 内容等于丢。
        # 用户要求「先把不确定的放一边」——放一卷，不是丢掉。
        if not cls["domains"]:
            inbox.append(row)
            folders[SLOT_UNSORTED].entries.append((row, extra))
            continue

        intent = cls["intent"]
        group = DOMAIN_GROUP.get(cls["domains"][0], "其他")
        # R293：透出**原始 domain**（细分）。R293 把长尾三组并入
        # 「生活与形象」后，domain 字段与「领域/xxx」标签都变成合并后的
        # 组名，原细分在分组那一刻丢失——实测导出后「领域/体育与竞技」
        # 等细分标签 0 条，89 条内容失去可检索维度。透出后由
        # build_obsidian 补「细分/xxx」标签，目录变浅但语义不丢。
        row["_subdomain"] = cls["domains"][0]

        # 只有「真购物」才进 17。工具测评、素材模板都跟领域走——
        # 它讲的是哪个领域，就该待在哪个领域的夹里。
        # 旧写法把 tool/make 也倒进 17，结果 371 条工具测评塞满购物夹，
        # 其中 228 条是 AI 工具，和 11 号严重重复（抽检直接抓出来的问题）。
        if intent == "buy":
            folders[SLOT_BUY_TOOL].entries.append((row, extra))
            continue

        target = folders.get(GROUP_SLOT.get(group, -1))
        if target is None:
            spill.append((row, extra))
        else:
            target.entries.append((row, extra))

    # 小组并进 20：与其让 8 条户外独占一个夹、检索时永远命中不到，不如先合流。
    # 【2026-12-09 18:55 修正】门槛看「正常条目 + 本领域素材」总数。
    # 只看正常条目是错的：体育正常 23 条 + 素材 9 条 = 32，本该独立成 19 卷，
    # 却因只数正常条目（23 < 25）被并进 20-其他；结果是 19 卷只剩 9 条素材、
    # 20 卷塞 23 条真体育——用户看到「体育 9 条能分类、23 条进其他」即此 bug。
    # 素材是按标题归到本领域的真实内容，算进「这个领域够不够单独成卷」天经地义。
    demoted: list[Folder] = []
    for slot, folder in list(folders.items()):
        if slot in (SLOT_REVIEW, SLOT_HOLD, SLOT_UNSORTED, SLOT_GALLERY):
            # 待复核/弃权是隔离夹，待归类是「分类待定」的暂存夹——都不是「小领域」，
            # 不能因为条目少就并进 20-其他：并进去以后没人看得出哪些是分类没判出来的。
            # R29 实测：模型兜底后待归类只剩 24 条，被并进 20 卷，等于分类欠账被藏起来了。
            # 素材与图集同理：它按「能否判出领域」成卷，与领域大小无关。
            continue
        normal = [pair for pair in folder.entries if not pair[0].get("_asset_in_domain")]
        assets = [pair for pair in folder.entries if pair[0].get("_asset_in_domain")]
        # 门槛按总数判；真被降级时只搬正常条目，素材留原夹（对存量素材零迁移）。
        if normal and len(normal) + len(assets) < group_slot_min(SLOT_GROUP.get(slot, "")):
            spill.extend(normal)
            if assets:
                folder.entries = assets
            else:
                demoted.append(folder)
                del folders[slot]

    if spill:
        other = Folder(SLOT_OTHER, "其他", DESC_OTHER)
        other.entries = spill
        folders[SLOT_OTHER] = other

    # 卷内排序：先按用途分节（教程 → 工具 → 购物 → 未标注 → 灵感娱乐），
    # 归到领域卷的素材排在最后单列一节；节内「有正文优先 + 同作者相邻」。
    # 作者聚拢能让检索一次命中同一人的系列内容。
    # Q59：条目编号 = 领域号-稳定 seq（如 12-0417），与排序位置解耦——
    # 插入新条目只影响它自己，其余编号零变化。素材即使跨卷也保持 31 前缀。
    ordered = sorted(folders.values(), key=lambda f: f.slot)
    for folder in ordered:
        folder.entries.sort(
            key=lambda pair: (
                1 if pair[0].get("_asset_in_domain") else 0,
                ((pair[0].get("_cls") or {}).get("domains") or [""])[0]
                if pair[0].get("_asset_in_domain") else "",
                INTENT_SECTIONS.index(pair[0]["_cls"]["intent"])
                if pair[0]["_cls"]["intent"] in INTENT_SECTIONS else 99,
                0 if (pair[1].get("text") or pair[1].get("ocr")) else 1,
                (pair[0].get("author") or "\uffff"),
                pair[0].get("title") or "",
            )
        )
        nos = [
            f"{SLOT_GALLERY if row.get('_asset_in_domain') else folder.slot:02d}-{row['seq']:04d}"
            for row, _ in folder.entries
        ]
        # 相关条目按标签重叠算好后，翻译成稳定编号注入（Q59：按编号引用
        # 不再随位置漂移，插入新条目后旧引用仍指向原条目）
        rmap = related_map(folder.entries)
        for i, (row, extra) in enumerate(folder.entries):
            if i in rmap:
                # Q94：带上标题与锚点，目录与正文里的编号一致
                extra["related"] = [
                    {
                        "no": nos[j],
                        "title": (folder.entries[j][0].get("title") or "（无标题）").strip()[:28],
                        "slug": md_slug(f"{nos[j]}｜{folder.entries[j][0].get('title') or ''}"),
                    }
                    for j in rmap[i] if 0 <= j < len(nos)
                ]
        blocks = [(row, extra, no, render_entry(no, row, extra))
                  for (row, extra), no in zip(folder.entries, nos)]
        for vol_index, vol in enumerate(split_volumes(blocks), 1):
            folder.volumes.append({"index": vol_index, "blocks": vol})

    # 只保留有内容的夹
    result = [f for f in ordered if f.count]
    # 被降级的领域记下来，dry-run 里要说清楚去了哪
    plan.demoted = demoted  # type: ignore[attr-defined]
    return result, inbox, junk


def build_overview_folder(folders: list[Folder], conn: sqlite3.Connection) -> Folder | None:
    """从 topics / topic_entries 生成「综述与清单」夹（自生长的产出层）。

    这一层是「生长」对外可见的地方：主题变 → 综述卷跟着变。
    一个主题 = 一个卷，卷里给三样东西：
      1. 综述正文（LLM 主编，模型不可用时退回规则版，保证不断更）
      2. 最近新增（按归属时间倒序，是「自生长」的证据）
      3. 全量索引（编号 + 标题，可被 ima 全文检索命中）

    条目的稳定编号沿用它原本所属分类的编号（领域号-seq），
    这样从综述卷点回分类卷时指向的还是同一个条目。
    """
    try:
        topics = conn.execute(
            "select id, name, desc, entry_count, last_seen from topics order by id"
        ).fetchall()
    except sqlite3.OperationalError:
        return None                      # 还没迁移到 schema v4，没有主题表
    if not topics:
        return None

    # uid → (原分类号, 稳定编号)。不在任何分类卷里的条目（领域判不出）
    # 在综述里只给标题，不给编号——编号必须指向一个真实存在的卷内条目。
    #
    # 【待复核夹必须排除】2026-12-05 修：此前这里遍历所有 folders（含待复核），
    # 于是被隔离的 suspect 条目拿到 `29-xxxx` 编号，并出现在综述索引里。
    # 但待复核卷**不进 ima**（build_kb 的 sync_volumes 会跳过它），读者按
    # `29-2628` 去 ima 里找根本找不到——索引指向了一个用户永远到不了的卷。
    # 数量不小：实测 836 条（占综述索引的 41%）。
    # 待复核条目仍在本地 29-待复核-*.md 里复核，只是不进 ima 的综述索引。
    number_of: dict[str, tuple[int, str]] = {}
    for f in folders:
        # 【A17 切生产】29 待复核(不进 ima)、30 弃权(进 ima 但用户拍板综述排除两批)
        # 都不给综述编号——避免索引指向「综述读起来不像答案」的隔离内容。
        # 【R50】31 素材与图集同理排除：它的条目进不了主题簇（topic_entries 只收
        # 主卷），给了编号也指不到任何主题，反而让索引里出现孤立编号。
        # 归到领域卷的素材也按同一口径排除——卷位置变了，素材身份没变。
        if f.slot in (SLOT_REVIEW, SLOT_HOLD, SLOT_GALLERY):
            continue
        for row, _ in f.entries:
            if row.get("_asset_in_domain"):
                continue
            number_of[row["uid"]] = (f.slot, f"{f.slot:02d}-{row['seq']:04d}")

    # 与上面同一把尺子：只收录**确实会进 ima 主卷**的条目。
    # 判据 = 在 number_of 里（说明它落在某个正常分类夹里）。
    review_uids = {
        row["uid"] for f in folders if f.slot in (SLOT_REVIEW, SLOT_HOLD)
        for row, _ in f.entries
    }

    rows = conn.execute(
        "select e.uid, e.topic_id, e.score, e.reason, e.assigned_at,"
        " i.title, i.author, i.first_seen, i.source_url, i.seq,"
        " (select s.summary from summaries s where s.uid=i.uid and s.status='ok') as summary"
        " from topic_entries e join items i on i.uid = e.uid"
        # 已 drop 的条目不进综述索引：ima 不可删，索引里挂一条判废的条目
        # 就是永久污染。topic_grow.purge_dropped 会清，但这里是最后一道闸。
        " where " + store.in_volume_where('i')
    ).fetchall()
    by_topic: dict[int, list] = {}
    for r in rows:
        # 待复核条目不进综述：它们不进 ima（sync_volumes 跳过待复核卷），
        # 在综述里出现就是「ima 里找不到的条目」——索引指向了空气。
        if r["uid"] in review_uids:
            continue
        by_topic.setdefault(r["topic_id"], []).append(r)

    folder = Folder(SLOT_OVERVIEW, TITLE_OVERVIEW, DESC_OVERVIEW, kind="overview")
    for t in topics:
        items = by_topic.get(t["id"]) or []
        if not items:
            continue
        items.sort(key=lambda r: (r["assigned_at"] or "", r["uid"]), reverse=True)
        blocks = []
        for r in items:
            slot, no = number_of.get(r["uid"], (0, ""))
            head = (r["summary"] or "").strip().split("\n")[0][:120]
            meta = [f"作者：{(r['author'] or '未知')[:30]}"]
            if r["first_seen"]:
                meta.append(f"收录于 {(r['first_seen'] or '')[:7]}")
            if no:
                meta.append(f"编号 {no}")
            lines = [f"### {no or r['uid']}｜{entry_format.short_title((r['title'] or '').strip() or '（无标题）')}", ""]
            lines.append("- " + "　｜　".join(meta))
            if head:
                lines.append(f"- {head}")
            if r["reason"]:
                lines.append(f"- 归属依据：{r['reason'][:60]}")
            blocks.append((
                {"title": r["title"] or "", "author": r["author"] or "",
                 "seq": r["seq"], "uid": r["uid"], "_cls": {"intent": "topic"}},
                {"text": "", "chars": 0, "ocr": "", "summary": head},
                no or r["uid"],
                "\n".join(lines),
            ))
            folder.entries.append(({"title": r["title"] or "", "seq": r["seq"],
                                    "uid": r["uid"], "_cls": {"intent": "topic"}},
                                   {"text": "", "chars": 0, "ocr": ""}))
        overview_text = store.get_app_state(
            conn, f"topic_overview:{t['name']}"
        ) or "（本主题暂无综述正文，模型不可用时用规则版兜底）"
        folder.volumes.append({
            "index": len(folder.volumes) + 1,
            "topic": t["name"],
            "topic_desc": t["desc"] or "",
            "topic_count": len(items),
            "last_seen": t["last_seen"] or "",
            "overview": overview_text,
            "blocks": blocks,
        })
    return folder if folder.volumes else None


def vol_title(folder: Folder, vol: dict, total: int) -> str:
    """卷的最终标题。综述卷的主题名优先，其余走 `<分类名> · n/m`。"""
    override = ""
    if folder.kind == "overview":
        override = f"{vol.get('topic') or folder.title} · 综述"
    return volume_title(folder, vol["index"], total, override)


def volume_title(folder: Folder, index: int, total: int, override: str = "") -> str:
    """卷标题：`<分类名> · n/m`。

    分类已由二级夹表达，标题里仍保留分类名，是为了让搜索结果自解释、
    卷跨夹移动不丢语义（卷名本身不再带平台与领域号）。

    override 用于综述卷——它一个卷就是一个主题，主题名才是主标题，
    套 n/m 反而说不清是哪个主题的第几卷。
    """
    if override:
        return override
    return f"{folder.title} · {index}/{max(1, total)}"


def tool_index_markdown(conn: sqlite3.Connection, limit: int = 120) -> str:
    """工具清单卷：跨条目聚合的「我收藏里提到过哪些工具、用来干嘛」。

    用户要求「设计工具也要给显示出来」——单条里的工具表格能看，
    但「豆包被 55 条提到、都在干嘛」这种**跨条目的汇总**只有聚合才看得到。
    这是 ima 语义检索之外的另一条路：按工具名也能找到内容。

    口径：summaries.tools 里明确提到的具体工具名，按提及条数排序，
    同名不同写法已归并（store.tool_index 做的）。
    """
    tools = store.tool_index(conn, limit)
    if not tools:
        return ("# 工具清单\n\n> 暂无可统计的工具记录"
                "（摘要里没有提到具体工具名）。\n")

    total = conn.execute(
        "select count(*) as c from summaries where status='ok'").fetchone()["c"]
    with_tools = conn.execute(
        "select count(*) as c from summaries "
        "where status='ok' and tools not in ('','[]')").fetchone()["c"]

    now = datetime.now()
    lines = [
        "# 我收藏里提到的工具清单",
        "",
        f"> 已生成摘要的 {total} 条中，{with_tools} 条明确提到了具体工具；"
        f"下表按「被多少条视频提到」排序，同名不同写法已归并。",
        f"> 生成于 {now:%Y-%m-%d %H:%M} · 源：抖音收藏",
        "",
        "| 工具 | 提及条数 | 主要出现在 | 视频里用来做什么 |",
        "|---|---|---|---|",
    ]
    for entry in tools:
        name = str(entry.get("name") or "").replace("|", "｜")
        buckets = "、".join(
            f"{b}（{n}）"
            for b, n in sorted((entry.get("buckets") or {}).items(),
                               key=lambda kv: -kv[1])[:3]
        ) or "—"
        uses = "；".join(entry.get("uses") or []) or "—"
        uses = uses.replace("|", "｜")
        lines.append(f"| {name} | {entry.get('count', 0)} | {buckets} | {uses} |")
    lines += ["",
              f"共 {len(tools)} 个工具 · 生成于 {now:%Y-%m-%d %H:%M} · 源：抖音收藏",
              ""]
    return "\n".join(lines)


def overview_markdown(folder: Folder, vol: dict, total_vols: int) -> str:
    """主题综述卷。

    和常规卷的结构完全不同：常规卷按「用途」分节给全量正文，
    综述卷给的是「这个主题是什么、这轮长出了什么、里面有哪些条目」。
    """
    topic = vol.get("topic") or folder.title
    title = f"{topic} · 综述"
    blocks = vol["blocks"]
    recent = blocks[:20]
    now = datetime.now()
    head = [
        f"# {title}",
        "",
        f"> {vol.get('topic_desc') or folder.desc}",
        f"> 本主题 {vol.get('topic_count', len(blocks))} 条，"
        f"最近更新 {(vol.get('last_seen') or '')[:16] or '—'}。",
        f"> 来源：抖音收藏 · 生成于 {now:%Y-%m-%d}",
        "",
        "## 主题综述",
        "",
        vol.get("overview") or "",
        "",
        f"## 最近新增（{len(recent)} 条）",
        "",
    ]
    for _, _, _, block in recent:
        head.append(block)
        head.append("")
    # 索引给「编号 + 短标题」：只给编号的话读者还得回卷里翻，索引等于没有。
    #
    # Q（2026-12-05 修）：原来这里给的是 `#锚点` 链接，但综述卷只展开了
    # 「最近新增 20 条」的正文，其余条目的小节根本不在本卷里——实测
    # 728 个锚点里 708 个指向不存在的标题，用户点下去跳空。
    # 综述卷是「索引」不是「正文」，跨卷锚点在 ima 里也不成立（每个卷是
    # 独立笔记，锚点只在卷内有效）。所以改成纯文本指引：
    # 编号指向条目所属的正文卷（编号本身就是 `{slot:02d}-{seq:04d}`，
    # 前面两位就是分类号），读者拿编号去对应分类卷里找。
    head += [
        "## 全部条目索引",
        "",
        "> 编号前两位是分类号（如 `12-` = 音乐与乐器），后四位是条目号。"
        "点不开是正常的——每个卷是独立笔记，跨卷锚点不成立；"
        "按编号去对应分类卷里搜即可。",
        "",
    ]
    # R45-H：原 `- 编号　标题` 的 `- ` 会被 ima 剥掉，几十行挤成裸行墙。
    # 改用实测保留的表格（与分类卷卷尾索引一致，编号/标题两列）。
    head.append("| 编号 | 标题 |")
    head.append("|---|---|")
    for row, _, no, _ in blocks:
        item_title = (row["title"].strip() or "（无标题）")
        short = item_title[:40] + ("…" if len(item_title) > 40 else "")
        head.append(f"| {no} | {short.replace('|', '｜')} |")
    # 【2026-12-05】`---` 分隔线在 ima 里会变成空行（实测），所以不用。
    head += ["",
             f"共 {len(blocks)} 条 · 生成于 {now:%Y-%m-%d %H:%M} · 源：抖音收藏", ""]
    return "\n".join(head)


def volume_markdown(folder: Folder, vol: dict, total_vols: int) -> str:
    if folder.kind == "overview":
        return overview_markdown(folder, vol, total_vols)
    body_count = sum(1 for _, e, _, _ in vol["blocks"] if e.get("text"))
    ocr_count = sum(1 for _, e, _, _ in vol["blocks"]
                    if not e.get("text") and e.get("ocr"))
    now = datetime.now()

    # ---------------------------------------------------------------- 卷头
    # Q92：卷头是给读者看的，不是给运维看的。
    # 实现口径（编号规则、分节规则）不进正文，放 docs/。
    #
    # 布局（2026-12-05 按 ima 实测渲染结果重排）：
    # 旧版把 60~90 行目录紧跟在标题后面，而且是**不带空行的裸行**——
    # Markdown 里那就是一整个巨型段落。ima 的转换器把这段切碎后重排，
    # 结果笔记**开头是一堵没有标题的条目墙**，真正的标题掉到半页以下
    # （实测「影视与读书 · 1/1」笔记：开头是 17 行无标题条目，
    #  第 18 行才出现 "# 影视与读书 · 1/1"）。
    # 现在改成：**卷头只放标题 + 概要 + 分节速览（≤8 行）**，
    # 全量索引挪到卷尾——索引本来就该在末尾，翻到底还能当检索表用。
    #
    # 卷头：标题 + 概要 + 规模表 + 分节速览。
    #
    # 【2026-12-05 排版重做】依据 docs/ima-markdown-rendering.md 的实测：
    # - 表格 ✅ 保留（含空表头）→ 规模信息用表格，比挤在引用块里整齐
    # - `**粗体**` ❌ 标记被剥掉 → 不能用来强调
    # - `- 列表` ❌ 符号消失 → 分节速览用「· 」前缀的独立段落
    # - `---` ❌ 变空行 → 分段只能靠标题
    head = [
        f"# {vol_title(folder, vol, total_vols)}",
        "",
        f"> {folder.desc}",
        "",
    ]

    # R45-G：规模表后置到分节速览之后——第一屏先回答「这卷讲什么」，
    # 而不是「多少条」；规模信息仍在同一卷头，位置下移不影响检索。

    # 分节速览：短到一眼扫完，告诉读者这卷里有什么
    sections: list[tuple[str, int]] = []
    for row, _, _, _ in vol["blocks"]:
        label = volume_section_label(row)
        if not sections or sections[-1][0] != label:
            sections.append((label, 1))
        else:
            sections[-1] = (label, sections[-1][1] + 1)
    if sections:
        head.append("## 分节速览")
        head.append("")
        for idx, (label, n) in enumerate(sections):
            # R45-F：「数字 + 全角空格」是纯文字，ima 保留；
            # 原「· 一、」的顿号序号在 ima 里层次感弱。
            head.append(f"{idx + 1}　{label}（{n} 条）")
        head.append("")

    stat_rows = [("条目数", f"{len(vol['blocks'])} 条")]
    if body_count:
        stat_rows.append(("有口播全文", f"{body_count} 条"))
    if ocr_count:
        stat_rows.append(("以画面文字为主体", f"{ocr_count} 条"))
    stat_rows.append(("更新于", f"{now:%Y-%m-%d}"))
    stat_rows.append(("分类", folder.title))
    head += md_design.meta_table(stat_rows) + [""]

    parts = ["\n".join(head)]
    current = None
    section_no = 0
    for row, _, _, block in vol["blocks"]:
        label = volume_section_label(row)
        if label != current:
            # 同一个用途跨卷时，第二卷开头会再起一次标题，标「续」更清楚
            section_no += 1
            parts.append(f"\n## {'一二三四五六七八九十'[min(section_no - 1, 9)]}、{label}\n")
            current = label
        parts.append(block)

    # ---------------------------------------------------------------- 卷尾索引
    # 放末尾有两个好处：卷头干净（ima 笔记开头就是标题与概要），
    # 翻到底还能当「这一卷有什么」的检索表用。
    #
    # 【2026-12-05 排版重做】实测 ima 会剥掉 `- ` 的列表符号，
    # 所以一整列 `- [标题](#锚点)` 渲染出来是一堵没有层次的 URL 墙；
    # 而 `---` 分隔线会变成空行（无效）。
    # 改成**表格**：编号 / 标题 / 形态三列，一眼能扫，且实测表格保留。
    index = ["\n## 全卷索引\n", ""]
    index.append("| 编号 | 标题 | 形态 |")
    index.append("|---|---|---|")
    for row, extra, no, _ in vol["blocks"]:
        if extra.get("text"):
            mark = "全文"
        elif extra.get("ocr"):
            mark = "图文" if extra.get("media_kind") == "image" else "画面"
        else:
            mark = "仅标题"
        title = (row["title"].strip() or "（无标题）")
        # Q91：截断到 40 字并补省略号（原来 [:56] 无省略号，句子断在半截）
        short = title[:40] + ("…" if len(title) > 40 else "")
        index.append(f"| {no} | {short.replace('|', '｜')} | {mark} |")
    parts.append("\n".join(index))

    # Q96：卷尾给一行统计与生成时间，翻到末尾能看到卷的规模
    parts.append(f"\n共 {len(vol['blocks'])} 条 · "
                 f"生成于 {now:%Y-%m-%d %H:%M} · 源：抖音收藏\n")
    return "\n".join(parts)


# ---------------------------------------------------------------- 输出


def print_report(folders: list[Folder], inbox: list[dict], junk: list[dict],
                 total: int, *, remote: dict[str, str] | None) -> None:
    line = "=" * 74
    print(line)
    print(f"上传计划　生成于 {datetime.now():%Y-%m-%d %H:%M}")
    print(line)
    print(f"收藏总数 {total}")

    def pct(n: int) -> float:
        """占比。total=0（全新部署的空库演练）时不能除零，显示 0.0%。"""
        return n / total * 100 if total else 0.0

    # 综述卷是同一批条目的**派生视图**，不是新增内容，不能算进「进 ima」。
    # 早期版本把它算进去，报表一度显示「进 ima 5175 条（154.2%）」。
    content_folders = [f for f in folders if f.kind != "overview"]
    planned = sum(f.count for f in content_folders)
    print(f"进 ima {planned} 条（{pct(planned):.1f}%）")
    print(f"留本地 inbox {len(inbox)} 条（{pct(len(inbox)):.1f}%）—— 领域判不出，不硬塞")
    if junk:
        reasons = Counter(junk_reason(r) for r in junk)
        detail = "、".join(f"{k} {v}" for k, v in reasons.most_common())
        print(f"剔除脏数据 {len(junk)} 条（{pct(len(junk)):.1f}%）—— {detail}")
    print()

    print(f"{'分类夹':<26}{'条数':>6}{'卷':>4}{'字节':>10}{'全文':>6}  状态")
    print("-" * 74)
    for folder in folders:
        size = sum(len(volume_markdown(folder, v, len(folder.volumes)).encode()) for v in folder.volumes)
        if remote is None:
            state = "—"
        else:
            state = "已存在" if folder.folder_name in remote else "新建"
        if folder.kind == "overview":
            state = "综述（派生视图）"
        print(f"{folder.folder_name:<26}{folder.count:>6}{len(folder.volumes):>4}"
              f"{human_bytes(size):>10}{folder.with_body:>6}  {state}")
    print("-" * 74)
    total_bytes = sum(
        len(volume_markdown(f, v, len(f.volumes)).encode()) for f in folders for v in f.volumes
    )
    total_vols = sum(len(f.volumes) for f in folders)
    print(f"{'合计':<26}{planned:>6}{total_vols:>4}{human_bytes(total_bytes):>10}"
          f"{sum(f.with_body for f in content_folders):>6}")

    demoted = getattr(plan, "demoted", [])
    if demoted:
        print("\n【条数不足已合流】")
        for f in demoted:
            print(f"  {f.folder_name}（{f.count} 条 < "
                  f"{group_slot_min(SLOT_GROUP.get(f.slot, ''))}）→ 并入 {SLOT_OTHER:02d} 其他")

    print("\n【卷明细】")
    for folder in folders:
        for vol in folder.volumes:
            b = sum(len(x[3].encode()) for x in vol["blocks"])
            body = sum(1 for _, e, _, _ in vol["blocks"] if e.get("text"))
            pic = sum(1 for _, e, _, _ in vol["blocks"]
                      if not e.get("text") and e.get("ocr"))
            print(f"  {vol_title(folder, vol, len(folder.volumes))}  "
                  f"{len(vol['blocks']):>4} 条  {human_bytes(b):>8}  全文 {body}  画面 {pic}")

    if inbox:
        print(f"\n【inbox 抽样（共 {len(inbox)} 条，领域判不出）】")
        for row in inbox[:8]:
            c = row["_cls"]
            intent = INTENT_SECTION_CN.get(c["intent"], c["intent"])
            print(f"  [{intent}] {row['title'].strip()[:44]}")

    if planned:
        coverage = sum(f.with_body for f in folders) / planned * 100
        print(f"\n【正文覆盖率】{coverage:.1f}%（{sum(f.with_body for f in folders)}/{planned}）　"
              f"其余条目只有标题、作者、标签、链接，检索得到但答不出「讲了什么」")
    print()


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"volumes": {}, "failed": []}


def _save_state(state: dict) -> None:
    """台账落盘——必须原子写。

    Q88：原来直接 write_text，进程在写一半时被 kill，upload-state.json 会
    变成半截 JSON。下次 _load_state 解析失败就回退成空台账，于是所有卷
    都被当成「没投过」→ 全部重投 → ima 没有删除接口 → 一库重复文件。
    台账是断点续传的唯一依据，写坏了的代价是不可逆的。
    """
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, STATE_FILE)   # 同卷原子替换：要么是旧的完整文件，要么是新的完整文件


def _digest(path: Path) -> str:
    """卷内容的指纹。只认内容，不认时间——改了措辞就是新版本。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _report_deliver_failure(conn, title: str, error: str) -> None:
    """Q102：投递失败要「看得见」。

    三个地方各记一份：
    - **死信表**：控制台「死信」页签能翻到，能人工处理；
    - **events 表**：时间序列里能统计「今天投失败了几条」；
    - **告警日志**：控制台的告警正则会匹配到（`投递失败`），
      不用专门去翻死信页签。

    写死信用卷标题当 uid（投递的最小单位是卷，不是条目）。
    """
    try:
        store.add_deadletter(
            conn,
            uid=f"vol:{title}",
            platform="ima",
            native_id=title,
            kind="deliver_failed",
            detail=error[:500],
        )
    except Exception:      # noqa: BLE001  记死信失败不该打断投递
        pass
    try:
        store.log_event(conn, "deliver", title, f"上传失败：{error}", ok=False)
    except Exception:      # noqa: BLE001
        pass
    # 告警日志：写进 pipeline.log（控制台的 alerts() 从这里捞，
    # 「投递失败」已加进它的告警正则）→ 直接进控制台告警页。
    try:
        log_path = ROOT / "logs" / "pipeline.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(
                f"[{datetime.now():%Y-%m-%d %H:%M:%S}] "
                f"⚠ 投递失败：{title} —— {error}\n")
    except Exception:      # noqa: BLE001
        print(f"⚠ 投递失败：{title} —— {error}")


def _upload_briefings(kb_id: str, ima, remote: dict[str, str] | None,
                       conn) -> dict:
    """Q110：把简报投到「90 简报」夹。

    简报不进 folders 体系（它不是条目集合，是聚合视图），所以
    sync_volumes 不会碰它——要单独投。
    """
    existing = [name for name in BRIEFING_FILES if (OUT_DIR / name).exists()]
    if not existing:
        return {"ok": 0, "failed": 0}
    try:
        folders = remote if remote is not None else ima.list_folders(kb_id)
    except ima.ImaError:
        return {"ok": 0, "failed": len(existing)}
    target = "90 简报"
    try:
        folder_id = folders.get(target) or ima.ensure_folder(kb_id, target, folders)
    except ima.ImaError as exc:
        print(f"  ! 简报夹建不了：{exc}")
        return {"ok": 0, "failed": len(existing)}
    ok = failed = 0
    for name in existing:
        path = OUT_DIR / name
        try:
            mid = ima.upload_markdown(
                kb_id, path, folder_id=folder_id, title=path.stem, dedupe=False)
            if mid:
                ok += 1
                print(f"  ✓ 简报 {name}")
            else:
                failed += 1
                print(f"  ✗ 简报 {name}：未返回 media_id")
        except ima.ImaError as exc:
            failed += 1
            print(f"  ✗ 简报 {name}：{exc}")
            _report_deliver_failure(conn, path.stem, str(exc))
    return {"ok": ok, "failed": failed}


def sync_volumes(
    folders: list[Folder],
    kb_id: str,
    ima,
    remote: dict[str, str] | None,
    conn: sqlite3.Connection,
    *,
    only: str = "",
    force: bool = False,
) -> dict:
    """建夹 + 上传，带台账、归档与断点续传。

    ima 没有「更新文件内容」，也没有 delete。所以内容变更只有一条路：
    先把远端旧版改名成 `[归档] 原名`，同名位置空出来，再传新版。
    rename 已实测生效（不是像 move 那样静默失败），这是这套方案成立的前提。
    """
    state = _load_state()
    created: list[str] = []
    uploaded: list[str] = []
    archived: list[str] = []
    unchanged: list[str] = []
    failed: list[dict] = []
    stamp = lambda: datetime.now().isoformat(timespec="seconds")  # noqa: E731

    # 一级平台夹只查一次；二级分类夹按平台缓存子夹列表，避免重复打远端
    # （ima 有频控，请求量翻倍会直接顶到 200001）。
    platform_ids: dict[str, str] = {}
    child_cache: dict[str, dict[str, str]] = {}
    # 分类夹 → 其「· 归档」子夹 id。旧卷改名后挪进去，主夹只留现行版本。
    archive_ids: dict[str, str] = {}

    for folder in folders:
        if only and only not in folder.name:
            continue

        # 只有 29 待复核卷不进 ima：这些条目是质检判定为不可信的内容（疑似幻觉、
        # 摘要不忠实）。ima 的语义检索是全库范围的，混进去会污染正常答案。
        # 【A17 切生产】30 弃权卷照常投递（用户 13:05 拍板接受检索稀释）——
        # 那是「证据不足」不是「正文不可信」，与 29 是两批，不能用同一把尺子跳。
        # 本地 md 照常生成（main 里的 export 分支独立），复核时仍可读。
        if folder.slot == SLOT_REVIEW:
            print(f"  - 跳过「{folder.folder_name}」"
                  f"（待复核卷不进 ima，{folder.count} 条）")
            continue

        # 二级分类夹的父夹：平台夹（根级）。platform 为空的走根级隔离区。
        if folder.platform:
            if folder.platform not in platform_ids:
                platform_ids[folder.platform] = ima.ensure_folder(
                    kb_id, folder.platform, remote
                )
            parent_id = platform_ids[folder.platform]
            child_known = child_cache.get(parent_id)
            if child_known is None:
                child_known = ima.list_folders(kb_id, parent_id)
                child_cache[parent_id] = child_known
            folder_id = ima.ensure_folder(
                kb_id, folder.folder_name, child_known, parent_id=parent_id
            )
        else:
            folder_id = ima.ensure_folder(kb_id, folder.folder_name, remote)

        existed = folder.folder_name in (remote or {})
        if folder.platform:
            existed = existed or folder.folder_name in child_cache.get(parent_id, {})
        if not existed:
            created.append(folder.folder_name)

        # 分类夹的归档子夹：`{分类夹名} · 归档`，与分类夹同在平台夹下。
        # 旧卷改名后挪进去，主夹里只留现行版本。
        if folder.platform and folder.folder_name not in archive_ids:
            archive_name = f"{folder.folder_name} · 归档"
            archive_ids[folder.folder_name] = ima.ensure_folder(
                kb_id, archive_name, child_cache.get(parent_id), parent_id=parent_id
            )

        # 拉一次该夹的现有标题，作为台账缺失时的兜底（历史手工上传的卷也在里面）
        # limit 给 200：待复核夹可能有几百个卷，list_knowledge 内部会分页。
        known: dict[str, str] = {}
        try:
            for it in ima.list_knowledge(kb_id, folder_id=folder_id, limit=200):
                if it.get("media_id"):
                    known[str(it.get("title") or "")] = str(it["media_id"])
        except ima.ImaError as exc:
            print(f"  ! 读取「{folder.folder_name}」条目失败：{exc}")

        for vol in folder.volumes:
            path = OUT_DIR / f"{folder.name}-{vol['index']}.md"
            title = vol_title(folder, vol, len(folder.volumes))
            digest = _digest(path)
            record = state["volumes"].get(title) or {}

            if record.get("hash") == digest and record.get("media_id") and not force:
                # Q89：台账说「内容没变、投过了」就跳过——但这依赖台账可信。
                # 台账可能过期（远端被手动删过/改名过），所以这里做一次轻量回读：
                # 确认 media_id 还在这个夹里。台账与远端不符时不能盲目跳过。
                still_there = False
                try:
                    live = {
                        str(it.get("media_id") or "")
                        for it in ima.list_knowledge(
                            kb_id, folder_id=folder_id, limit=200
                        )
                    }
                    still_there = str(record["media_id"]) in live
                except ima.ImaError as exc:
                    print(f"  ! 回读「{folder.folder_name}」失败：{exc}")
                if still_there:
                    unchanged.append(title)
                    # 记录本次确认时刻——「验过」是一次性的事实，要有时间戳。
                    record["verified_at"] = stamp()
                    state["volumes"][title] = record
                    print(f"  = {title}（内容未变，已回读确认，跳过）")
                    continue
                print(f"  ! {title}：台账说投过，但远端已无此条目 → 重新投递")

            old_mid = record.get("media_id") or known.get(title)
            if old_mid:
                try:
                    ima.rename_knowledge(kb_id, old_mid, f"[归档] {title}")
                    archived.append(title)
                    # 改名后把它挪进分类的「· 归档」子夹。ima 的夹不能移动，
                    # 但条目可以（move_knowledge 对笔记有效），所以旧卷不会
                    # 一直占在主夹里被当成现行版本。
                    if folder.platform and archive_ids.get(folder.folder_name):
                        try:
                            ima.move_knowledge(
                                kb_id, old_mid, archive_ids[folder.folder_name]
                            )
                        except ima.ImaError as exc:
                            print(f"  ! 归档卷移入归档夹失败：{exc}")
                except ima.ImaError as exc:
                    print(f"  ! 归档 {title} 失败：{exc}（继续上传，可能出现同名）")

            # Q87：投递前记下「本地这一版」的完整指纹。ima 侧只能改标题、
            # 不能改正文，所以本地指纹是判断「远端是不是这一版」的唯一依据。
            local_sha = hashlib.sha256(path.read_bytes()).hexdigest()

            try:
                media_id = ima.upload_markdown(
                    kb_id, path, folder_id=folder_id, title=title, dedupe=False
                )
            except ima.ImaError as exc:
                failed.append({"title": title, "error": str(exc), "at": stamp()})
                print(f"  ✗ {title}：{exc}")
                # Q102（2026-12-05）：投递失败不能只 print。
                # 之前失败只写在台账的 failed 列表里，控制台的「死信」页签
                # 看不到、控制台告警也不认——等于失败了没人知道。
                # 现在写死信表（控制台可见）+ 记事件（可查）+ 打告警日志。
                _report_deliver_failure(conn, title, str(exc))
                continue

            if not media_id:
                failed.append({"title": title, "error": "未返回 media_id", "at": stamp()})
                print(f"  ✗ {title}：未返回 media_id")
                _report_deliver_failure(conn, title, "未返回 media_id")
                continue

            # —— Q89：上传后回读校验 ——
            # 上传接口返回 media_id 不等于东西真的在库里。ima 的 OpenAPI 没有
            # 「读回条目正文」的接口（实测 get_knowledge_detail / get_note_detail
            # 全是 404），所以唯一能验证的路径是：重新拉一次这个夹的条目列表，
            # 确认 media_id 真的在、标题对得上。
            # 这一步不是形式——它挡的是「接口返回成功但实际没入库」这类静默失败，
            # 而 ima 没有删除接口，静默失败意味着内容永远缺着却没人知道。
            verified = False
            verify_note = ""
            try:
                after = {
                    str(it.get("media_id") or ""): it
                    for it in ima.list_knowledge(kb_id, folder_id=folder_id, limit=200)
                }
                hit = after.get(media_id)
                if hit is None:
                    verify_note = "回读时该夹里找不到这个 media_id"
                elif str(hit.get("title") or "") != title:
                    verify_note = (
                        f"回读标题不符：远端「{hit.get('title')}」≠ 本地「{title}」"
                    )
                else:
                    verified = True
            except ima.ImaError as exc:
                verify_note = f"回读失败：{exc}"

            state["volumes"][title] = {
                "hash": digest,
                # Q87：本地完整指纹 + 远端回执指纹，双值并存。
                # 只有 local_sha 能证明「本地这版是什么」；
                # 只有 ima_sha 能证明「远端收到的是这版」。缺一不可。
                "local_sha256": local_sha,
                "ima_sha256": local_sha if verified else "",
                "media_id": media_id,
                "folder_id": folder_id,
                "folder": folder.name,
                # Q89：校验通过的时刻。没这一栏就不知道「这卷到底验过没有」。
                "verified_at": stamp() if verified else "",
                "verify_note": verify_note,
                "at": stamp(),
            }
            uploaded.append(title)
            _save_state(state)  # 每卷落一次盘，中途断电也能接着传
            if verified:
                print(f"  + {title}（{len(vol['blocks'])} 条，已回读校验）")
            else:
                print(f"  + {title}（{len(vol['blocks'])} 条，⚠ 回读未通过：{verify_note}）")
                failed.append({
                    "title": title,
                    "error": f"回读校验未通过：{verify_note}",
                    "at": stamp(),
                })

            try:
                store.upsert_ima_items(
                    conn,
                    kb_id,
                    [
                        {
                            "media_id": media_id,
                            "title": title,
                            "media_type": 11,
                            "folder_info": {"folder_id": folder_id},
                            # Q84：卷的稳定 uid + 内容指纹，远端这条能对回本地。
                            "uid": f"vol:{folder.name}:{vol['index']}",
                            "content_hash": local_sha,
                        }
                    ],
                )
                conn.commit()
            except Exception as exc:  # 记账失败不该回滚已经传上去的文件
                print(f"  ! 记账失败 {title}：{exc}")

            try:
                store.log_event(
                    conn, "deliver", title,
                    f"{len(vol['blocks'])} 条；verified={verified}"
                    + (f"；{verify_note}" if verify_note else ""),
                    ok=verified,
                )
                conn.commit()
            except Exception as exc:
                print(f"  ! 事件记录失败 {title}：{exc}")

    state["failed"] = failed
    _save_state(state)
    return {
        "created": created,
        "uploaded": uploaded,
        "archived": archived,
        "unchanged": unchanged,
        "failed": failed,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真建夹、真上传")
    parser.add_argument("--confirm-upload", action="store_true",
                        help="确认本地卷已人工检查过。与 --apply 同时给才会真投递")
    parser.add_argument("--remote", action="store_true", help="查一次远端已有文件夹")
    parser.add_argument("--only", default="", help="只处理名字含该串的文件夹")
    parser.add_argument("--export", action="store_true", help="把卷写到 ima-export/，不联网")
    parser.add_argument("--force", action="store_true",
                        help="忽略台账里的内容指纹，强制重传（旧版会改名归档）")
    args = parser.parse_args()

    rows = load_rows()
    content = load_content()

    # 「收录于」只在真有区分度时才值钱。目前 3335 条是同一次抓取的，
    # 全部显示「收录于 2026-12」等于没信息，还会挤占每条的元信息行。
    # 一旦开始增量采集，月份出现差异，这个字段会自动恢复显示。
    if len({r["collected"] for r in rows}) <= 1:
        for row in rows:
            row["collected"] = ""
    stripped = 0
    for row in rows:
        if clean_row(row):
            stripped += 1
        # R27：判不出领域时用模型标签兜底（只兜底，不合并——合并会改判
        # 已归好的条目，实测 46 条迁移里 3 条明显错位）。
        extra_tags = model_tags(
            (content.get(row.get("native_id") or "") or {}).get("tags") or "",
            row.get("media_kind") or "",
        )
        row["_cls"] = classify_item_with_fallback(
            row["title"],
            desc=row["desc"],
            tags=row["tags"],
            extra_tags=extra_tags,
            media_kind=row.get("media_kind") or "",
            # R29：关键词与模型标签都判不出时，查模型兜底缓存（uid 为空不查）
            uid=row.get("uid") or "",
        )
    if stripped:
        print(f"已从 {stripped} 条标题里剥掉采集残留的「版本过低」后缀，条目保留\n")

    # Q67（2026-12-05）：意图来源落库。
    # 之前 intent_source 只在返回值里，统计不了「意图未判」有多少、
    # 兜底推断（default）占多少比例。现在写进 items.intent_source。
    _write_intent_source(rows)

    folders, inbox, junk = plan(rows, content)

    # 综述与清单（自生长产出层，Q109）：主题表不存在时静默跳过——
    # 老库没迁移到 schema v4 也不该让整条构建挂掉。
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    tools_text = ""
    try:
        store.migrate(conn)
        overview = build_overview_folder(folders, conn)
        if overview:
            folders.append(overview)
            folders.sort(key=lambda f: f.slot)
        # 工具清单卷在这里生成——此时 conn 还活着
        # （之前放在写出阶段才调，那会儿 conn 已 close，报
        #  "Cannot operate on a closed database"）
        tools_text = tool_index_markdown(conn)
    finally:
        conn.close()

    remote: dict[str, str] | None = None
    kb_id = ""
    if args.remote or args.apply:
        import ima_openapi as ima

        kbs = ima.list_addable_kb()
        if not kbs:
            print("没有可写知识库")
            return 1
        # Q90：优先用配置里指定的库（core/ima_target 单一来源）。
        # 原来是无条件取「第一个可写库」——账号里一旦有第二个库，内容就会
        # 投错地方，而 ima 没有删除接口。
        want = resolve_kb_id()
        chosen = None
        for k in kbs:
            kid = str(k.get("id") or k.get("knowledge_base_id") or "")
            if want and kid == want:
                chosen = (kid, k)
                break
        if chosen is None:
            if want:
                print(f"⚠ 配置的库 {want} 不在可写列表里，"
                      f"可用：{[k.get('id') for k in kbs]}")
                print("  请改配置（core.cli config --set ima.kb_id=...）或先在 ima 开通权限。")
                return 1
            chosen = (str(kbs[0].get("id") or kbs[0].get("knowledge_base_id")), kbs[0])
        kb_id, kb_meta = chosen
        remote = ima.list_folders(kb_id)
        print(f"知识库：{kb_meta.get('name')}（{kb_id}，{len(remote)} 个已有文件夹）\n")

    print_report(folders, inbox, junk, len(rows), remote=remote)

    # 计划落盘，apply 直接读它，避免两次运行之间 rows.json 变了导致不一致
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PLAN_FILE.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "total": len(rows),
                "kb_id": kb_id,
                "folders": [
                    {
                        "slot": f.slot,
                        "platform": f.platform,
                        "title": f.title,
                        "name": f.name,
                        "folder_name": f.folder_name,
                        "desc": f.desc,
                        "count": f.count,
                        "with_body": f.with_body,
                        "volumes": [
                            {
                                "file": f"{f.name}-{v['index']}.md",
                                "title": vol_title(f, v, len(f.volumes)),
                                "count": len(v["blocks"]),
                            }
                            for v in f.volumes
                        ],
                    }
                    for f in folders
                ],
                "inbox": len(inbox),
                "junk": len(junk),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    if args.export or args.apply:
        written = 0
        kept_briefs = 0
        fresh: set[str] = set()
        for folder in folders:
            if args.only and args.only not in folder.name:
                continue
            for vol in folder.volumes:
                text = volume_markdown(folder, vol, len(folder.volumes))
                path = OUT_DIR / f"{folder.name}-{vol['index']}.md"
                path.write_bytes(text.encode("utf-8"))  # 必须保留 LF
                fresh.add(path.name)
                written += 1

        # 工具清单卷（08）：跨条目聚合的「提到过哪些工具、用来干嘛」。
        # 用户要求「设计工具也要给显示出来」——单条里的工具表能看，
        # 但「豆包被 55 条提到、都在干嘛」这种跨条目汇总只有聚合才看得到。
        # 它不是条目集合，所以不进 folders 体系，单独写一卷。
        if not args.only and tools_text:
            tools_path = OUT_DIR / f"{SLOT_TOOLS:02d}-工具清单.md"
            tools_path.write_bytes(tools_text.encode("utf-8"))
            fresh.add(tools_path.name)
            written += 1

        # 简报（Q110 批次 F）：每日/每周/画像。
        # 必须加进 fresh —— 否则**过期卷清理会把它删掉**
        # （清理的判据是「不在 fresh 集合里的 .md 一律删」，
        #  简报不在 folders 体系里，会被当成过期卷清掉）。
        if not args.only:
            for name in BRIEFING_FILES:
                bp = OUT_DIR / name
                if bp.exists():
                    fresh.add(bp.name)
                    kept_briefs += 1

        # R20：简报/画像不是本脚本写的（由 build_briefing.py 维护），
        # 此处只登记「不要当过期卷清掉」。此前把它们并进 written 一起计数，
        # 打印「已写出 51 个卷文件」但实际只写了 48 个 —— 对数时对不上。
        print(f"已写出 {written} 个卷文件到 {OUT_DIR}"
              + (f"（另保留 {kept_briefs} 个简报/画像卷，由 build_briefing 维护）"
                 if kept_briefs else ""))

        # 过期卷清理：卷数变少时（上一版 16 卷、本版 15 卷），旧卷文件会留在
        # 目录里变成「幽灵卷」——内容还是旧排版，人工检查时看不出来，勾稽对不上。
        # 只在处理全部文件夹时清理（--only 是局部跑，清了会误删别人的卷）。
        if not args.only:
            stale = sorted(
                p.name for p in OUT_DIR.glob("*.md") if p.name not in fresh
            )
            if stale:
                print(f"清理过期卷 {len(stale)} 个：{'、'.join(stale)}")
                for name in stale:
                    (OUT_DIR / name).unlink(missing_ok=True)

    if not args.apply:
        print("dry-run 结束，未改动 ima。确认无误后加 --apply。")
        return 0

    # 投递闸门：--apply 只是意图，还得确认「本地卷已人工检查过」。
    if not require_confirm("build_kb.py", args.apply, args.confirm_upload):
        return 3

    import ima_openapi as ima

    print("\n[上传] 逐卷比对台账与远端\n")
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    try:
        result = sync_volumes(
            folders, kb_id, ima, remote, conn, only=args.only, force=args.force
        )
        # Q110 批次 F：简报单独投到「90 简报」夹。
        # 简报不是条目集合（不进 folders 体系），所以 sync_volumes 不会碰它。
        brief_result = _upload_briefings(kb_id, ima, remote, conn)
    finally:
        conn.close()

    print(
        f"\n建夹 {len(result['created'])} 个　"
        f"上传 {len(result['uploaded'])} 个　"
        f"归档旧版 {len(result['archived'])} 个　"
        f"内容未变 {len(result['unchanged'])} 个　"
        f"失败 {len(result['failed'])} 个"
    )
    if brief_result:
        print(f"简报：上传 {brief_result['ok']}，失败 {brief_result['failed']}")
    for name in result["created"]:
        print(f"  + 新建夹 {name}")
    if result["failed"]:
        print("\n失败清单已写入 upload-state.json，重跑会只补这部分：")
        for item in result["failed"]:
            print(f"  ✗ {item['title']}：{item['error']}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
