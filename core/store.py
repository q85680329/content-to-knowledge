"""SQLite 存储层：编目、死信、运行记录。"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .db_retry import _execute_locked  # noqa: E402  Q55 等写锁重试（tenacity）

SCHEMA = """
create table if not exists items (
    uid             text primary key,
    platform        text not null,
    native_id       text not null,
    title           text not null default '',
    author          text not null default '',
    observed_at     text not null default '',
    source_url      text not null default '',
    bucket          text not null default '',
    transcript_status text not null default 'not_requested',
    transcript_len  integer not null default 0,
    note_path       text not null default '',
    source          text not null default '',
    first_seen      text not null default '',
    last_seen       text not null default '',
    media_kind      text not null default '',
    image_urls      text not null default '',
    ocr_text        text not null default '',
    -- 【2026-12-14 schema 对齐】以下 6 列历史上由临时脚本直接 ALTER 加进生产库
    -- （12-04 sweep_play_urls 加 play_urls/play_urls_at，其余同类），从未登记
    -- 进本 SCHEMA 与迁移队列。后果：生产库 34 列、按本图纸建的新库只有 28 列，
    -- 但两边 user_version 都是 16 —— 版本号说"一致"，结构其实分叉，全新部署
    -- 一跑关键帧/复核/播放地址就报 "no such column"。此处按生产库原样补登记
    -- （类型/默认值逐字一致，不加 NOT NULL），下方 MIGRATIONS 负责补齐存量
    -- 缺列库。不升 SCHEMA_VERSION：这不是新列，是把既有实物补进图纸；升版本
    -- 反而会触发守护进程拿旧版本号回写 user_version（generate_video_keyframes.py
    -- 头注释记录过该竞态）。
    play_urls       text default '',
    play_urls_at    text default '',
    keyframe_status text default '',
    keep_status     text default '',
    keep_score      integer default -1,
    keep_reason     text default '',
    -- 【R270 新增】内容发布时间（Unix 秒，来自抖音接口的 create_time）。
    --
    -- 语义要说准：这是**视频的发布时间**，不是「我收藏它的时间」。
    -- 抖音收藏接口**不返回收藏时间**（实测 122 个原始键里没有任何
    -- collect/favorite 时间字段），所以「我什么时候收藏的」在数据上
    -- 不可得 —— 这不是没做，是源头就没有。
    -- 能拿到的是内容自身的时间维度，用来做「按内容新旧检索/分层」。
    --
    -- 0 = 未知（历史条目在 12-19 之前采集，当时没记这个字段）。
    -- 不用 observed_at 代替：那是**采集**时刻，同一批几千条共用一个
    -- 时间戳（实测最大一批 2999 条共用同一 observed_at），
    -- 当时间维度用会把「采集时间」误当「内容时间」。
    create_time     integer default 0
);
create unique index if not exists idx_items_platform on items(platform, native_id);
create index if not exists idx_items_bucket on items(bucket);

create table if not exists deadletter (
    id          integer primary key autoincrement,
    uid         text not null,
    platform    text not null default '',
    native_id   text not null default '',
    kind        text not null,
    detected_at text not null,
    detail      text not null default '',
    status      text not null default 'open',
    resolved_at text not null default '',
    resolution  text not null default ''
);
create index if not exists idx_deadletter_status on deadletter(status, uid);

create table if not exists runs (
    id          integer primary key autoincrement,
    started_at  text not null,
    finished_at text not null default '',
    command     text not null,
    status      text not null default '',
    input_count integer not null default 0,
    promoted    integer not null default 0,
    drift       integer not null default 0,
    detail      text not null default ''
);

create table if not exists enrich_queue (
    uid         text primary key,
    platform    text not null default '',
    native_id   text not null default '',
    state       text not null default 'pending',
    attempts    integer not null default 0,
    updated_at  text not null default '',
    error       text not null default ''
);

create table if not exists ima_items (
    media_id      text primary key,
    kb_id         text not null,
    folder_id     text not null default '',
    title         text not null default '',
    introduction  text not null default '',
    media_type    integer not null default 0,
    file_size     integer not null default 0,
    created_at    text not null default '',
    can_fetch     integer not null default 0,
    synced_at     text not null default ''
);
create index if not exists idx_ima_items_title on ima_items(title);
create index if not exists idx_ima_items_kb on ima_items(kb_id, folder_id);
-- Q84（2026-12-05）：追溯断链修复。此前 ima_items 只能靠标题关联，
-- 卷一改名就对不上账。补 uid（本地条目/卷的稳定标识）与 content_hash
-- （投递时的内容指纹）——两条都能把「远端这条」对回「本地那条」。
--
-- 这两列**不放进上面的 create table**：存量库里表已存在（没有这两列），
-- SCHEMA 里的 create index 会先于 ALTER 执行而报「no such column」。
-- 列与索引统一在 VERSIONED_MIGRATIONS 的 v5 里加（幂等，存量/新库都安全）。

create table if not exists transcripts (
    uid         text primary key,
    platform    text not null default 'douyin',
    native_id   text not null default '',
    text        text not null default '',
    chars       integer not null default 0,
    duration    real not null default 0,
    model       text not null default '',
    status      text not null default 'ok',
    error       text not null default '',
    created_at  text not null default ''
);
create index if not exists idx_transcripts_status on transcripts(status);

create table if not exists summaries (
    uid         text primary key,
    platform    text not null default 'douyin',
    native_id   text not null default '',
    summary     text not null default '',
    points      text not null default '',
    value       text not null default '',
    tags        text not null default '',
    tools       text not null default '',
    model       text not null default '',
    source_len  integer not null default 0,
    status      text not null default 'ok',
    error       text not null default '',
    created_at  text not null default '',
    -- 【2026-12-14 schema 对齐】忠实度三列历史上由脚本直接 ALTER 进生产库，
    -- 同样没登记图纸与迁移（2026-12-14 全新部署演练中建卷报 "no such column:
    -- s.faith_status" 才暴露）。按生产库原样登记：faith_note_history 是 NOT NULL，
    -- 其余两列可空，逐字一致。下方 MIGRATIONS 负责补齐存量缺列库。
    faith_status       text default '',
    faith_note         text default '',
    faith_note_history text not null default ''
);
create index if not exists idx_summaries_status on summaries(status);

