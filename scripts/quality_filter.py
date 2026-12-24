#!/usr/bin/env python
"""知识价值审查：自动识别收藏里"无效/购物/娱乐"内容，标记保留或剔除。

三层设计（沿用项目"宁可漏杀"原则——drop 只在高置信时）：
1. 规则初筛（零成本）：复用 shopping_filter 的硬信号规则，纯推销直接 drop；
2. LLM 终审（qwen3.5:9b）：标题/作者/标签判定类型（knowledge/shopping/
   entertainment/low）+ 信息价值打分 0-10，JSON 输出；
3. 人工兜底：所有 drop 带原因落库，进度报告可见；复活方式见下。

状态机（2026-12-04 修订）：未转录条目被判 drop 时，transcript_status 同步
落为终态 'filtered'——否则守护/supervisor/final_report 的 not_requested
计数永久虚高：守护全清条件永远不满足、转录阶段反复空转、看护停滞误判
"登录态失效"退出。判 keep 则保持 not_requested 等待转录。

复活一条 drop 条目：把它的 keep_status 改回 'keep' 即可——本脚本下次
运行会自动发现（pick 含 filtered+keep），直接重置回 not_requested 转
录，不再复审（人工决定优先于 LLM）。

写入 items.keep_status（''/keep/drop）、keep_score、keep_reason。
全链路生效：transcribe_batch / build_kb 读取时都排除 drop。

默认审"未转录"条目（省 GPU）+ 已转录但未审的存量（用转录正文做摘要，
信号比标题强）；--recheck 用摘要复审已入库条目（只影响 kb/投递）。

用法：python scripts/quality_filter.py [--limit 100] [--recheck] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "douyin-favorites-to-knowledge" / "src"))

from core.llm_json import parse_llm_json  # noqa: E402
from core import schema_llm  # noqa: E402  Q46：JSON Schema 约束解码
from core.game_filter import (  # noqa: E402
    game_content_reason,
    in_game_scope,
    strategy_game_reason,
)
from core.textutil import extract_tags  # noqa: E402
from douyin_favorites_knowledge.shopping_filter import classify_reason  # noqa: E402
from plan_structure import classify_item as plan_classify_item  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

DB = ROOT / "config" / "state" / "catalog.sqlite3"
HOST = "http://127.0.0.1:11434"

DROP_TYPES = ("shopping", "entertainment")


def quality_threshold() -> int:
    """Q65：价值过滤的分数阈值，来自配置（默认 5，与 prompt 里的判据一致）。

    配置读不到就回落到 5——宁可与 prompt 一致，也不要因为配置坏了
    把阈值降成 0（等于不过滤）。
    """
    try:
        from config.settings import load_settings
        value = int(load_settings().quality_min_score)
    except Exception:      # noqa: BLE001  配置坏了不该让质检崩溃
        return 5
    return value if 0 <= value <= 10 else 5

PROMPT = """判断这条抖音收藏是否值得进入个人知识库（用户是快消品销售，收藏用于工作参考：渠道/经销商/动销/行业观察/报表方法，也含个人效率与生活实用知识）。

标题：{title}
作者：{author}
标签：{tags}
内容摘要：{summary}
画面文字：{ocr}