-- 超长转录的分段摘要中间结果（2026-12）。
-- 154 分钟播客的教训：模型一次只能读 ~8000 字，静默截断 = 只读了 1/6 且无报错。
-- 分段抽要点、段结果落库：改合并规则时只重跑合并，不用再跑一遍全部模型调用。
create table if not exists summary_chunks (
    uid         text not null,
    idx         integer not null,
    source_len  integer not null default 0,
    summary     text not null default '',
    points      text not null default '',
    tags        text not null default '',
    tools       text not null default '[]',
    model       text not null default '',
    created_at  text not null default '',
    primary key (uid, idx)
);
"""

# 老库新增列：create table if not exists 不会补列，必须显式 alter。
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("summaries", "tools", "alter table summaries add column tools text not null default ''"),
    # 检索增强层（2026-12）：questions = 这条能回答的问题（对齐用户提问措辞），
    # concepts = [{term, def}] 术语卡（答「什么是 X」），evidence = 依据类型（口播/纠错/目录）。
    # 三者都只为「更容易被 ima 召回 + 回答时可溯源」，不参与任何去重哈希。
    ("summaries", "questions", "alter table summaries add column questions text not null default ''"),
    ("summaries", "concepts", "alter table summaries add column concepts text not null default ''"),
    ("summaries", "evidence", "alter table summaries add column evidence text not null default ''"),
    ("summary_chunks", "questions",
     "alter table summary_chunks add column questions text not null default ''"),
    ("summary_chunks", "concepts",
     "alter table summary_chunks add column concepts text not null default ''"),
    # 纠错层（2026-12）：ASR 原文留着当证据，纠错结果单独存。
    # 不覆盖 text 的原因——LLM 纠错可能引入幻觉，只有保留原文才能回溯和对比。
    ("transcripts", "polished", "alter table transcripts add column polished text not null default ''"),
    ("transcripts", "polish_status",
     "alter table transcripts add column polish_status text not null default 'not_requested'"),
    ("transcripts", "polish_model",
     "alter table transcripts add column polish_model text not null default ''"),
    ("transcripts", "polish_note",
     "alter table transcripts add column polish_note text not null default ''"),
    # 幻觉检测层（2026-12）：Whisper 在纯音乐/静音段会凭空编话（实测同一段
    # 音乐跑四次出四种结果）。只标记不删除：'' = 未检，clean = 通过，suspect = 待人工确认。
    ("transcripts", "halluc_status",
     "alter table transcripts add column halluc_status text not null default ''"),
    ("transcripts", "halluc_note",
     "alter table transcripts add column halluc_note text not null default ''"),
    # 时间戳文稿（2026-12）：段级 [start,end,text] JSON。whisper 本来就输出
    # 段级时间戳，之前落库时丢掉了——存下来才能「第几分钟讲了什么」定位。
    # 只对新增转录生效（历史媒体已删，无法补跑）。
    ("transcripts", "ts_segments",
     "alter table transcripts add column ts_segments text not null default ''"),
    # 媒体类型（2026-12）：采集侧没记 aweme_type（G3 判断点），先从处理痕迹推断：
    # 有转录/下载痕迹 = video，跳过无视频 = image，其余 unknown（下载阶段自维护）。
    ("items", "media_kind", "alter table items add column media_kind text not null default ''"),
    ("items", "image_urls", "alter table items add column image_urls text not null default ''"),
    ("items", "ocr_text", "alter table items add column ocr_text text not null default ''"),
    # 图片处理状态（2026-12）：''=未处理，done=已下载并OCR（即使 ocr_text 为空，
    # 表示确认过是无字图，避免每轮重试）；failed=图片地址失效或下载失败。
    ("items", "image_ocr_status",
     "alter table items add column image_ocr_status text not null default ''"),
    # 视频封面地址：抖音源视频可能下架，封面落盘进笔记是轻量防失效手段。
    ("items", "cover_url",
     "alter table items add column cover_url text not null default ''"),
    # 重试计数（2026-12-04）：失败条目不再无限重试。
    # 原先一条 JSON 截断失败的摘要会永远占据待摘要队列，守护每轮重试、
    # 每轮都「无进展」，最终把整条流水线拖停。重试到上限后落终态
    # 'gave_up'，转人工处理，队列能真正排空。
    ("summaries", "attempts",
     "alter table summaries add column attempts integer not null default 0"),
    ("transcripts", "polish_attempts",
     "alter table transcripts add column polish_attempts integer not null default 0"),
    # 【2026-12-14 schema 对齐】与上方 SCHEMA 新增的 6 列配套。存量库（包括按
    # 旧图纸建出来、user_version 已盖到 16 的"新库"）executescript(SCHEMA) 里的
    # create table if not exists 不会补列，靠这里逐列检查补齐；生产库已有列则
    # 整批跳过。不用 VERSIONED_MIGRATIONS：那套按 user_version 判断，缺列库的
    # 版本号恰好也是 16，版本化迁移永远不会执行它。
    ("items", "play_urls",
     "alter table items add column play_urls text default ''"),
    ("items", "play_urls_at",
     "alter table items add column play_urls_at text default ''"),
    ("items", "keyframe_status",
     "alter table items add column keyframe_status text default ''"),
    ("items", "keep_status",
     "alter table items add column keep_status text default ''"),
    ("items", "keep_score",
     "alter table items add column keep_score integer default -1"),
    ("items", "keep_reason",
     "alter table items add column keep_reason text default ''"),
    # 2026-12-14 全新部署演练暴露：summaries 的忠实度三列同样未登记，
    # 新库建卷时 build_kb 的 "no such column: s.faith_status" 直接中断。
    ("summaries", "faith_status",
     "alter table summaries add column faith_status text default ''"),
    ("summaries", "faith_note",
     "alter table summaries add column faith_note text default ''"),
    ("summaries", "faith_note_history",
     "alter table summaries add column faith_note_history text not null default ''"),
    # R270（2026-12-19）：内容发布时间（Unix 秒，0 = 未知）。
    # 放 MIGRATIONS 而不是 VERSIONED_MIGRATIONS 的原因见 VERSIONED 段注释：
    # 新库 SCHEMA 已带这列，版本化迁移若再 alter 会 duplicate column；
    # MIGRATIONS 是幂等的（先查列是否存在），新库/存量库都安全。
    ("items", "create_time",
     "alter table items add column create_time integer default 0"),
)

# Q82（2026-12-05）：schema 版本号与版本化迁移队列。
# SCHEMA_VERSION 必须与 SCHEMA + 迁移的最终形态一致；存量库
# （user_version=0）首次经 connect() 访问时补齐并盖章。之后每次改表：
# SCHEMA_VERSION += 1 并在 VERSIONED_MIGRATIONS 追加 (目标版本, ddl)。
# 注意：改表走 VERSIONED（SQLite 无 add column if not exists，同一条
# alter 不能同时进 MIGRATIONS，否则存量库会 duplicate column——实测踩中）。
SCHEMA_VERSION = 18

# ---------------------------------------------------------------------------
# E5（2026-12-16）：热路径计数查询的覆盖索引。
#
# 病根：items 5231 条后 selfcheck 慢到 25~35 分钟、守护每轮自带自检
# 180s 超时被跳过。实测 `pending_counts()` 单次 42~44 秒——不是连接慢，
# 是三个 count 查询走了**非覆盖**索引：idx_transcripts_status(status) 命中
# 4563 条 ok 行后，为了取 chars/halluc_status/polish_status 回表，而
# transcripts.text 里躺着 1056 条 WPS 巨型文本（最长 2498 万字、平均
# 37 万字），回表 = 把整块 blob 从磁盘读出来。生产实测：
#   count_pending 25.5s / count_pending_halluc 16.7s / count_rewrites 8.2s
#   → 加覆盖索引后 0.11s / 0.00s / 0.11s（666 倍）。
#
# 为什么放进独立函数而不是 SCHEMA/VERSIONED_MIGRATIONS：
#   ① 这些列（halluc_status/polish_status/needs_rewrite 等）由 MIGRATIONS
#      动态 ALTER，写进 SCHEMA 会在 executescript 阶段报 no such column；
#   ② 不改 SCHEMA_VERSION——索引是纯性能项、不动表结构，升版本会让
#      还跑着旧代码的守护进程（内存里 v17）误判「库版本高于代码」而拒写；
#   ③ 幂等 + 每次 connect 自愈：缺列的老库跳过，下次 migrate 补齐后再建；
#      锁争用时跳过不阻塞主流程，下次 connect 自然重试。
PERF_INDEXES: tuple[tuple[str, str, str, frozenset[str]], ...] = (
    ("idx_th_count_cover", "transcripts",
     "create index if not exists idx_th_count_cover "
     "on transcripts(status, chars, halluc_status, polish_status)",
     frozenset({"status", "chars", "halluc_status", "polish_status"})),
    ("idx_th_uid_sc", "transcripts",
     "create index if not exists idx_th_uid_sc on transcripts(uid, status, chars)",
     frozenset({"uid", "status", "chars"})),
    ("idx_s_status_uid", "summaries",
     "create index if not exists idx_s_status_uid on summaries(status, uid)",
     frozenset({"status", "uid"})),
    ("idx_s_rewrite", "summaries",
     "create index if not exists idx_s_rewrite "
     "on summaries(needs_rewrite, rewrite_attempts, uid)",
     frozenset({"needs_rewrite", "rewrite_attempts", "uid"})),
    # Q-E5B（2026-12-18）：控制台进度页与复核页的两个聚合扫描。
    # 这两条不是 pending-count 热路径，是「看面板」的两条重查询，
    # 2026-12-18 用户在控制台看到「请求超时：/api/progress」时定位到的。
    #   idx_th_created_at —— 「转录条/时」是 transcripts 全表 SCAN：
    #     created_at 无索引，transcripts 表 3.7GB（存全量转录正文），
    #     冷缓存实测单条 7.3s；/api/progress 整体 28.5s，
    #     而前端等待窗口只有 8s（getJSON 默认 ms=8000）→ 首页永远超时。
    #   idx_th_uid_halluc —— 复核队列的 LEFT JOIN transcripts 取
    #     halluc_status：uid 索引不含该列 → 5234 次回表读巨型 blob，
    #     冷缓存实测聚合查询 15.8s；/api/review 合计 21.7s。
    # 同样按「纯性能项」处理：不改 SCHEMA_VERSION，幂等，锁争用跳过。
    ("idx_th_created_at", "transcripts",
     "create index if not exists idx_th_created_at on transcripts(created_at)",
     frozenset({"created_at"})),
    ("idx_th_uid_halluc", "transcripts",
     "create index if not exists idx_th_uid_halluc "
     "on transcripts(uid, status, halluc_status)",
     frozenset({"uid", "status", "halluc_status"})),
)


def ensure_perf_indexes(conn: sqlite3.Connection) -> int:
    """幂等补齐热路径覆盖索引，返回本次实际新建的数量。

    纯性能项：缺列、锁争用、旧库一律跳过（下次 connect 自愈），
    绝不因为建索引失败阻塞采集/守护主流程。守卫 Q-E5 锁定这四条 DDL，
    防止日后有人「清理未用索引」把 selfcheck 又拖回半小时。
    """
    cols: dict[str, set[str]] = {}
    for tbl in ("transcripts", "summaries"):
        try:
            cols[tbl] = {r[1] for r in conn.execute(f"pragma table_info({tbl})")}
        except sqlite3.OperationalError:
            return 0
    created = 0
    for _name, tbl, ddl, need in PERF_INDEXES:
        if not need <= cols.get(tbl, set()):
            continue
        try:
            cur = conn.execute(ddl)
            # IF NOT EXISTS 命中时 rowcount 不可靠；用 changes 判断不可行，
            # 直接按 sqlite_master 存在性计（见下方 guard），这里只管建。
            if cur is not None:
                created += 1
        except sqlite3.OperationalError:
            continue  # 锁争用 → 下次 connect 重试
    return created

# Q79（2026-12-05）：跨进程联动标记。复核裁决（keep/drop/redo）后置位
# needs_rebuild，守护轮末读到即重建知识库卷，裁决结果 1 小时内进交付卷。
VERSIONED_MIGRATIONS: tuple[tuple[int, str], ...] = (
    (2, "alter table items add column seq integer"),
    # seq 唯一性约束（部分索引：NULL 不参与，未分配的行不受限）
    (2, "create unique index if not exists idx_items_seq on items(seq) "
        "where seq is not null"),
    (3, "create table if not exists app_state ("
        "key text primary key, value text not null default '', "
        "updated_at text not null default '')"),
    # Q109（2026-12-05）：自生长的主题层。
    # topics          主题（簇）。aliases 存旧名/同义词，手机端旧引用仍能命中。
    # topic_entries   条目 ↔ 主题 的归属关系。一条可落多簇，靠 score 排主次。
    (4, "create table if not exists topics ("
        "id integer primary key autoincrement, "
        "name text not null unique, "
        "aliases text not null default '', "
        "keywords text not null default '', "
        "desc text not null default '', "
        "entry_count integer not null default 0, "
        "created_at text not null default '', "
        "last_seen text not null default '')"),
    (4, "create table if not exists topic_entries ("
        "uid text primary key, "
        "topic_id integer not null, "
        "score real not null default 0, "
        "reason text not null default '', "
        "assigned_at text not null default '')"),
    (4, "create index if not exists idx_topic_entries_topic "
        "on topic_entries(topic_id)"),
    # —— v5（2026-12-05）：Q84 追溯断链 + Q72 events 表 ——
    # Q84：ima_items 此前只有标题可关联，卷一改名就断链。补 uid（本地稳定
    # 标识）与 content_hash（投递时内容指纹），对账不再依赖标题。
    (5, "alter table ima_items add column uid text not null default ''"),
    (5, "alter table ima_items add column content_hash text not null default ''"),
    (5, "create index if not exists idx_ima_items_uid on ima_items(uid)"),
    (5, "create index if not exists idx_ima_items_hash on ima_items(content_hash)"),
    # Q72：时间序列表。此前「过去 7 天转了多少条」只能 grep 日志。
    # kind 分段：ingest/transcribe/summarize/quality/deliver/review/…
    (5, "create table if not exists events ("
        "id integer primary key autoincrement, "
        "kind text not null default '', "
        "ref text not null default '', "
        "detail text not null default '', "
        "ok integer not null default 1, "
        "at text not null default '')"),
    (5, "create index if not exists idx_events_kind on events(kind, at)"),
    (5, "create index if not exists idx_events_at on events(at)"),
    # Q68（2026-12-05）：失效标记。取消收藏/视频被删的条目标 gone_at，
    # **不删除**——库内记录（含摘要、转录、主题归属）要保留。
    (6, "alter table items add column gone_at text not null default ''"),
    # Q67（2026-12-05）：意图来源标记。
    # 之前 intent_inferred 只在 classify() 的返回值里，没落库 → 统计不了
    # 「意图未判」有多少条、兜底推断（default）占多少比例。
    # 取值：'' 未标 / 'matched' 命中性质词 / 'default' 兜底推断 /
    #       'unjudged' 真的没判出来
    (7, "alter table items add column intent_source text not null default ''"),
    # Q73（2026-12-05）：LLM 调用与成本。
    # 此前「今天跑了多少模型调用、烧了多少时间」只能看日志——日志会轮转清掉，
    # 而且格式随改。要回答「这个项目每月在 LLM 上花多少」需要一张表。
    (8, "create table if not exists llm_calls ("
        "id integer primary key autoincrement, "
        "task text not null default '', "
        "model text not null default '', "
        "ok integer not null default 1, "
        "prompt_tokens integer not null default 0, "
        "eval_tokens integer not null default 0, "
        "duration_ms integer not null default 0, "
        "at text not null default '')"),
    (8, "create index if not exists idx_llm_calls_task on llm_calls(task, at)"),
    (8, "create index if not exists idx_llm_calls_at on llm_calls(at)"),
    # Q80（2026-12-05）：摘要可迭代。
    # 原来 summaries 一次 upsert 就覆盖，改了摘要 prompt 之后**旧版本没了**，
    # 无法回答「改了 prompt 之后是变好还是变坏」。
    # 现在：version 递增 + prompt_hash 记录用的哪个 prompt；
    # 旧版本进 summary_versions 历史表。
    (9, "alter table summaries add column version integer not null default 1"),
    (9, "alter table summaries add column prompt_hash text not null default ''"),
    # Q70（2026-12-05）：质检结果反向约束生成。
    # 此前 suspect 的摘要只是被隔离，**摘要本身不会重写**——
    # 同一个错误每轮重复出现：模型用同样的错字写了同样的错摘要，
    # 再被判一次 suspect，无限循环。
    # 现在：被隔离时打 needs_rewrite 标记，下一轮用纠错后正文重写一次；
    # 重写后仍 suspect 才转人工（不再无限重试）。
    (10, "alter table summaries add column needs_rewrite integer not null default 0"),
    (10, "alter table summaries add column rewrite_attempts integer not null default 0"),
    # Q103（2026-12-06）：转录失败的持久化次数。
    # 此前 core/failure_class.should_retry(error, attempts) 需要 attempts，
    # 但 transcripts 表根本没这一列、should_retry 也从没被调用过 ——
    # 「失败 3 次就停」只是文档里的话。实际重试完全由看护的 5 波波次控制，
    # 而看护每天重启就重新计数，于是两条永久失败的条目天天重跑。
    (11, "alter table transcripts add column attempts integer not null default 0"),
    (9, "create table if not exists summary_versions ("
        "uid text not null, "
        "version integer not null default 1, "
        "summary text not null default '', "
        "points text not null default '', "
        "model text not null default '', "
        "prompt_hash text not null default '', "
        "status text not null default 'ok', "
        "at text not null default '', "
        "primary key (uid, version))"),
    # —— v12（2026-12-06）：A17 价值过滤口径机制改造（Shadow 层）——
    # 用户 21:54 拍板「按 A17 来」。四步方案的第 4 步明确要求「新口径先
    # Shadow 只记录不处置」，因此本版**只新增记录字段**，不改 items 现有
    # keep_status / keep_score / keep_reason / transcript_status / bucket，
    # 也不动 quality_filter.py 的默认处置行为（守护在跑，改了即时生效）。
    #
    # 字段语义（口径唯一来源 core/decision_policy.py）：
    #   decision_layer   进哪一层（core/asset/review/excluded），回答「分层入库」
    #   decision_status  新口径三态 keep/hold/drop（hold = 弃权，A17 新增）
    #   reason_codes     细化原因码，JSON 数组字符串（可多码，取代粗粒度文案）
    #   policy_version   产生该判定的策略版本，阈值/规则改动必须升版
    #   decided_at       判定时间
    # 分类与过滤解耦：bucket/主题仍由 plan_structure 唯一入口维护，本组字段
    # 只回答「进不进正式卷、进哪一层」，不再把两件事压成一个开关。
    (12, "alter table items add column decision_layer text not null default ''"),
    (12, "alter table items add column decision_status text not null default ''"),
    (12, "alter table items add column reason_codes text not null default ''"),
    (12, "alter table items add column policy_version text not null default ''"),
    (12, "alter table items add column decided_at text not null default ''"),
    # 分层复核台账：选样必须含「被排除样本」（现 keep_status='drop'），
    # 否则永远看不见误杀。人工结论写回 verdict/note，不直接改生产字段。
    (12, "create table if not exists decision_reviews ("
        "uid text primary key, "
        "stratum text not null default '', "
        "decision_layer text not null default '', "
        "decision_status text not null default '', "
        "reason_codes text not null default '', "
        "policy_version text not null default '', "
        "legacy_keep_status text not null default '', "
        "bucket text not null default '', "
        "title text not null default '', "
        "sampled_at text not null default '', "
        "verdict text not null default '', "
        "note text not null default '', "
        "reviewed_at text not null default '', "
        "reviewer text not null default '')"),
    (12, "create index if not exists idx_decision_reviews_stratum "
        "on decision_reviews(stratum, verdict)"),
    # —— v13（2026-12-06）：A18 人工裁定层 ——
    # 用户拍板「方案 A：先裁定后应用」。控制台的误杀找回 / 分类纠正**只写这里**，
    # 绝不直接改 items.keep_status / bucket —— 那会破坏 A17「生产字段零改动」的
    # 对照基线，也会让 policy_version 版本比较失真。攒够一批后由
    # scripts/apply_decisions.py 双开关确认才一次性应用。
    #   action   restore(找回) / recategorize(改分类) / exclude(排除) /
    #            seen(标记看过) / note(仅备注)
    #   field    目标生产字段名，seen/note 为空串（不参与应用）
    #   applied  0 待应用 / 1 已应用；undone 1 表示已撤销（未应用的可撤）
    # 同一 uid 可多次裁定，应用时按 id 顺序执行，后裁定覆盖先裁定。
    (13, "create table if not exists human_decisions ("
        "id integer primary key autoincrement, "
        "uid text not null, "
        "action text not null, "
        "field text not null default '', "
        "old_value text not null default '', "
        "new_value text not null default '', "
        "reason_codes text not null default '', "
        "note text not null default '', "
        "reviewer text not null default 'local', "
        "decided_at text not null default '', "
        "applied integer not null default 0, "
        "applied_at text not null default '', "
        "undone integer not null default 0)"),
    (13, "create index if not exists idx_human_decisions_uid "
        "on human_decisions(uid, applied, undone)"),
    (13, "create index if not exists idx_human_decisions_pending "
        "on human_decisions(applied, undone, id)"),
    # —— v14（2026-12-07）：忠实度判定的证据溯源 ——
    # 用户指出「拿错原文判错摘要」。根因之一是判定时看到的证据构成
    # 无法追溯：同一份 faith_note 既可能是「标题+口播」判的，也可能是
    # 旧版「仅正文」判的，事后无法分辨；生成时用的原文与判定时的原文
    # 是否同一版（纠错稿被 force 重跑改过）也无从比较。
    #   source_hash   摘要生成时证据包的指纹（core.evidence.fingerprint）
    #   faith_evidence 判定时证据构成 + 指纹 + 口径版本，形如
    #                 "p4-2026-12-07|标题+话题+口播纠错稿|fp=abc123"
    # 两者不一致说明证据源已变，结论应是「需重新生成」而非「摘要编造」。
    (14, "alter table summaries add column source_hash text not null default ''"),
    (14, "alter table summaries add column faith_evidence text not null default ''"),
    # —— v15（2026-12-08）：判定层的证据指纹 ——
    # 病根：`decided_at` 有 78% 停在 12-06 及更早，而转录/OCR/关键帧一直在补。
    # 用同一份「现场证据」重算旧口径，806 条结论对不上库里那份（682 条从
    # core/keep 掉到 review）——不是口径改了，是**判定之后证据又变了，却没人
    # 重判**。这一列存判定时的证据指纹；守护每轮比对，变了才重判（毫秒级、
    # 不调 LLM），证据不变就绝不动 `decided_at`。
    (15, "alter table items add column evidence_fp text not null default ''"),
    # —— v16（2026-12-12）：控制台 /api/review 提速 ——
    # summaries / transcripts 此前只有 status 索引、没有 uid 索引，复核队列
    # 的 join（s.uid=i.uid / t.uid=i.uid）每次都对这两张表全表扫，一次
    # suspect_page 要扫 6 遍（实测单条 count 0.16s）。uid 是 join 键，
    # 补索引后 join 走查找；与既有 idx_*_uid（ima_items 同款）命名对齐。
    (16, "create index if not exists idx_summaries_uid on summaries(uid)"),
    (16, "create index if not exists idx_transcripts_uid on transcripts(uid)"),
    # 【R197 2026-12-14】正文补抓重试队列：导入时补抓失败的公众号条目在此排队，
    # 守护每轮低峰重试一批（指数退避），连败降级 dead 等人工。url 只允许
    # mp.weixin.qq.com（Q197 守卫锁定）。status: pending / done / dead。
    # 注意：表名不能复用 enrich_queue——那是 R30 的转录富化队列（列 state），
    # G40 僵尸守卫按其口径检查；正文重试是另一种语义，独立建表。
    (17, "create table if not exists body_retry_queue ("
         "uid text primary key, "
         "url text not null default '', "
         "attempts integer not null default 0, "
         "last_error text not null default '', "
         "next_retry_at text not null default '', "
         "status text not null default 'pending', "
         "created_at text not null default '', "
         "updated_at text not null default '')"),
    (17, "create index if not exists idx_body_retry_due on body_retry_queue(status, next_retry_at)"),
    # ── R270（2026-12-19）：内容发布时间（视频发布时刻，Unix 秒）──────
    # 抖音收藏接口不返回「收藏时间」（实测原始响应 122 个键里没有任何
    # collect/favorite 时间字段），但有 create_time（视频发布时间）。
    # 落这一列是为了拿到一个**真实**内容时间维度，用于按内容新旧检索/分层；
    # 不用 observed_at 代替 —— 那是采集时刻，同批几千条共用一个时间戳。
    # 0 = 未知（12-19 之前采集的历史条目）。
    #
    # ⚠ 改 schema 必须同时重启守护进程：守护持有的旧 SCHEMA_VERSION 会在
    #   connect() 时把 user_version 写回旧值，与本次升级打架
    #   （generate_video_keyframes.py 头注释记录过该竞态）。
    #
    # ⚠ 这里**只放索引，不放 add column**（R270 实测踩坑）：
    #   新库走 executescript(SCHEMA) 时 items 表已带 create_time 列，
    #   而新库的 user_version=0 → migrate() 会执行所有 versioned 迁移
    #   （条件 version < target <= SCHEMA_VERSION）→ 若 v18 里含
    #   `alter table items add column create_time` 就会报
    #   **duplicate column name: create_time**（Q223/Q225 建临时库的
    #   两条守卫当场报红）。
    #   正确分工（与 play_urls 那 6 列同一套惯例）：
    #     · SCHEMA            → 建列（新库直接有）
    #     · MIGRATIONS        → 幂等补列（存量库缺列时补，已存在则跳过）
    #     · VERSIONED_MIGRATIONS → 只放索引（create index if not exists 幂等）
    (18, "create index if not exists idx_items_create_time on items(create_time)"),
)


def set_app_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "insert into app_state (key, value, updated_at) values (?, ?, ?) "
        "on conflict(key) do update set value=excluded.value, "
        "updated_at=excluded.updated_at",
        (key, value, utc_now()),
    )
    conn.commit()


def get_app_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("select value from app_state where key=?", (key,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- Q72 事件流
#
# 此前「过去 7 天转了多少条 / 投递了几卷」只能 grep 日志文件——日志会被
# 轮转清掉，而且格式随改。events 表给这些时间序列问题一个稳定答案。

def log_event(
    conn: sqlite3.Connection,
    kind: str,
    ref: str = "",
    detail: str = "",
    ok: bool = True,
) -> int:
    """记一条事件。kind 分段建议：ingest/transcribe/summarize/quality/
    deliver/review/topic/error。

    不 commit——调用方决定事务边界（多数流水线脚本自己控制批次提交）。
    """
    cur = conn.execute(
        "insert into events (kind, ref, detail, ok, at) values (?,?,?,?,?)",
        (kind, ref or "", detail or "", 1 if ok else 0, utc_now()),
    )
    return int(cur.lastrowid or 0)


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=count_events / events_by_kind 零调用；G7/G8 用 SQL 直查 events 表
def count_events(
    conn: sqlite3.Connection,
    kind: str = "",
    since: str = "",
    until: str = "",
) -> int:
    """统计区间内的事件数。since/until 是 ISO 时间戳字符串。"""
    sql = "select count(*) from events where 1=1"
    args: list[Any] = []
    if kind:
        sql += " and kind=?"
        args.append(kind)
    if since:
        sql += " and at>=?"
        args.append(since)
    if until:
        sql += " and at<=?"
        args.append(until)
    return int(conn.execute(sql, args).fetchone()[0])


# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=count_events / events_by_kind 零调用；G7/G8 用 SQL 直查 events 表
def events_by_kind(
    conn: sqlite3.Connection,
    since: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按时间倒序取事件（默认近 limit 条）。"""
    sql = "select kind, ref, detail, ok, at from events"
    args: list[Any] = []
    if since:
        sql += " where at>=?"
        args.append(since)
    sql += " order by id desc limit ?"
    args.append(int(limit))
    rows = conn.execute(sql, args).fetchall()
    return [
        {"kind": r[0], "ref": r[1], "detail": r[2], "ok": bool(r[3]), "at": r[4]}
        for r in rows
    ]


def ensure_seq(conn: sqlite3.Connection) -> int:
    """Q59：为 items 一次性分配稳定序号（只增不改）。

    按 uid 排序分配保证确定性；已有 seq 的行绝不重排。新条目由
    同步流程插入（seq 为空），下次 build 前调用本函数补齐。
    返回本次新分配的条数。
    """
    row = conn.execute("select max(seq) from items").fetchone()
    nxt = (row[0] or 0) + 1
    changed = 0
    for r in conn.execute("select uid from items where seq is null order by uid").fetchall():
        # Q55：等写锁的重试统一走 core.db_retry（tenacity）。
        # 行为不变：只在 locked 时重试、固定 30s、最多 20 次。
        _execute_locked(conn, "update items set seq=? where uid=?", (nxt, r["uid"]))
        nxt += 1
        changed += 1
    if changed:
        conn.commit()
    return changed


@contextmanager
def atomic(conn: sqlite3.Connection, name: str = "sp"):
    """把一段多表写入包成**原子单元**（SAVEPOINT）。

    【为什么需要 SAVEPOINT 而不是 BEGIN】
    调用方（summarize_batch 等）自己管事务与 commit。若这里用
    ``BEGIN``，会与调用方的事务打架（SQLite 不支持嵌套 BEGIN），
    且失败时只能整体 rollback，把调用方已做的其他写一起丢掉。
    SAVEPOINT 是**嵌套**的：它在本事务里开一个子事务，
    回滚只影响子事务内的写，调用方的其他写不受影响。

    【解决的具体问题】
    R267 对标 douyin-to-obsidian 的「事务提交」：
    ``save_summary`` 一次写 **summaries + summary_versions**（旧版归档）两张表。
    中途失败时非事务写法会留下：
      · summaries 被写成新内容（可能只有一半字段）；
      · summary_versions 多出一条**孤儿归档**（归档了但主表没改成）。
    实测（R267 临时库）：非事务 → summary=HALF_WRITTEN 且归档 780→781；
    事务 → 两者一起回滚，无半成品。

    【与 PERF_INDEXES 的关系】实测无冲突：
    6 条 PERF_INDEXES 已全部建好，索引与事务边界正交，
    SAVEPOINT 不触发重建、不影响索引可用性。

    用法：
        with atomic(conn):
            conn.execute(...)
            conn.execute(...)
        # 正常退出 = 释放 savepoint（写入保留，等调用方 commit）
        # 抛异常   = 回滚到 savepoint（只回滚块内的写）
    """
    conn.execute(f"savepoint {name}")
    try:
        yield conn
    except Exception:
        # 回滚**只限**本 savepoint 内的写；调用方的事务与已做的写不受影响
        conn.execute(f"rollback to savepoint {name}")
        conn.execute(f"release savepoint {name}")
        raise
    else:
        conn.execute(f"release savepoint {name}")