输出 JSON（不要围栏不要解释）：
{{"type": "knowledge|shopping|entertainment|low", "score": 0-10, "reason": "一句话"}}
type 含义：knowledge=教程/测评/技巧/工具/资讯（含菜谱攻略等实用生活知识）；
shopping=纯推销带货引流；entertainment=搞笑剧情影视剪辑明星八卦；
low=无信息量的生活随拍/纯风景/情绪宣泄。
score=信息价值：能学到东西或日后有参考价值就 ≥5。"""


def _ocr_for_prompt(row) -> str:
    """送进 LLM 的画面文字。

    2026-12-05 修：图文条目没有口播也没有摘要，过去只凭标题判定价值，
    289 条图文里有 111 条被判 drop——但画面里可能是一整张学习资料表
    （实测「大连小学梯队分布」这类），标题完全看不出价值。
    所以图文条目必须把 OCR 全文送进判定。

    视频条目有口播时，关键帧 OCR 是边际信号，不送——避免扰动已有的判定口径。
    """
    ocr = str(row["ocr"] or "").strip()
    if not ocr:
        return ""
    if str(row["summary"] or "").strip() and str(row["media_kind"] or "") != "image":
        return ""
    return ocr[:600]


def ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "keep_status" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN keep_status TEXT DEFAULT ''")
    if "keep_score" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN keep_score INTEGER DEFAULT -1")
    if "keep_reason" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN keep_reason TEXT DEFAULT ''")
    conn.commit()


def call_llm(row) -> dict | None:
    """Q46（2026-12-05）：用 JSON Schema 约束解码。

    原来传 ``"format": "json"``——只保证是 JSON，不保证字段名/类型/枚举值。
    实测会吐出 ``"knowlege"``（拼错）、``"score": "8"``（字符串）等，
    解析失败后走「LLM 无有效输出，默认保留」分支——本该丢的低价值条目
    被放行。改成传 schema 后，模型侧就会保证字段与取值合法。

    num_predict 从 120 提到 300：schema 约束下模型仍要写 reason，
    120 偏紧（实测会截断）。think=False 必须带，否则 qwen3.5 的思考
    会吃光预算导致 content 为空。
    """
    prompt = PROMPT.format(
        title=(row["title"] or "")[:80],
        author=(row["author"] or "")[:30],
        tags=(row["tags"] or "")[:100] or "（无）",
        summary=(row["summary"] or "")[:300] or "（未转录，仅凭标题判断）",
        ocr=_ocr_for_prompt(row) or "（无）",
    )
    return schema_llm.chat_json(
        HOST, "qwen3.5:9b", prompt, schema_llm.QUALITY_SCHEMA,
        timeout=120, num_predict=300, num_ctx=2048,
        task="quality",          # Q73：成本记账的任务标签
    )


def is_refusal(reason: str) -> bool:
    """模型是否在「拒答」——即没有对内容下判断，只是说无法判断。

    触发场景实测：给模型的摘要太短（只给标题）时，它会回答
    「无法确定该内容的具体信息/需要更多上下文」并给 0 分。
    这种 0 分表达的是「我没判断」，不是「这条没价值」，按分数丢就是误杀。
    """
    text = (reason or "").lower()
    markers = (
        "无法判断", "无法确定", "无法评估", "无法生成", "无法提供",
        "信息不足", "缺乏信息", "没有足够", "需要更多", "不足以判断",
        "cannot determine", "cannot provide", "insufficient",
        "not enough information", "enough information",
        "not provide", "does not provide", "no specific information",
        "unable to", "lack of", "not possible to",
    )
    return any(m in text for m in markers)


def decide(row: sqlite3.Row, result: dict | None) -> tuple[str, int, str]:
    """返回 (keep_status, score, reason)。

    Q65（2026-12-05 修）：原来只有 `kind == "low"` 才查分数，
    于是 `kind='knowledge'` 但 score=1（模型自己说「信息价值只有 1 分」）
    的条目照样入库。而 prompt 里写死的是「score=信息价值：能学到东西
    或日后有参考价值就 ≥5」——判据写给模型看，却不拿它的分数做决定，
    等于「价值过滤」只对一部分类型生效。

    现在改成：**分数对所有 kind 生效**。阈值走配置，不硬编码。
    kind='shopping'/'entertainment' 仍按类型直接丢（那是类别性判断，
    不是分数能替代的）。

    【拒答保护】模型有时不判内容，而是回答「无法判断/信息不足/需要更多
    信息」并给 0 分。实测「标题+摘要」输入就触发了这类拒答。此时 0 分
    表达的是「我没判断」，不是「这条没价值」——按分数丢掉就是误杀。
    所以先识别拒答，识别到就当未判（keep）。
    """
    if not result:
        return "keep", -1, "LLM 无有效输出，默认保留"
    kind = str(result.get("type", "")).strip().lower()
    try:
        score = int(result.get("score", -1))
    except (TypeError, ValueError):
        score = -1
    reason = str(result.get("reason", ""))[:120]
    if kind in DROP_TYPES:
        return "drop", score, f"{kind}: {reason}"
    # 分数对所有类型生效。score=-1 表示模型没给分数（解析失败），
    # 这种情况不能当成低分丢掉——宁可漏杀，边界一律 keep。
    threshold = quality_threshold()
    # 拒答保护：模型说「无法判断」时给的是 0 分，那不是「这条没价值」。
    if 0 <= score < threshold and is_refusal(reason):
        return "keep", score, f"{kind or 'unknown'}({score}) 模型未作判断，保留: {reason}"
    if 0 <= score < threshold:
        return "drop", score, f"{kind or 'unknown'}(信息价值{score}<{threshold}): {reason}"
    return "keep", score, f"{kind or 'unknown'}({score}): {reason}"


def pick(conn: sqlite3.Connection, recheck: bool, limit: int, retry_errors: bool = False,
         images: bool = False) -> list:
    if images:
        # 复审被判 drop 的图文条目：过去它们只凭标题判定，画面里的内容没参与。
        # 这是「图片根本没进知识库」的第二个根因——38% 的图文被规则/LLM 误杀。
        sql = """
            select i.uid, i.native_id, i.title, i.author, i.keep_status,
                   i.keep_reason, i.transcript_status,
                   '' as tags, '' as summary,
                   coalesce(i.ocr_text, '') as ocr,
                   i.media_kind as media_kind
            from items i
            where i.media_kind = 'image' and i.keep_status = 'drop'
            order by i.uid
        """
    elif retry_errors:
        # 历史遗留：模型异常时曾落 keep（keep_reason 以「LLM异常」开头），
        # 而默认 pick 只挑 keep_status 为空的条目，这些条目永远不会再被复审，
        # 等于永久放行。本分支专门把它们捞回来重判。
        sql = """
            select uid, native_id, title, author, keep_status, keep_reason,
                   transcript_status, '' as tags,
                   case when transcript_status in ('ok', 'empty') then
                       coalesce((select substr(tt.text, 1, 400) from transcripts tt
                                 where tt.uid = items.uid and tt.status = 'ok'), '')
                   else '' end as summary,
                   coalesce(ocr_text, '') as ocr,
                   media_kind as media_kind
            from items
            where keep_status = 'keep' and keep_reason like 'LLM异常%'
            order by uid
        """
    elif recheck:
        sql = """
            select i.uid, i.native_id, i.title, i.author, i.keep_status,
                   i.keep_reason, i.transcript_status,
                   coalesce(s.tags, '') as tags,
                   coalesce(s.summary, '') as summary,
                   coalesce(i.ocr_text, '') as ocr,
                   i.media_kind as media_kind
            from items i
            left join summaries s on s.uid = i.uid and s.status = 'ok'
            where i.keep_status in ('', 'keep')
            order by i.uid
        """
    else:
        sql = """
            select uid, native_id, title, author, keep_status, keep_reason,
                   transcript_status,
                   '' as tags,
                   case when transcript_status in ('ok', 'empty') then
                       coalesce((select substr(tt.text, 1, 400) from transcripts tt
                                 where tt.uid = items.uid and tt.status = 'ok'), '')
                   else '' end as summary,
                   coalesce(ocr_text, '') as ocr,
                   media_kind as media_kind
            from items
            where (transcript_status = 'not_requested'
                   and (keep_status = '' or keep_status is null))
               or (transcript_status = 'filtered' and keep_status = 'keep')
               or (transcript_status in ('ok', 'empty')
                   and (keep_status = '' or keep_status is null))
               -- skipped_no_video 是图文条目的正常终态（没有音频可转录），
               -- 但它以前不在覆盖范围里，43 条图文因此永远拿不到价值判定。
               -- 该状态只由 media_kind='image' 产生（视频取不到地址记 failed），
               -- 所以加进来只影响图文。
               or (transcript_status = 'skipped_no_video'
                   and (keep_status = '' or keep_status is null))
            order by case when transcript_status = 'not_requested' then 0 else 1 end,
                     uid
        """
    if limit:
        sql += f" limit {int(limit)}"
    return conn.execute(sql).fetchall()


def game_rule_reason(row) -> str:
    """规则层：游戏实况/攻略不进知识库。

    放在规则初筛而不是 LLM 终审，因为它是**结构化判定**——命中具体作品名
    或玩法词（微调/配枪/阵容/心法/攻略/实况…）且没有硬件锚点，讲的就一定
    是「怎么玩这个游戏」，不是可复用知识。零成本、结果稳定、不会随模型抖动。

    只在「游戏」是首选领域时才生效：分类器把 domains[0] 判成 ai / hardware
    的条目主体讲的是别的领域，不该被这条规则误伤。

    【2026-12-05 补】**策略/棋类游戏共现判据独立于 in_game_scope**。
    用户反馈「王者万象棋还是被收录了」，查出来 seq=2943/2949 的标题里
    **没有游戏名**（写的是「禁阵营别慌！5大阵营各5套强势阵容」、
    「安琪拉模块教学」），游戏名只在 OCR 与正文里 → 作品名匹配（只看标题）
    匹配不上 → in_game_scope 为假 → 整条规则被跳过。

    所以这里加一条独立判据：**多个游戏专有词共现 + 零技术锚点**。
    它不看分类器、不看作品名，只看词——正好补上这个漏网路径。
    """
    title = row["title"] or ""
    tags = extract_tags(title)
    cls = plan_classify_item(title, tags=tags)
    if (row["media_kind"] or "") == "image":
        body = row["ocr"] or ""
    else:
        # 视频条目：body 用**摘要 + OCR**，不只用摘要。
        # 【2026-12-05 实测】seq=2949「安琪拉模块教学」的 OCR 里明确写着
        # 「这是一个关于游戏《万象棋》中角色安琪拉模块选择的教程视频截图」，
        # 但只喂摘要时这条判不出来——摘要里没有游戏名。
        body = (row["summary"] or "") + " " + (row["ocr"] or "")
    body = body[:800]
    # 第 1 层：策略/棋类共现（不依赖分类器与作品名）
    reason = strategy_game_reason(title, tags, body)
    if reason:
        return reason
    # 第 2 层：作品名 + 玩法词（需要 in_game_scope）
    if not in_game_scope(cls["domains"], title, tags, body):
        return ""
    return game_content_reason(title, tags, body)


def main() -> int:
    parser = argparse.ArgumentParser(description="知识价值审查过滤")
    parser.add_argument("--limit", type=int, default=0, help="本次最多审多少条（0=全部）")
    parser.add_argument("--recheck", action="store_true", help="用摘要复审已入库条目")
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="只补判历史上因模型异常被放行的条目（keep_reason 以「LLM异常」开头）",
    )
    parser.add_argument(
        "--recheck-images",
        action="store_true",
        help="复审被判 drop 的图文条目：这次把画面文字送进判定（原来只凭标题）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印判定，不写库")
    args = parser.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)
    rows = pick(conn, args.recheck, args.limit, args.retry_errors, args.recheck_images)
    scope = (
        "（复审被误杀的图文条目）" if args.recheck_images
        else ("（补判历史异常放行）" if args.retry_errors
              else ("（复审已入库）" if args.recheck else "（未转录）"))
    )
    print(f"待审查：{len(rows)} 条{scope}")

    drop = keep = rule_drop = revived = failed = 0
    for index, row in enumerate(rows, 1):
        # 人工复活条目（filtered + keep）：不再复审，直接放行回转录队列。
        # 但「LLM异常」留下的 keep 不是人工复活，必须重判，否则永久通行。
        legacy_error = str(row["keep_reason"] or "").startswith("LLM异常")
        if not args.recheck and not args.recheck_images \
                and row["keep_status"] == "keep" and not legacy_error:
            if not args.dry_run:
                conn.execute(
                    "update items set transcript_status='not_requested' where uid=?",
                    (row["uid"],),
                )
                # 这个分支 continue，走不到循环末尾的统一提交（R30）。
                conn.commit()
            revived += 1
            print(f"  ↻ [{index}/{len(rows)}] {(row['title'] or '')[:30]} → 人工复活，重置回待转录")
            continue
        # 第 1 层：规则初筛（购物硬信号，零成本）
        # 图文复审例外：购物规则只看标题，而图文的价值可能全在画面里。
        # 直接进 LLM（带画面文字）判定，否则规则会重复犯同样的误杀。
        # 注意：例外只针对购物规则——游戏规则是结构化判定（作品名/玩法词），
        # 对图文同样成立，不该被这个例外一起跳过。
        rule_reason = "" if args.recheck_images else classify_reason(row["title"] or "", "", [])
        if not rule_reason:
            # 规则层第 1b 层：游戏实况/攻略排除（结构化判定，见 game_rule_reason）
            rule_reason = game_rule_reason(row)
        if rule_reason:
            status, score, reason = "drop", 0, f"规则:{rule_reason}"
            rule_drop += 1
        else:
            # 第 2 层：LLM 终审
            try:
                status, score, reason = decide(row, call_llm(row))
            except Exception as exc:  # noqa: BLE001
                # 默认路径维持旧行为（写 keep），避免模型抖动时整条流水线空转；
                # 补判路径绝不写 keep——否则又把「没判过」固化成「放行」，
                # 原样保留旧状态，等下次再补。
                # 图文复审同此理：这里的默认态是 drop，模型失败不能把它翻成 keep，
                # 那是把「没判成」当成「判过了」，等于误放行。
                if args.retry_errors or args.recheck_images:
                    status, score, reason = None, -1, f"LLM异常(复审失败):{type(exc).__name__}"
                else:
                    status, score, reason = "keep", -1, f"LLM异常默认保留:{type(exc).__name__}"
        if status is None:
            failed += 1
            print(f"  ? [{index}/{len(rows)}] {(row['title'] or '')[:30]} → 补判失败，保持原状")
            continue
        if status == "drop":
            drop += 1
        else:
            keep += 1
        if not args.dry_run:
            # 未转录条目被判 drop 才落终态 filtered（已转录 ok/empty 条目状态
            # 不动——它们转录已完结，drop 只影响 kb/投递链路，改终态反而毁账本）
            if status == "drop" and not args.recheck \
                    and row["transcript_status"] == "not_requested":
                # 未转录条目被判 drop：同步落终态 filtered（见模块 docstring
                # 状态机说明——不落终态会让各环节 not_requested 计数永久虚高）
                conn.execute(
                    "update items set keep_status=?, keep_score=?, keep_reason=?, "
                    "transcript_status='filtered' where uid=?",
                    (status, score, reason, row["uid"]),
                )
            elif args.recheck_images and status == "keep" \
                    and row["transcript_status"] == "filtered":
                # 图文条目被复活：'filtered' 是当初被判 drop 时落的转录终态，
                # 复活后必须改回图文该有的终态 skipped_no_video，
                # 否则默认 pick 会把它当成「人工复活」重新丢进转录队列。
                conn.execute(
                    "update items set keep_status=?, keep_score=?, keep_reason=?, "
                    "transcript_status='skipped_no_video' where uid=?",
                    (status, score, reason, row["uid"]),
                )
            else:
                conn.execute(
                    "update items set keep_status=?, keep_score=?, keep_reason=? where uid=?",
                    (status, score, reason, row["uid"]),
                )
            # R30：不在 update 后立刻提交，也不再「每 10 条一 commit」。
            # 12-06 13:25 实测：第 1 条 update 就拿到写锁，接着第 2..10 条各
            # 调一次 LLM（每次数秒），独立连接的成本记账被挡在锁外，连报 15 次
            # 「database is locked」。写事务必须在本条全部写完（含 events）后
            # 立即释放——见下方循环末尾的 conn.commit()。
        # Q72（2026-12-05）：记事件。此前「这周判了多少条、丢了多少」只能
        # 翻日志（日志会轮转清掉，格式还随改）。events 表给时间序列问题
        # 一个稳定答案。
        if not args.dry_run:
            try:
                conn.execute(
                    "insert into events (kind, ref, detail, ok, at) values (?,?,?,?,?)",
                    ("quality", str(row["uid"]),
                     f"{status};score={score};{reason[:120]}",
                     1 if status == "keep" else 0,
                     datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
            except sqlite3.OperationalError:
                pass   # events 表还没迁移（老库），不该让质检整批失败
            # 每条提交：让 LLM 调用期间连接不持有任何写事务（R30，见上）。
            # 成本记账用的是独立连接，只要这里留着未提交事务就会被挡住。
            conn.commit()
        mark = "✗" if status == "drop" else "✓"
        print(f"  {mark} [{index}/{len(rows)}] {(row['title'] or '')[:30]} → {reason[:60]}")
    if not args.dry_run:
        conn.commit()
        # 批次级事件：一条就能回答「这轮审了多少、丢了多少」
        try:
            conn.execute(
                "insert into events (kind, ref, detail, ok, at) values (?,?,?,?,?)",
                ("quality_batch", scope,
                 f"keep={keep};drop={drop};rule={rule_drop};revived={revived};failed={failed}",
                 1 if failed == 0 else 0,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
    conn.close()
    print(f"\n完成：keep {keep}，drop {drop}（其中规则直判 {rule_drop}）"
          + (f"，复活 {revived}" if revived else "")
          + (f"，补判失败 {failed}" if failed else "")
          + ("，dry-run 未写库" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