def backup_database(db_path: Path, target: Path) -> None:
    """用 SQLite backup API 备份库文件（WAL 安全）。

    shutil.copy2 直接复制文件在 WAL 模式下会漏掉 -wal 里未合并的数据，
    得到缺尾备份。backup API 通过源连接读完整快照（含 -wal 内容），
    且备份期间源库可继续被其他进程读写。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
            # 快照不要继承 WAL 模式：WAL 库每被打开一次就会产生 -shm/-wal
            # 侧车，备份目录越积越脏；而备份是一次性快照，delete 模式更合适
            # （单文件就是完整数据，拷给别人也不会漏尾）。
            try:
                dst.execute("pragma journal_mode=delete")
            except sqlite3.Error:
                pass  # 设置失败不影响备份内容，只是多一对侧车
        finally:
            dst.close()
    finally:
        src.close()


def backfill_media_kind(conn: sqlite3.Connection) -> int:
    """按处理痕迹推断 media_kind，只填空值，不覆盖已有判断。

    - transcript_status ok/empty/failed：都走过视频下载与转录 → video
      （empty 多为纯音乐视频，没有可转的人声，但载体仍是视频）
    - skipped_no_video：没取到视频地址，多半是图文/图集 → image
    - not_requested：还没轮到，无法判断 → 保持 unknown
    """
    existing = {row[1] for row in conn.execute("pragma table_info(items)")}
    if "media_kind" not in existing:
        return 0
    rules = [
        ("video", "('ok', 'empty', 'failed')"),
        ("image", "('skipped_no_video')"),
    ]
    changed = 0
    for kind, statuses in rules:
        cur = conn.execute(
            f"update items set media_kind = ? where media_kind = '' "
            f"and transcript_status in {statuses}",
            (kind,),
        )
        changed += cur.rowcount
    conn.commit()
    return changed


def migrate(conn: sqlite3.Connection) -> None:
    # Q82（2026-12-05）：schema 版本化管理。SCHEMA_VERSION 是代码期望的版本；
    # 存量库 user_version=0 时按幂等列迁移（MIGRATIONS）补齐后盖章为当前版本。
    # 此后改表结构：SCHEMA_VERSION += 1，并在 VERSIONED_MIGRATIONS 追加
    # (目标版本, ddl)。库版本高于代码版本时拒绝访问，防旧代码写坏新库。
    version = conn.execute("pragma user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本({version})高于代码期望({SCHEMA_VERSION})，"
            "请先升级代码再访问数据库"
        )
    for table, column, ddl in MIGRATIONS:
        existing = {row[1] for row in conn.execute(f"pragma table_info({table})")}
        if column not in existing:
            # 守护子进程常持写锁（审查脚本的事务横跨多次 LLM 调用，
            # 每 10 条才 commit，锁窗只在 commit 瞬间出现）。带退避重试：
            # 每 30s 试一次，最多 20 次（约 10 分钟）——总能在某个 commit
            # 窗口挤进去。非锁类错误立即抛出。
            # Q55：重试逻辑统一到 core.db_retry（tenacity），行为不变。
            _execute_locked(conn, ddl)
    for target, ddl in VERSIONED_MIGRATIONS:
        if version < target <= SCHEMA_VERSION:
            _execute_locked(conn, ddl)
    if version < SCHEMA_VERSION:
        # pragma user_version 不支持绑定参数；SCHEMA_VERSION 是代码内 int
        # 常量，无注入面。
        conn.execute(f"pragma user_version={SCHEMA_VERSION}")
    conn.commit()
    # 每个入口都经过 migrate，顺手补齐 media_kind。
    # 这个函数此前只定义、从未被调用（死代码），后果是 sync 新拉进来的条目
    # media_kind 一直是空串 → 「图文 289 条」的分流、关键帧任务、封面渲染
    # 都少了判断依据。幂等且只填空值，跑一遍成本可忽略。
    backfill_media_kind(conn)
    # E5：热路径覆盖索引（幂等、缺列/锁争用跳过、不改 SCHEMA_VERSION）。
    ensure_perf_indexes(conn)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("pragma busy_timeout=30000")
        # Q81（2026-12-05）：WAL 让读写不再互斥——守护写库时 status/控制台
        # 只读查询不会被阻塞到超时。journal_mode 是库级持久设置（首次执行即
        # 写入库头，后续所有连接包括绕过本函数直连的脚本都生效）；
        # synchronous=NORMAL 是连接级设置，WAL 下掉 fsync 换吞吐且不牺牲
        # 崩溃一致性（事务完整性仍有保证，只丢最近一个检查点后的电力持久性）。
        conn.execute("pragma journal_mode=WAL")
        conn.execute("pragma synchronous=NORMAL")
        # Q82：当前 SCHEMA 尚未声明任何外键约束，此开关暂时是零操作。先打开，
        # 外键约束随 VERSIONED_MIGRATIONS 落地时自动生效。删除路径已确认只按
        # uid/主键删（catalog.py:136 / cli.py:149 / store.py ima_items 清理）。
        conn.execute("pragma foreign_keys=ON")
        conn.executescript(SCHEMA)
        migrate(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_item(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    now = utc_now()
    # 标题的平台垃圾尾巴（「……版本过低，升级后可展示全部信息」）在写入处就剥掉。
    # 归属单源在 core.textutil（卷面展示、摘要输入、库内存储共用同一份规则）。
    # 放在 upsert 这一层是因为：采集、sync、rebuild 三条写入路径都经过这里，
    # 而 rebuild 的数据源（rows.json / notes）本身是脏的——只在输出层剥，
    # 每天 12:30/21:30 的 refresh→sync→rebuild 就会把脏标题写回库。
    from core.textutil import strip_junk_tail
    item = {**item, "title": strip_junk_tail(item.get("title") or "")}
    conn.execute(
        """
        insert into items (uid, platform, native_id, title, author, observed_at, source_url,
                           bucket, transcript_status, transcript_len, note_path, source,
                           first_seen, last_seen, media_kind, image_urls, ocr_text,
                           create_time)
        values (:uid,:platform,:native_id,:title,:author,:observed_at,:source_url,
                :bucket,:transcript_status,:transcript_len,:note_path,:source,:now,:now,
                :media_kind,:image_urls,:ocr_text,:create_time)
        on conflict(uid) do update set
            title=excluded.title,
            author=excluded.author,
            observed_at=excluded.observed_at,
            source_url=excluded.source_url,
            -- P0 2026-12-10：catalog.rebuild() 的 bucket 数据源 scripts/rows.json
            -- 是 12-06 冻结的老快照（只有大类组名/未归类）。bucket 的权威来源是
            -- 采集写入 + backfill_bucket 的现码分类器回填（细分领域名）。若在此
            -- 覆盖，每天 12:30/21:30 的 refresh→sync→rebuild 每轮都会把回填结果
            -- 冲回老快照（实测 413 条被打回「未归类」）。此处冲突时保留库内原值；
            -- 新条目 insert 时仍照常写 excluded.bucket，采集语义不变。
            bucket=items.bucket,
            -- 收藏夹重新采集时不回退转录状态，防止已转录的条目被重复处理
            transcript_status=case when excluded.transcript_status in ('', 'not_requested')
                                   then items.transcript_status else excluded.transcript_status end,
            transcript_len=case when excluded.transcript_status in ('', 'not_requested')
                                then items.transcript_len else excluded.transcript_len end,
            note_path=excluded.note_path,
            source=excluded.source,
            last_seen=excluded.last_seen,
            media_kind=case when excluded.media_kind != '' then excluded.media_kind else items.media_kind end,
            image_urls=case when excluded.image_urls != '' then excluded.image_urls else items.image_urls end,
            ocr_text=case when excluded.ocr_text != '' then excluded.ocr_text else items.ocr_text end,
            -- R270：内容发布时间。冲突时**只在传入非 0 时覆盖** ——
            -- 重建路径（catalog.rebuild）拿不到 create_time，若无脑覆盖会把
            -- 已经记上的时间戳抹成 0。
            create_time=case when excluded.create_time != 0
                             then excluded.create_time else items.create_time end
        """,
        {**{key: item.get(key, "") for key in (
            "uid", "platform", "native_id", "title", "author", "observed_at",
            "source_url", "bucket", "transcript_status", "transcript_len",
            "note_path", "source", "media_kind", "image_urls", "ocr_text",
        )}, "now": now, "create_time": int(item.get("create_time") or 0)},
    )


def add_deadletter(
    conn: sqlite3.Connection,
    *,
    uid: str,
    platform: str,
    native_id: str,
    kind: str,
    detail: str = "",
) -> bool:
    """同一 uid 的同类漂移只保留一条记录，避免每天刷屏。

    【R264 2026-12-19】去重口径从「只看 status='open'」改为「同 uid+kind
    历史上只保留一条」：

    旧逻辑只查 `status='open'`，一旦这条被消解（人工点一次或自动消解），
    去重保护就失效 → 次日同一问题再漂移时又 INSERT 一条新行 → 死信表
    无限增长。实测 douyin:7715478667152854307 在 12-16/17/18 连续开了
    3 条：每条当天被消解、次日又新开，根因没变却刷了 3 行。

    现改为：同 uid+kind 若已有记录（不论 open/resolved），就**重开**那一条
    （status='open' + 更新 detected_at/detail/清空 resolved_at），不再新增。
    这样死信表对每个 (uid, kind) 恒定 ≤1 行，历史消解原因保留在
    resolution 字段可追溯。

    返回 True=新开了一条（表里原本没有），False=复用已有记录。
    """
    existing = conn.execute(
        "select id, status from deadletter where uid=? and kind=? "
        "order by id desc limit 1",
        (uid, kind),
    ).fetchone()
    if existing:
        # 已消解过又复发 → 重开同一条，不再另起一行。
        conn.execute(
            "update deadletter set status='open', detected_at=?, detail=?, "
            "resolved_at='', resolution='' where id=?",
            (utc_now(), detail, existing["id"]),
        )
        return False
    conn.execute(
        "insert into deadletter (uid, platform, native_id, kind, detected_at, detail, status)"
        " values (?,?,?,?,?,?, 'open')",
        (uid, platform, native_id, kind, utc_now(), detail),
    )
    return True


def body_not_required(conn: sqlite3.Connection, uid: str) -> bool:
    """该条目的正文是否**非必需**（已判丢弃 → 补正文没有意义）。

    【R264 2026-12-19】死信每日重复的根因修复。

    `record_content_drifts` 过去只认「有 ok 转录或已有摘要」才算正文齐备。
    但已判 `excluded/drop` 的条目**永远不会**有正文（价值过滤已经决定
    不要它了），于是它每天都满足「缺正文」→ 每天新开一条 content 死信。
    实测 12-16/17/18 连续三天为 douyin:7715478667152854307 开信，而该条
    四态是 excluded/drop（游戏/带货类，价值过滤判丢）。

    库里已有的正确原则只存在于人工操作里（id=3 的消解理由写着
    「已被价值过滤判 drop（带货），不需要正文，关闭」），没进代码。

    这里把该原则固化成单一真相源：
    - `decision_layer='excluded'` → 已排除，任何状态都不进卷，正文无用
    - `decision_status='drop'`   → 同上（覆盖历史遗留 keep_status='drop'）

    只看四态层，不看旧字段 `keep_status`（A17 后两者分叉过，
    见 docs/审查禁错清单.md §7.8 第 2 条：拿旧字段当保护口径会静默扩大
    影响面）。

    Args:
        conn: 已打开的连接。
        uid: 条目 uid。

    Returns:
        True=正文非必需（不该为它记 content 死信）。
    """
    # 四态列是 v12 migration 加的，老备份库与内存测试库可能没有 → 先探测。
    cols = {r[1] for r in conn.execute("pragma table_info(items)")}
    if not {"decision_layer", "decision_status"} <= cols:
        # 没有四态列 = 这套库还没跑过 A17 迁移，四态不可知 → 不能凭「可能已
        # 丢弃」就跳过死信（那会漏记真待办）。按「正文仍属必需」处理。
        row = conn.execute(
            "select 1 from items where uid=?", (uid,)
        ).fetchone()
        # 条目不存在 → 已删除，不该为它记死信。
        return row is None
    row = conn.execute(
        "select decision_layer, decision_status from items where uid=?",
        (uid,),
    ).fetchone()
    if not row:
        # 条目已不存在（被 accept-new 删掉）→ 同样不需要正文。
        return True
    return row["decision_layer"] == "excluded" or row["decision_status"] == "drop"


def open_deadletters(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "select * from deadletter where status='open' order by detected_at desc"
    ).fetchall()
    return [dict(row) for row in rows]


def resolve_deadletter(conn: sqlite3.Connection, uid: str, resolution: str) -> int:
    cursor = conn.execute(
        "update deadletter set status='resolved', resolved_at=?, resolution=?"
        " where uid=? and status='open'",
        (utc_now(), resolution, uid),
    )
    # 这里自己提交：调用方（控制台用 `with connect(...)` 会自动提交，脚本里
    # 常常直接调）如果忘了提交，这条 update 在 close 时静默回滚 —— 表面上
    # 返回 1、库里仍是 open（R21 排查时实际踩到，死信「关掉了」但其实没关）。
    conn.commit()
    return cursor.rowcount


def close_finished_enrich(conn: sqlite3.Connection) -> int:
    """富化队列：已经拿到正文 / 已判 drop 的 pending 收尾成 done。

    R30（2026-12-06）：enrich_queue 只有 `enrich plan` 一个写入方，真正的
    转录早改由 transcribe_batch 负责，队列从来没人消费。结果 12-03 排的
    5 条到 12-06 还挂 pending（其中 4 条 transcript ok + 摘要 ok，
    1 条已判 drop），status 里的 enrich_pending 成了僵尸计数。

    判定口径：转录终态（ok / filtered / skipped_no_video / empty）或
    keep_status='drop' 都不再需要富化；只有 not_requested / failed 还留着，
    那部分由转录链路自己推进（不靠这条队列）。
    """
    cursor = conn.execute(
        "update enrich_queue set state='done', updated_at=? "
        "where state='pending' and uid in ("
        "  select uid from items where transcript_status in "
        "  ('ok','filtered','skipped_no_video','empty') or keep_status='drop'"
        ")",
        (utc_now(),),
    )
    # 与 resolve_deadletter 同理：调用方常直接调、忘了提交，close 时静默回滚。
    conn.commit()
    return cursor.rowcount


def start_run(conn: sqlite3.Connection, command: str) -> int:
    cursor = conn.execute(
        "insert into runs (started_at, command) values (?,?)", (utc_now(), command)
    )
    return int(cursor.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    input_count: int = 0,
    promoted: int = 0,
    drift: int = 0,
    detail: str = "",
) -> None:
    conn.execute(
        "update runs set finished_at=?, status=?, input_count=?, promoted=?, drift=?, detail=?"
        " where id=?",
        (utc_now(), status, input_count, promoted, drift, detail, run_id),
    )


def upsert_ima_items(
    conn: sqlite3.Connection,
    kb_id: str,
    rows: list[dict[str, Any]],
    *,
    folder_id: str = "",
) -> int:
    """把 get_knowledge_list 的一页结果灌进本地镜像表。

    只做 upsert，不删除。ima 侧删掉的条目会留在这里作为历史痕迹，
    由 prune_ima_items 单独清理。文件夹条目(media_type=99)同样收录，
    靠 can_fetch=0 区分。
    """
    now = utc_now()
    written = 0
    for row in rows:
        media_id = row.get("media_id") or ""
        if not media_id:
            continue
        folder = row.get("folder_info") or {}
        conn.execute(
            """
            insert into ima_items (media_id, kb_id, folder_id, title, introduction,
                                   media_type, file_size, created_at, can_fetch, synced_at,
                                   uid, content_hash)
            values (?,?,?,?,?,?,?,?,?,?,?,?)
            on conflict(media_id) do update set
                kb_id=excluded.kb_id,
                folder_id=excluded.folder_id,
                title=excluded.title,
                introduction=excluded.introduction,
                media_type=excluded.media_type,
                file_size=excluded.file_size,
                created_at=excluded.created_at,
                can_fetch=excluded.can_fetch,
                synced_at=excluded.synced_at,
                uid=excluded.uid,
                content_hash=excluded.content_hash
            """,
            (
                media_id,
                kb_id,
                folder.get("folder_id") or folder_id or row.get("parent_folder_id") or "",
                row.get("title") or "",
                row.get("introduction") or "",
                int(row.get("media_type") or 0),
                int(row.get("file_size") or 0),
                row.get("create_time") or "",
                1 if row.get("can_fetch_content") else 0,
                now,
                # Q84：uid / content_hash 让「远端这条」能对回「本地那条」，
                # 不再只能靠标题。空值时保留旧值（避免镜像刷新把追溯信息抹掉）。
                row.get("uid") or "",
                row.get("content_hash") or "",
            ),
        )
        written += 1
    return written


def search_ima_title(
    conn: sqlite3.Connection,
    keyword: str,
    *,
    limit: int = 20,
    kb_id: str = "",
) -> list[dict[str, Any]]:
    """标题精确/模糊匹配。这是 ima 缺失的那一路检索在本地补齐的部分。"""
    like = f"%{keyword}%"
    sql = (
        "select media_id, kb_id, folder_id, title, media_type, file_size, created_at, can_fetch"
        " from ima_items where (title like ? or introduction like ?)"
    )
    params: list[Any] = [like, like]
    if kb_id:
        sql += " and kb_id = ?"
        params.append(kb_id)
    sql += " order by case when title = ? then 0 when title like ? then 1 else 2 end, title"
    params.extend([keyword, f"{keyword}%"])
    sql += " limit ?"
    params.append(limit)
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def ima_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("select count(*) as c from ima_items").fetchone()["c"]
    fetchable = conn.execute(
        "select count(*) as c from ima_items where can_fetch=1"
    ).fetchone()["c"]
    folders = conn.execute(
        "select count(*) as c from ima_items where media_type=99"
    ).fetchone()["c"]
    by_kb = [
        dict(row)
        for row in conn.execute(
            "select kb_id, count(*) as c from ima_items group by kb_id order by c desc"
        ).fetchall()
    ]
    return {
        "total": total,
        "fetchable": fetchable,
        "folders": folders,
        "by_kb": by_kb,
    }


def prune_ima_items(conn: sqlite3.Connection, kb_id: str, alive_ids: set[str]) -> int:
    """镜像重建后清掉 ima 侧已不存在的条目。alive_ids 来自一次完整遍历。"""
    rows = conn.execute(
        "select media_id from ima_items where kb_id = ?", (kb_id,)
    ).fetchall()
    stale = [row["media_id"] for row in rows if row["media_id"] not in alive_ids]
    for media_id in stale:
        conn.execute("delete from ima_items where media_id = ?", (media_id,))
    return len(stale)


def save_transcript(
    conn: sqlite3.Connection,
    *,
    uid: str,
    native_id: str,
    text: str,
    duration: float,
    model: str,
    status: str = "ok",
    error: str = "",
    halluc_status: str = "",
    halluc_note: str = "",
    ts_segments: str = "",
    platform: str = "douyin",
) -> None:
    """转录结果单独落表，永远不写回 douyin-kb/*.md。

    笔记文件参与 content_sha256 计算，一旦把转录文本写进去，
    下次同步会把「自己加的转录」误判成上游内容变更，触发整批漂移。
    所以正文存这里，笔记里最多由渲染层按需回填。
    """
    # Q60（2026-12-05）：重转录覆盖正文后，旧纠错产物不再对应新正文——
    # 若只重置 halluc_* 而留着 polish_status='ok'，suspect 条目重跑后会
    # 带着旧纠错状态静默免检回主卷，而摘要读的是上一版正文。先取旧正文
    # 比对，变了才重置纠错三件（调用方重跑同一条不丢已有纠错）。
    old = conn.execute(
        "select text, coalesce(attempts, 0) as attempts from transcripts where uid=?", (uid,)
    ).fetchone()
    text_changed = old is None or (old["text"] or "") != text
    # Q103：失败次数必须落库。不落的话跨进程/跨天无法判断「已经试过几次」，
    # 永久失败的条目会天天重跑（每次都要下载+解码，纯浪费）。
    attempts = (old["attempts"] if old is not None else 0) or 0
    attempts = attempts + 1 if status == "failed" else 0
    conn.execute(
        """
        insert into transcripts (uid, platform, native_id, text, chars, duration,
                                 model, status, error, created_at,
                                 halluc_status, halluc_note, ts_segments, attempts)
        values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        on conflict(uid) do update set
            text=excluded.text, chars=excluded.chars, duration=excluded.duration,
            model=excluded.model, status=excluded.status, error=excluded.error,
            created_at=excluded.created_at,
            halluc_status=excluded.halluc_status, halluc_note=excluded.halluc_note,
            ts_segments=excluded.ts_segments, attempts=excluded.attempts
        """,
        (uid, platform, native_id, text, len(text), duration, model, status, error, utc_now(),
         halluc_status, halluc_note, ts_segments, attempts),
    )
    if text_changed and old is not None:
        conn.execute(
            "update transcripts set polished='', polish_status='not_requested', "
            "polish_attempts=0 where uid=?",
            (uid,),
        )
    conn.execute(
        "update items set transcript_status=?, transcript_len=? where uid=?",
        (status, len(text), uid),
    )


def transcript_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("select count(*) as c from transcripts").fetchone()["c"]
    ok = conn.execute(
        "select count(*) as c from transcripts where status='ok' and chars>0"
    ).fetchone()["c"]
    chars = conn.execute("select coalesce(sum(chars),0) as c from transcripts").fetchone()["c"]
    by_status = [
        dict(row)
        for row in conn.execute(
            "select status, count(*) as c from transcripts group by status order by c desc"
        ).fetchall()
    ]
    pending = conn.execute(
        "select count(*) as c from items where transcript_status='not_requested'"
    ).fetchone()["c"]
    return {
        "transcribed": total,
        "with_text": ok,
        "total_chars": chars,
        "by_status": by_status,
        "pending": pending,
    }


def save_summary(
    conn: sqlite3.Connection,
    *,
    uid: str,
    native_id: str,
    summary: str,
    points: list[str],
    value: str,
    tags: list[str],
    tools: list[dict[str, str]] | None = None,
    questions: list[str] | None = None,
    concepts: list[dict[str, str]] | None = None,
    evidence: str = "",
    model: str,
    source_len: int,
    status: str = "ok",
    error: str = "",
    platform: str = "douyin",
    prompt_hash: str = "",
) -> None:
    """单条摘要。points/tags 用 | 分隔存字符串，避免为一点结构化数据加表。

    tools / concepts 是 JSON 数组；questions 用 | 分隔（和 points 一致）。
    evidence 是依据类型标记（口播转录 / 标题简介推断），用于回答时溯源。
    以上都只服务「更易召回 + 可溯源」，不参与 content_sha256。
    """
    tool_json = json.dumps(tools or [], ensure_ascii=False)
    concept_json = json.dumps(concepts or [], ensure_ascii=False)

    # ---- Q80（2026-12-05）：摘要可迭代 ----
    # 原来直接覆盖，改了 prompt 之后旧版本就没了，无法回答
    # 「改 prompt 之后是变好还是变坏」。
    # 现在：同一 uid 重跑时 version 递增，**旧版本先归档到 summary_versions**，
    # prompt_hash 记下用的是哪个 prompt（同样的 prompt 重跑不升版本）。
    # R267：归档旧版本 + 写新摘要是**两张表**的写入，必须原子。
    # 中途失败时非事务写法会留下「主表写了一半 + 归档成了孤儿」。
    # 用 SAVEPOINT（不是 BEGIN）——不与调用方自己的事务打架，
    # 回滚只影响本块，调用方已做的其他写不受影响。
    with atomic(conn, "sp_save_summary"):
        version = 1
        old = conn.execute(
            "select version, summary, points, model, prompt_hash, status "
            "from summaries where uid=?", (uid,)
        ).fetchone()
        if old is not None:
            old_hash = old["prompt_hash"] or ""
            old_version = int(old["version"] or 1)
            if old_hash and old_hash == prompt_hash:
                # 同一个 prompt 重跑 → 不升版本，直接覆盖（幂等）
                version = old_version
            else:
                version = old_version + 1
                # 归档旧版本（只在内容真的变了时归档，避免刷历史）
                if (old["summary"] or "") != summary or (old["points"] or "") != "|".join(points):
                    conn.execute(
                        "insert or replace into summary_versions "
                        "(uid, version, summary, points, model, prompt_hash, status, at) "
                        "values (?,?,?,?,?,?,?,?)",
                        (uid, old_version, old["summary"] or "", old["points"] or "",
                         old["model"] or "", old_hash, old["status"] or "", utc_now()),
                    )

        conn.execute(
            """
            insert into summaries (uid, platform, native_id, summary, points, value, tags,
                                   tools, questions, concepts, evidence,
                                   model, source_len, status, error, created_at,
                                   version, prompt_hash)
            values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            on conflict(uid) do update set
                summary=excluded.summary, points=excluded.points, value=excluded.value,
                tags=excluded.tags, tools=excluded.tools,
                questions=excluded.questions, concepts=excluded.concepts,
                evidence=excluded.evidence,
                model=excluded.model, source_len=excluded.source_len, status=excluded.status,
                error=excluded.error, created_at=excluded.created_at,
                version=excluded.version, prompt_hash=excluded.prompt_hash
            """,
            (uid, platform, native_id, summary, "|".join(points), value, "|".join(tags),
             tool_json, "|".join(questions or []), concept_json, evidence,
             model, source_len, status, error, utc_now(), version, prompt_hash),
        )


# ---------------------------------------------------------------- Q70 needs_rewrite
#
# 质检结果要**反向约束生成**：摘要被判 suspect 说明它写错了，
# 下一轮应该用更好的输入（纠错后正文）重写一次，而不是原样再跑一遍
# 得到同样的错摘要。
#
# 重写次数上限：重写后仍 suspect 就转人工，不再无限重试——
# 无限重试会让「待摘要」永远排不空，队列卡死。
#
# 【2026-12-06 实测：2 → 1】Q70 闭环真跑起来之后，连续统计 88 条重写后重判
# 的条目：**全部仍 suspect，0 条转 ok**。抽查后确认不是重写没生效（它确实
# 删掉了原文没有的内容），而是这批条目的正文本身不可用（歌词、纯音乐、
# ASR 退化、无意义口语）—— 摘要怎么写都拿不到原文依据，第二次机会收益为 0，
# 每多给一次就是白烧一次大模型调用（实测单条 ~3s，205 条 ≈ 10 分钟 GPU）。
# 真有内容的条目一次重写就能修好（旺角卡门那条把「刘德华/张学友」的
# 编造全删了）。要恢复两次机会，把这里改回 2 即可。

MAX_REWRITE = 1

# 摘要失败重试上限。三处必须同一个数（守护的待摘要计数、看护的待办计数、
# summarize_batch 的实际重试）：谁偏了都会造成「一边说没活了、一边还在挑」，
# 表现为守护空转或条目永远重复摘要（R21 实测：8 条 ASR 乱码条目被反复
# 重新摘要，产出「内容乱码无法提取」这类垃圾摘要）。
SUMMARY_MAX_ATTEMPTS = 3

# 待摘要候选的**唯一** WHERE 子句（R25）。
# count_summary_pending（计数）与 summarize_batch.pick_rows（挑选）共用它，
# 两者不可能再分叉：过去计数和挑选各写一份，出现过「计数说没活、挑选
# 还在挑」和反过来的两种空转。占位符是 attempts 上限（SUMMARY_MAX_ATTEMPTS）。
#
# 2026-12-08：证据来源从「仅口播」放宽到「口播**或**画面文字」。
# 原来要求 `t.status='ok' and t.chars>0`，纯图文（无口播、原文在
# items.ocr_text）与「视频帧 OCR 补出画面文字」的条目永远进不了摘要队列
# → 无摘要 → 判定层判 NO_EVIDENCE → 永久弃权。实测 264 条有 OCR 无转录
# 无摘要，85 条卡在 review/hold（混音「什么是压缩」OCR 994 字、柯芝 k75
# OCR 262 字都被卡）。调用方须用 left join transcripts（无转录时 t 为 NULL）。
# 注意 not exists 里的 s.uid 必须用 i.uid —— t 可能为空，用 t.uid 会漏判。
SUMMARY_PENDING_WHERE = """
    (
        (t.status = 'ok' and t.chars > 0)
        or length(coalesce(i.ocr_text, '')) >= 20
    )
    -- 2026-12-08：这里是「keep_status 不等于 drop」，A17 切换前判死的条目
    -- 全库 keep_status='drop'，导致 221 条 review/hold 明明关键帧已抽完、
    -- 画面文字有 25~686 字，却永远排不进摘要队列（待摘要恒为 7 条）。
    -- 改为按判定层排除，与 generate_video_keyframes / pipeline_daemon 同口径：
    -- 只排明确 excluded，其余都该被摘要一次再判。
    and coalesce(i.decision_layer, '') != 'excluded'
    and not exists (select 1 from summaries s
                    where s.uid = i.uid and s.status = 'ok')
    and not exists (select 1 from summaries s
                    where s.uid = i.uid and s.status = 'no_body')
    and not exists (select 1 from summaries s
                    where s.uid = i.uid
                      and s.status in ('failed', 'gave_up')
                      and coalesce(s.attempts, 0) >= ?)
"""


# 「置 needs_rewrite=1」的**唯一 SQL 口径**（R266）。
# 此前有 9 处脚本各自手写裸 SQL，而真相源函数零调用——真相源存在却没人用，
# 等于没有真相源：改判据（加列/改条件）必然漏改其中若干处。
# 两份 SQL 的区别只在「是否同时清零重试次数」，语义不同，故分开列明。
NEEDS_REWRITE_SQL = "update summaries set needs_rewrite=1 where uid=?"
NEEDS_REWRITE_RESET_SQL = (
    "update summaries set rewrite_attempts=0, needs_rewrite=1 where uid=?")


def mark_needs_rewrite(conn: sqlite3.Connection, uid: str, *,
                       reset_attempts: bool = False) -> None:
    """质检判 suspect 时打上「需要重写」标记。

    R266：这是「置 needs_rewrite=1」的**唯一真相源**。

    语义要点：
      · 默认只置标记，**不动** ``rewrite_attempts``——重试次数由重写链路自己管。
      · ``reset_attempts=True`` 时同时把重试次数清零，用于「正文已换新，
        之前那几次失败不再作数」的场合（如 ASR 尾部清洗后重摘）。
      · **不 commit**：调用点多在事务中间（同一批还要写 transcripts/items），
        提前提交会破坏调用方的原子性。调用方自行 commit。
    """
    conn.execute(
        NEEDS_REWRITE_RESET_SQL if reset_attempts else NEEDS_REWRITE_SQL,
        (uid,))


def clear_needs_rewrite(conn: sqlite3.Connection, uid: str) -> None:
    """重写成功（或者人工确认没问题）时清掉标记。"""
    conn.execute(
        "update summaries set needs_rewrite=0, rewrite_attempts=0 where uid=?",
        (uid,))
    conn.commit()


def prune_stale_needs_rewrite(conn: sqlite3.Connection) -> int:
    """清掉「不进卷」条目的重写标记，返回清掉的条数（R74，2026-12-12）。

    病根：needs_rewrite 打标时不看归卷，之后条目失效（gone_at）或被排除
    （excluded）后标记残留——claim_rewrites/count_rewrites 按进卷口径不会
    认领它们，但质量页「待重写」是全库口径，于是 2 条已取消收藏的条目
    永远挂在待办列表上，人点「重写」也是白做。

    与 claim_rewrites 的进卷口径不矛盾：那边是「能不能重写」，这边是
    「该不该挂着」。不进卷 = 用户永远看不到重写结果 = 待办失去意义。
    清标记不改摘要本身（faith_status/summary 原样），条目若哪天重新进卷、
    忠实度抽检再判 suspect 时 mark_needs_rewrite 会重新打标，无信息损失。
    """
    cur = conn.execute(
        f"update summaries set needs_rewrite=0, rewrite_attempts=0 "
        f"where needs_rewrite=1 and uid not in "
        f"(select i.uid from items i where {in_volume_where('i')})"
    )
    return cur.rowcount


# 重写候选的**唯一口径**：认领（claim_rewrites）、计数（count_rewrites）、
# 守护触发器（pipeline_daemon.count_pending_rewrite）必须共用这一句。
# 历史上这三处各写各的，导致「标记了但没人取」和「取到了但触发器不看」两种断链。
def in_volume_where(alias: str = "i", *, include_asset: bool = False) -> str:
    """「这条会进 ima 卷吗」的**唯一** SQL 片段（R25 口径唯一来源）。

    A17 切生产（2026-12-07）后，进卷不再是「keep_status 非 drop」：

    ==================  ==========================
    decision_layer      decision_status  → 去处
    ==================  ==========================
    core                keep             → 主分类卷
    review              hold             → 30 弃权卷（也投递，用户自己判断）
    asset               keep             → 31 素材与图集卷（**仅 build_kb**）
    excluded            *                → 不进卷
    ==================  ==========================

    两套口径实测差得很远（2026-12-07）：
    - 旧口径（keep_status 非 drop）2210 条
    - 本口径 2924 条
    - 旧多算 252 条（asset 不投递），旧**漏算 966 条**（drop→弃权卷）

    Args:
        include_asset: 是否把 ``asset/keep`` 也算作「进卷」。**默认 False**，
            因为 asset 的正文读不出可核验文字，把它纳入质检/重写池/待办计数
            只会产生永远做不完的假待办。只有 ``build_kb`` 建卷时传 True——
            素材要有归宿（见 SLOT_GALLERY 的注释），但不能被质检盯上。

    参数是表别名：``items`` 无别名时传空串，有别名（``items i``）时传 ``"i"``。
    写死 ``i.`` 在无别名的查询里会报 no such column——这是最容易踩的坑。

    【Q68 2026-12-10】失效条目（取消收藏/视频被删，``gone_at`` 非空）在
    任何口径下都不进卷——用户口径「取消收藏＝不要了」。此前只有 build_kb
    两处自带 gone_at 条件，综述采样/忠实度待检/重写池等走本函数的地方
    仍会引用失效条目（重蹈「综述残留游戏」覆辙）。现把排除收进唯一来源，
    所有调用方自动一致；build_kb 自带的冗余条件保留（双保险，语义相同）。
    """
    p = f"{alias}." if alias else ""
    out = ("("
           f"({p}decision_layer = 'core' and {p}decision_status = 'keep') "
           f"or ({p}decision_layer = 'review' and {p}decision_status = 'hold')")
    if include_asset:
        out += f" or ({p}decision_layer = 'asset' and {p}decision_status = 'keep')"
    out += f") and ({p}gone_at is null or {p}gone_at = '')"
    return out


# 默认别名 i（大多数查询写 items i）。
IN_VOLUME_WHERE = in_volume_where("i")

# 待忠实度抽检的**唯一** FROM + WHERE（三处共用）。
#
# 2026-12-08：此前 scripts/faithfulness_check.py 的 pending_count/pick 用
# `join transcripts t ... t.chars > 0`，只有画面文字的纯图文摘要永远选不到；
# 守护 pipeline_daemon.count_pending_faith 又自己抄了一份旧口径，两边分叉
# （实测脚本 109 条 / 守护 0 条）。同一条判据抄三份，必然第三次漂移。
#
# 条件是「口播有效 **或** 画面文字 ≥20 字」——与卷层 core.evidence
# .has_verifiable_body 同一套门槛；asset/excluded 不进卷，抽检无意义。
FAITH_PENDING_FROM = """
    from summaries s
    join items i on i.uid = s.uid
    left join transcripts t
           on t.uid = s.uid and t.status = 'ok' and t.chars > 0
"""
FAITH_PENDING_WHERE = f"""
    s.status = 'ok' and (s.faith_status = '' or s.faith_status is null)
    and {IN_VOLUME_WHERE}
    and (coalesce(t.chars, 0) > 0
         or length(coalesce(i.ocr_text, '')) >= 20)
"""

# ---------------------------------------------------------------- 忠实度状态词
#
# 【R262，2026-12-18 用户拍板】faith_status 的第三个取值：**证据不足**。
#
# 为什么要第三个值：原先只有 ok / suspect 两分，但「摘要可能有编造」与
# 「根本没有可核验的正文」是**性质完全不同**的两件事：
#   suspect     = 摘要写了原文没有的话（内容层出错）→ 值得人判断
#   insufficient = 正文本身就没内容可核（证据层缺失）→ 人看了也判不了
#
# 实测（2026-12-18 生产库）：全库 suspect 205 条里 **203 条**属后者
# （note 均为「正文无可核验内容…」，进卷的 6 条**全部**属此类），
# 真正编造只有 2 条且都在 excluded/drop。两者混在一个状态里，
# 结果是人工队列 6 条里 6 条都是「假待办」——用户点开也看不出该干什么。
#
# 新值语义：
#   - **不进人工复核队列**（REVIEW_PENDING 只认 'suspect'）→ 告警不刷屏
#   - **不等于放行**：faith_note 保留证据不足的完整判定文字与指纹，
#     证据后来到货时由 core.faith_freshness 重新判定（见 INSUFFICIENT
#     必须被证据新鲜度扫描覆盖，否则这个机制会失效）
#   - **不改变四态与摘要正文**：只是忠实度结论的第三种表达
FAITH_STATUS_OK = "ok"
FAITH_STATUS_SUSPECT = "suspect"
FAITH_STATUS_INSUFFICIENT = "insufficient"

# 三个合法取值的全集（自检守卫与迁移脚本共用，避免各写一份字面量）。
FAITH_STATUSES = (
    FAITH_STATUS_OK,
    FAITH_STATUS_SUSPECT,
    FAITH_STATUS_INSUFFICIENT,
)

# 复核队列的**唯一** JOIN 口径（控制台 / 首页快照 / 云端上报共用）。
#
# 2026-12-12 统一：此前控制台按 `keep_status != 'drop'` 取数，首页快照按
# `in_volume_where()` 取数。A17 之后 keep_status 只是采集期残留（实测全库
# 1020 条 core/keep 条目 keep_status='drop'），两套口径实测 24 vs 13——用户
# 把队列里的条目全点完，首页仍显示 24，永远清不到 0。
#
# 只认「进卷」：core/keep、review/hold 两类用户都读得到；asset 不进主卷
# （与 FAITH_PENDING 同理，质检/复核盯素材只会产生做不完的假待办）；
# excluded 与 gone 由 in_volume_where 一并排除。
#
# 【2026-12-18 用户拍板】口径收窄为**只认摘要忠实度疑点**。
# 原口径把转录幻觉标记（transcripts.halluc_status='suspect'）也算进人工
# 队列，但两者性质完全不同：
#   摘要 suspect = 摘要可能编造（内容层面出错，值得人判断）
#   转录 suspect = 某段转录可能不可信（技术层面有瑕疵，多数情况正文其余
#                    部分完全正常，用户也看不出该干什么）
# 实测队列 65 条里 24 条属后者（幻觉句 16 + 单段产出少 8），其中 13 条
# 幻觉短语占比 <2%、8 条在转录末尾，摘要本身毫无问题——用户点完还是不知道
# 要干什么。转录质量另立一栏（TRANSCRIPT_QUALITY_JOINED_WHERE），
# 对应 NVIDIA NeMo Curator 的 skip_me 语义：质量标记独立于内容门禁。
#
# 依赖别名：i（items）、s（summaries，status='ok'）。
REVIEW_PENDING_JOINED_WHERE = f"""
    {in_volume_where("i")}
    and s.faith_status = 'suspect'
"""

# 【R262，2026-12-18】证据不足栏的**唯一** JOIN 口径（独立展示用）。
# 与人工复核队列严格分离：进卷 + faith_status='insufficient'。
# 这不是待办，是「这条摘要无法核验」的**留痕**——不占首页待办计数，
# 但用户想查「哪些条目的摘要没证据支撑」时要有地方看。
# 依赖别名：i（items）、s（summaries，status='ok'）。
INSUFFICIENT_JOINED_WHERE = f"""
    {in_volume_where("i")}
    and s.faith_status = 'insufficient'
"""

# 转录质量提示栏的**唯一** JOIN 口径（控制台「转录质量」页签用）。
# 与人工复核队列严格分离：进卷 + 转录被标 suspect。
# 不参与首页「待办」计数，也不投 ima——它不是待办，是质量留痕。
# 依赖别名：i（items）、t（transcripts，status='ok'）。
TRANSCRIPT_QUALITY_JOINED_WHERE = f"""
    {in_volume_where("i")}
    and t.halluc_status = 'suspect'
"""


# 人工复核「通过」的落库标记（唯一来源）。
#
# 写入方只有一个：apply_review_decisions.apply_local(keep) —— 摘要写
# summaries.faith_note、转录写 transcripts.halluc_note。历史数据里存在
# 「用户复核通过」的长写法，它本身包含「复核通过」，因此一个标记即可覆盖两种；
# 不要再为长写法单开一条常量（两处表述必然漂移）。
#
# 为什么必须有它：机器复扫（rescan_hallucination / 新增黑名单句）会把
# clean 判回 suspect。若不复扫前查这个标记，用户点完「通过」的条目会在下次
# 复扫时重新进队列——「完成一条后续不再提醒」就不成立。
# 实测 2026-12-12：232 条人工通过里 28 条会被现码规则重判 suspect，
# 而旧实现只认「用户复核通过」，这 28 条全在保护之外。
HUMAN_APPROVE_MARK = "复核通过"

# 人工确认「转录没问题、这条我留着」时写进 transcripts.halluc_note 的固定备注
# （R244，2026-12-18）。必须含 HUMAN_APPROVE_MARK——机器复扫靠它识别人工终审，
# 不会把人工结论重判回 suspect。放在这里而不是散在脚本里，是为了让
# 「人工通过」这件事只有一处表述（口径单一来源）。
HUMAN_TRANSCRIPT_OK_NOTE = "复核通过（转录质量）：用户确认保留"


def is_human_approved(*notes: str | None) -> bool:
    """任一备注含人工通过标记，即视为人工终审通过。"""
    return any(HUMAN_APPROVE_MARK in (n or "") for n in notes)


# 非 ASR 文本（B站字幕 / 公众号正文 / 通用文章）入库时有意跳过幻觉检测
# 的留痕标记（B19，2026-12-23）。四处采集入口统一写此短语：
# bilibili_import.py:553 / ingest_generic.py:308 /
# enrich_retry.py:212 / refresh_wxfav_bodies.py:105。
# detect_text() 只按 platform 跳过文档平台，不认 halluc_note；因此历史
# --rescan-clean 直接重审 clean 时会把这 20 条歌词/真实重复误升级 suspect
# → 触发隔离建卷。此处提供单一口径，供重审入口复用。
NON_ASR_SKIP_MARK = "跳过幻觉检测"


def is_non_asr_skipped(*notes: str | None) -> bool:
    """任一备注含非 ASR 跳过标记，即视为入库时有意不做 ASR 幻觉检测。"""
    return any(NON_ASR_SKIP_MARK in (n or "") for n in notes)


# 机器规则降级的留痕标记（R248，2026-12-18 用户拍板方向2）。
# 与「人工通过」严格区分：这是「整条口播只有 ASR 求三连模板句、
# 无实际口播内容」这一形态的规则性降级，不是人工终审。
# 【R251 定档】R249 规则永久化后，Q116/Q230 已改按「整条幻觉句分布」
# 核对，不再依赖本标记。保留本常量仅为解读 36 条存量 note 里的历史标记
# （及一次性脚本 downgrade_mingjing_boilerplate.py 的历史引用），只读留痕，
# 不得用于新写入或新守卫判据。不要复用 HUMAN_APPROVE_MARK——那会把机器
# 降级伪装成人工结论。
MINGJING_DOWNGRADE_MARK = "R248 规则降级"

_REWRITE_WHERE = (
    "s.needs_rewrite = 1 "
    "and coalesce(s.rewrite_attempts, 0) < ? "
    "and t.status = 'ok' and t.chars > 0 "
    # 【A17 切生产，2026-12-07】改成「进不进卷」口径，与 build_kb / 忠实度重判池
    # 统一。原来用「keep_status 非 drop」：A17 之后 drop 条目会进 30 弃权卷，
    # 用户看得到、摘要错了就该重写，旧口径却把它们全排除（自检 G14 实测
    # 可认领 1 条、实际认领 0 条，重写池恒空）。
    "and " + in_volume_where("i")
)


def claim_rewrites(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """取出待重写的条目（needs_rewrite=1 且没超次数）。

    返回的条目会被 summarize_batch 用**纠错后正文**重写。
    不进卷的条目（asset/excluded）不重写——用户看不到，重写只是白烧 GPU；
    进卷的（含 30 弃权卷）都要重写，因为用户会在 ima 里读到错摘要。
    """
    rows = conn.execute(
        "select s.uid, s.native_id, s.summary, s.rewrite_attempts "
        "from summaries s "
        "join transcripts t on t.uid = s.uid "
        "join items i on i.uid = s.uid "
        f"where {_REWRITE_WHERE} "
        "order by coalesce(s.rewrite_attempts, 0), s.uid limit ?",
        (MAX_REWRITE, max(1, int(limit))),
    ).fetchall()
    return [dict(r) for r in rows]


def count_rewrites(conn: sqlite3.Connection) -> int:
    """待重写候选数（口径与 claim_rewrites 完全一致）。

    守护用这个数决定「要不要跑摘要环节」：只看「从未摘要」的条目时，
    已有 ok 摘要但被判 suspect 的重写候选永远不会被触发（Q70 闭环断在触发器）。
    """
    row = conn.execute(
        "select count(*) from summaries s "
        "join transcripts t on t.uid = s.uid "
        "join items i on i.uid = s.uid "
        f"where {_REWRITE_WHERE}",
        (MAX_REWRITE,),
    ).fetchone()
    return int(row[0] if row else 0)


def bump_rewrite_attempts(conn: sqlite3.Connection, uid: str) -> int:
    """记一次重写尝试。返回重写后的次数。"""
    conn.execute(
        "update summaries set rewrite_attempts = coalesce(rewrite_attempts,0)+1 "
        "where uid=?", (uid,))
    conn.commit()
    row = conn.execute(
        "select rewrite_attempts from summaries where uid=?", (uid,)).fetchone()
    return int(row[0] if row else 0)


def count_summary_pending(conn: sqlite3.Connection) -> int:
    """待摘要条数（唯一口径）。

    R25：这个口径原来在四个地方各写一份（守护 / 看护 / summarize_batch /
    summary_stats），每次少排除一个终态就多一批「永远清不掉的待办」。
    现在只有这一份，其它位置一律调它。

    排除的三类终态，每一类都是踩过的坑：
    - ``no_body``：人工判定正文不可用（只留目录条目），重摘只会产出垃圾；
    - ``failed/gave_up`` 且 attempts 到顶：模型侧放弃，转人工；
    - ``keep_status='drop'``：不进知识库，摘要没有意义。
    """
    return int(conn.execute(
        "select count(*) from items i"
        " left join transcripts t on t.uid = i.uid and t.status = 'ok'"
        f" where {SUMMARY_PENDING_WHERE}",
        (SUMMARY_MAX_ATTEMPTS,),
    ).fetchone()[0])


def invalidate_stale_no_body_summary(conn: sqlite3.Connection, uid: str) -> bool:
    """证据到货后，清掉旧 no_body 摘要行让条目重回摘要队列（Q146，2026-12-11）。

    与 `count_summary_pending` 的注释不矛盾：那里排除 no_body 是因为
    「当时没证据，重摘只会产出垃圾」——**前提是证据没变**。当 OCR/转录
    后到使其重新满足 SUMMARY_PENDING_WHERE 的证据门槛时，no_body 前提是
    假的，留着终态就是可恢复的内容损失（实测 13 条：有转录 ok + OCR
    113~1247 字，却因 no_body 永久排除重摘）。

    只删 no_body 行（空壳或基于标题的陈旧文本，无人工结论价值）；
    ok / failed / gave_up 一律不动——那些是人工或模型的真实产物。
    返回是否删了行，供调用方记事件。
    """
    cur = conn.execute(
        "delete from summaries where uid=? and status='no_body'", (uid,))
    return cur.rowcount > 0


def summary_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    done = conn.execute("select count(*) as c from summaries where status='ok'").fetchone()["c"]
    failed = conn.execute("select count(*) as c from summaries where status='failed'").fetchone()["c"]
    # R25：原来这里另写了一份「没有 ok 摘要」的 SQL，既不排除 drop，
    # 也不排除 no_body/gave_up —— 守护判 0、这里报 8，控制台永远显示
    # 「待摘要 8 条」却没有任何进程会去处理它。统一走 count_summary_pending。
    pending = count_summary_pending(conn)
    return {"summarized": done, "failed": failed, "pending": pending}


def save_summary_chunk(
    conn: sqlite3.Connection,
    *,
    uid: str,
    idx: int,
    source_len: int,
    summary: str,
    points: list[str],
    tags: list[str],
    tools: list[dict] | str,
    questions: list[str] | None = None,
    concepts: list[dict] | None = None,
    model: str,
) -> None:
    """存单段摘要结果。段结果落库后，改合并规则只需重跑合并那一步。"""
    if not isinstance(tools, str):
        tools = json.dumps(tools, ensure_ascii=False)
    conn.execute(
        """
        insert into summary_chunks (uid, idx, source_len, summary, points, tags, tools,
                                    questions, concepts, model, created_at)
        values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        on conflict(uid, idx) do update set
            source_len=excluded.source_len, summary=excluded.summary,
            points=excluded.points, tags=excluded.tags, tools=excluded.tools,
            questions=excluded.questions, concepts=excluded.concepts,
            model=excluded.model, created_at=excluded.created_at
        """,
        (uid, idx, source_len, summary,
         "|".join(points), "|".join(tags), tools,
         "|".join(questions or []), json.dumps(concepts or [], ensure_ascii=False),
         model, utc_now()),
    )


def load_summary_chunks(conn: sqlite3.Connection, uid: str) -> list[dict]:
    rows = conn.execute(
        "select * from summary_chunks where uid = ? order by idx", (uid,)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["points"] = [p for p in (item["points"] or "").split("|") if p]
        item["tags"] = [t for t in (item["tags"] or "").split("|") if t]
        try:
            item["tools"] = json.loads(item["tools"]) if item["tools"] else []
        except ValueError:
            item["tools"] = []
        out.append(item)
    return out


def halluc_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """幻觉检测结果统计：clean / suspect / 未检。"""
    counts = {"clean": 0, "suspect": 0, "unchecked": 0}
    for row in conn.execute(
        "select halluc_status, count(*) as c from transcripts where status='ok' group by halluc_status"
    ):
        key = (row["halluc_status"] or "unchecked")
        counts[key if key in counts else "unchecked"] += row["c"]
    return counts


def _tool_key(name: str) -> str:
    """归并同一个工具的不同写法：Synthesizer V / synthesizer v studio。"""
    return "".join(ch for ch in name.lower() if ch.isalnum())


# 平台不是工具：聊「用小红书找灵感」时模型爱把它收进来，但它不是能打开来用的东西。
PLATFORM_NAMES = {
    "抖音", "快手", "微信", "公众号", "小红书", "b站", "哔哩哔哩", "微博", "知乎",
    "淘宝", "京东", "拼多多", "闲鱼", "youtube", "tiktok", "instagram", "twitter",
}


def tool_index(conn: sqlite3.Connection, limit: int = 80) -> list[dict[str, Any]]:
    """跨条目聚合「哪些工具被反复提到」。数据源是 summaries.tools，派生结果不落库。"""
    rows = conn.execute(
        """
        select s.tools, i.bucket, i.title, i.native_id
        from summaries s join items i on i.uid = s.uid
        where s.status = 'ok' and s.tools != '' and s.tools != '[]'
        """
    ).fetchall()

    merged: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            tools = json.loads(row["tools"])
        except ValueError:
            continue
        if not isinstance(tools, list):
            continue
        seen: set[str] = set()
        for tool in tools:
            if isinstance(tool, str):
                name, use = tool.strip(), ""
            elif isinstance(tool, dict):
                name = str(tool.get("name") or "").strip()
                use = str(tool.get("use") or "").strip()
            else:
                continue
            if not name:
                continue
            key = _tool_key(name)
            if not key or key in seen:  # 同一条里重复提不重复计数
                continue
            if name.lower().replace(" ", "") in PLATFORM_NAMES:
                continue
            seen.add(key)
            entry = merged.setdefault(
                key, {"name": name, "count": 0, "buckets": {}, "uses": [], "samples": []}
            )
            entry["count"] += 1
            entry["buckets"][row["bucket"]] = entry["buckets"].get(row["bucket"], 0) + 1
            if use and use not in entry["uses"] and len(entry["uses"]) < 3:
                entry["uses"].append(use)
            if len(entry["samples"]) < 3:
                entry["samples"].append({"title": row["title"], "native_id": row["native_id"]})

    result = sorted(merged.values(), key=lambda e: (-e["count"], e["name"]))
    return result[:limit]
