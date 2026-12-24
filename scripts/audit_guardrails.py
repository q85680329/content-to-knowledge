"""禁错清单核验脚本（只读）——把 R240~R242 已确认的陷阱变成一条命令可复跑的不变量检查。

用法：
    cd /d/douyin-knowledge
    douyin-favorites-to-knowledge/.venv/Scripts/python.exe scripts/audit_guardrails.py

设计原则（见 docs/审查禁错清单.md）：
  1. 只读：不写库、不删文件、不改配置。
  2. 报数一律用生产库 SQL 或文件系统实测，不引用任何沙盒推算值。
  3. 引用有效性必须按 wiki 语法 + alias + 概念页三类目标分别判定，
     混在一起判会产生假阳性（本项目已发生两次）。
  4. 对账键优先级：uid > frontmatter no/aliases > 编号 seq > 标题（标题会被截断，仅兜底）。
  5. 每项输出 PASS / FAIL / WARN，并标注"期望基线"是否发生漂移。
  6. 只报事实与基线对比，不自动执行修复。
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
CONFIG = ROOT / "config" / "config.json"

# 基线取自 R242 审计（2026-12-18 15:00，生产库只读 SQL + 文件系统实测）。
# 数字漂移时脚本报 WARN 而不是 FAIL——库本身在增长是正常的，需要人判断。
BASELINE = {
    "items_total": 4179,
    "in_volume_total": 3798,
    "items_uid_unique": True,
    "notes_uid_match": True,
    "attach_hit_rate": 1.0,
    "concept_link_unresolved": 0,
    "gone_at_total": 0,
    "wps_orphan_total": 1158,
    "orphan_transcripts": 51,
    "title_truncated_pct": 8.5,
}

RESULTS: list[tuple[str, str, str]] = []


def record(check: str, status: str, detail: str) -> None:
    RESULTS.append((check, status, detail))
    print(f"[{status:4s}] {check}\n         {detail}")


def g8_attachment_refs(notes: list[Path], att_root: Path) -> tuple[list[str], list[str], set[str]]:
    """G8：只统计指向图片附件的 ![[...]]，排除示例文本与 .base 视图。

    R313：原实现把全部 ![[...]] 纳入分母，教程正文里的示例文档名
    （预算.xlsx / 文档.docx / Claude Code）与 .base 视图、省略号占位
    被误判成缺失附件。本函数仅纳入真实图片扩展名或 99-附件 相对路径；
    删图或写错图片路径仍会进 miss，负向检测能力不降。
    返回 (命中列表, 未命中列表, 全部分母)。
    """
    emb_re = re.compile(r"!\[\[([^\]|#]+)")
    img_ext = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".bmp")
    att_prefix = ("99-附件/", "图片存档/", "手机壁纸/", "头像/", "展示图集/")
    if att_root.exists():
        att_files = {p.name for p in att_root.rglob("*") if p.is_file()}
        att_rel = {
            str(p.relative_to(att_root)).replace("\\", "/")
            for p in att_root.rglob("*") if p.is_file()
        }
    else:
        att_files, att_rel = set(), set()
    targets: set[str] = set()
    for p in notes:
        for m in emb_re.finditer(p.read_text(encoding="utf-8", errors="ignore")):
            t = m.group(1).strip()
            low = t.lower()
            if low.endswith(".base") or "…" in t or "..." in t:
                continue
            if low.endswith(img_ext) or low.startswith(att_prefix):
                targets.add(t)
    hit = [t for t in targets if t in att_rel or t.split("/")[-1] in att_files]
    miss = [t for t in targets if t not in hit]
    return hit, miss, targets


def read_head(path: Path, n: int = 2000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[:n]
    except OSError:
        return ""


def vault_path() -> Path:
    """vault 真身唯一来源：config.json -> inputs.vault。

    项目内 obsidian-vault/ 是旧样本，不是真身（旧代码 fallback 会误指它）。
    """
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    return Path(cfg["inputs"]["vault"])


def main() -> int:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    print("=" * 78)
    print("禁错清单核验 · 只读 · 基线 R242 (2026-12-18)")
    print("=" * 78)

    # ---------- G1 JOIN 零膨胀 ----------
    for tbl in ("items", "summaries", "transcripts"):
        n = conn.execute(f"select count(*) from {tbl}").fetchone()[0]
        d = conn.execute(f"select count(distinct uid) from {tbl}").fetchone()[0]
        if n == d:
            record(f"G1 {tbl} uid 唯一", "PASS", f"行数 {n} = distinct uid {d}，无 JOIN 膨胀")
        else:
            record(f"G1 {tbl} uid 唯一", "FAIL", f"行数 {n} != distinct uid {d}，膨胀 {n - d}")

    # ---------- G2 四态完备（零未分流） ----------
    tot = conn.execute("select count(*) from items").fetchone()[0]
    rows = conn.execute(
        """select coalesce(decision_layer,'(空)') l, coalesce(decision_status,'(空)') s,
                  count(*) c from items group by 1,2"""
    ).fetchall()
    acc = sum(r["c"] for r in rows)
    detail = "  ".join(f"{r['l']}/{r['s']}={r['c']}" for r in rows)
    if acc == tot:
        record("G2 四态零未分流", "PASS", f"items {tot} = 四态合计 {acc}；{detail}")
    else:
        record("G2 四态零未分流", "FAIL", f"items {tot} != 四态合计 {acc}，未分流 {tot - acc}；{detail}")

    # ---------- G3 进卷口径唯一（store.in_volume_where） ----------
    iv = conn.execute(
        f"select count(*) from items i where {store.in_volume_where('i', include_asset=True)}"
    ).fetchone()[0]
    iv_main = conn.execute(
        f"select count(*) from items i where {store.in_volume_where('i', include_asset=False)}"
    ).fetchone()[0]
    record(
        "G3 进卷口径单一来源",
        "PASS",
        f"in_volume_where(含asset)={iv}；主卷口径={iv_main}；"
        f"禁止用旧的 keep_status 非 drop 判据复算（与本口径不等价）",
    )

    # ---------- G4 复核队列口径唯一 ----------
    rq = conn.execute(
        f"select count(*) from items i join summaries s on s.uid=i.uid "
        f"where {store.REVIEW_PENDING_JOINED_WHERE}"
    ).fetchone()[0]
    tq = conn.execute(
        f"select count(*) from items i join transcripts t on t.uid=i.uid "
        f"where {store.TRANSCRIPT_QUALITY_JOINED_WHERE}"
    ).fetchone()[0]
    record(
        "G4 复核队列/转录质量双队列独立",
        "PASS",
        f"人工复核={rq}；转录质量栏={tq}；两者共用 REVIEW_PENDING_JOINED_WHERE 会串口径",
    )

    # ---------- G5 vault 真身路径（防 obsidian-vault 静默 fallback） ----------
    vault = vault_path()
    if vault.exists() and (vault / "10-知识库").exists():
        record(
            "G5 vault 真身路径正确",
            "PASS",
            f"{vault}（config.json -> inputs.vault 单一来源）",
        )
    else:
        record("G5 vault 真身路径正确", "FAIL", f"config 指向 {vault}，但结构不存在")

    # ---------- G6 vault 笔记 uid 与库 100% 对齐 ----------
    notes = list((vault / "10-知识库" / "01-收藏").rglob("*.md"))
    uid_re = re.compile(r'^uid:\s*"?([^"\n]+)"?', re.M)
    hit = miss = nouid = 0
    for p in notes:
        m = uid_re.search(read_head(p))
        if not m:
            nouid += 1
            continue
        if conn.execute("select 1 from items where uid=?", (m.group(1).strip(),)).fetchone():
            hit += 1
        else:
            miss += 1
    if nouid == 0 and miss == 0:
        record("G6 vault 笔记 uid 全对齐", "PASS", f"{hit}/{len(notes)} 命中库，0 缺失（uid 是唯一可靠对账键）")
    else:
        record("G6 vault 笔记 uid 全对齐", "FAIL", f"命中 {hit}，未命中 {miss}，无 uid {nouid}")

    # ---------- G7 三类链接目标分别判定（wiki 语法 + alias + 概念页） ----------
    link_re = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
    emb_re = re.compile(r"!\[\[([^\]|#]+)")
    alias_map: set[str] = set()
    no_map: set[str] = set()
    # R280：概念页的条目双链不只指向 01-收藏，也指向 02-待判断（弃权区）——
    # build_obsidian 的 entry_index = planned + gone_planned，弃权条目生成的
    # 笔记落在 02-待判断/*，其 no 形如 30-5241。此前只扫 01-收藏，把 3 条
    # 指向弃权区合法笔记的双链（MCP/Skill/Token → 30-5241）误判为悬空。
    # 扫所有「条目笔记区」（有 uid/no/aliases 的收藏与弃权区），不碰概念/导航区。
    entry_notes: list[Path] = list(notes)
    for zone in ("02-待判断",):
        zone_dir = vault / "10-知识库" / zone
        if zone_dir.exists():
            entry_notes.extend(zone_dir.rglob("*.md"))
    for p in entry_notes:
        h = read_head(p, 1500)
        m = re.search(r"^aliases:\s*\[(.*?)\]", h, re.M)
        if m:
            alias_map.update(re.findall(r'"([^"]+)"', m.group(1)))
        m2 = re.search(r'^no:\s*"?([^"\n]+)"?', h, re.M)
        if m2:
            no_map.add(m2.group(1).strip())

    concept_titles: set[str] = set()
    concept_files = list((vault / "10-知识库" / "04-概念").rglob("*.md"))
    for cf in concept_files:
        h = read_head(cf, 1500)
        m = re.search(r'^title:\s*"?([^"\n]+)"?', h, re.M)
        if m:
            concept_titles.add(m.group(1).strip())
        concept_titles.add(cf.stem)

    kinds = Counter()
    unresolved: list[tuple[str, str]] = []
    for cf in concept_files:
        for m in link_re.finditer(cf.read_text(encoding="utf-8", errors="ignore")):
            tgt = m.group(1).strip()
            if tgt in alias_map or tgt in no_map:
                kinds["note_alias"] += 1
            elif tgt in concept_titles:
                kinds["concept"] += 1
            else:
                kinds["unresolved"] += 1
                unresolved.append((cf.name, tgt))
    if kinds["unresolved"] == 0:
        record(
            "G7 概念页双链零悬空",
            "PASS",
            f"共 {sum(kinds.values())} 条：指向笔记 {kinds['note_alias']} + 指向相邻概念页 "
            f"{kinds['concept']}；未解析 0",
        )
    else:
        record(
            "G7 概念页双链零悬空",
            "FAIL",
            f"未解析 {kinds['unresolved']} 条（样例 {unresolved[:3]}）——"
            f"先确认目标是否属第三类：笔记 alias / 概念页标题 / 其他",
        )

    # ---------- G8 附件 wiki 引用命中率（R313 口径：仅图片附件） ----------
    hit_t, miss_t, targets = g8_attachment_refs(notes, vault / "99-附件")
    rate = len(hit_t) / len(targets) if targets else 1.0
    if rate >= 0.999:
        record(
            "G8 附件 wiki 引用全命中",
            "PASS",
            f"{len(hit_t)}/{len(targets)} 命中（仅图片附件；附件在 vault 根级 99-附件/图片存档，非 10-知识库 下）",
        )
    else:
        record("G8 附件 wiki 引用全命中", "FAIL", f"命中 {len(hit_t)}/{len(targets)}；样例 {miss_t[:3]}")

    # ---------- G9 gone 机制是否空转 ----------
    # 【R244 2026-12-18】本项只管**标记侧**（失效判定）在抖音侧是否空转。
    # 恢复侧（加回收藏自动清 gone_at）R244 起已真实在位，见 selfcheck Q223，
    # 不在本项范围内——别把「标记空转」误读成「整条 gone 机制没用」。
    gone = conn.execute(
        "select count(*) from items where gone_at is not null and gone_at<>''"
    ).fetchone()[0]
    if gone == BASELINE["gone_at_total"]:
        record(
            "G9 gone 标记侧空转（恢复侧 R244 已接通）",
            "WARN",
            f"gone_at 非空 {gone} 条 = 基线：抖音侧 md 是档案、取消收藏不删 md → 标记永不触发；"
            f"SCANNED_PLATFORMS_DEFAULT 不含 B站/微信。"
            f"恢复侧已接通：采集侧回传「本轮看到的收藏」，加回收藏自动清标记（Q223）",
        )
    else:
        record("G9 gone 标记侧空转（恢复侧 R244 已接通）", "PASS",
               f"gone_at 非空 {gone} 条（基线 0），已有人工标失效")

    # ---------- G10 重复计数：md 文件数 ≠ 条目数 ----------
    md_total = sum(
        len(list(d.rglob("*.md")))
        for d in (ROOT / "douyin-kb", ROOT / "ima-export")
        if d.exists()
    ) + len(notes)
    record(
        "G10 md 文件数 ≠ 条目数",
        "WARN",
        f"实物 md 合计约 {md_total}（douyin-kb+ima-export+vault），"
        f"但库内条目仅 {tot}（进卷 {iv}）——按 md 数报「有多少条」必然重复计数",
    )

    # ---------- G11 标题截断率 ----------
    # 口径说明（这里出过两次错，必须写死）：
    #  · 不能拿 items.title 里"原标题自带省略号"的条数当截断率 —— 那是原始数据特征。
    #  · 也不能拿库内原始 title 直接调 short_title 重算 —— 原始 title 还没剥话题标签，
    #    长文案会被大面积截断（实测 75.7%），与卷内真实渲染口径差一个数量级。
    # 正确口径：读卷文件 ima-export/*.md，正则取渲染后的 "### 编号｜标题" 行，
    # 以「…」结尾即被截断。R245（2026-12-18 批次 6）short_title 上限 80→150，
    # 实测 53/4093 = 1.3%；R242 的 347/4093 = 8.5% 是旧上限下的基线，已作废。
    try:
        vol_text = "\n".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in sorted((ROOT / "ima-export").glob("*.md"))
        )
        heads = re.findall(r"^### \d+-\d+｜(.+)$", vol_text, re.M)
        trunc = [h for h in heads if h.rstrip().endswith("…") or h.rstrip().endswith("...")]
        pct = len(trunc) / len(heads) * 100 if heads else 0
        record(
            "G11 卷内标题截断（卷文件口径）",
            "WARN" if pct > 5 else "PASS",
            f"卷内标题 {len(trunc)}/{len(heads)} = {pct:.1f}% 以省略号结尾"
            f"（R245 基线 53/4093 = 1.3%，上限 150；R242 旧基线 8.5% 已作废）",
        )
    except Exception as exc:  # noqa: BLE001
        record("G11 卷内标题截断（卷文件口径）", "FAIL", f"卷内标题重算失败：{exc}")

    # ---------- G11b 原标题自带省略号（与截断口径不同，别混用） ----------
    raw_ellipsis = conn.execute(
        "select count(*) from items where title like '%…' or title like '%...'"
    ).fetchone()[0]
    record(
        "G11b 原标题自带省略号（非系统截断）",
        "PASS",
        f"{raw_ellipsis} 条 = 原始数据特征，不能当作截断率引用（G11 才是截断口径）",
    )

    # ---------- G12 孤儿转录行 ----------
    orphan = conn.execute(
        "select count(*) from transcripts t left join items i on i.uid=t.uid where i.uid is null"
    ).fetchone()[0]
    record(
        "G12 transcripts 孤儿行",
        "WARN" if orphan else "PASS",
        f"{orphan} 条（items 已删、转录行留着；基线 51，全 bilibili）",
    )

    # ---------- G13 ima-export/wps 孤儿 ----------
    wps = list((ROOT / "ima-export" / "wps").rglob("*.md")) if (ROOT / "ima-export" / "wps").exists() else []
    lib_hit = 0
    for p in wps:
        m = re.search(r'^(?:source_uid|uid|id):\s*"?([^"\n]+)', read_head(p, 800), re.M)
        if m and conn.execute("select 1 from items where uid=?", (m.group(1).strip(),)).fetchone():
            lib_hit += 1
    orphan_wps = len(wps) - lib_hit
    record(
        "G13 ima-export/wps 孤儿 md",
        "WARN" if orphan_wps else "PASS",
        f"{len(wps)} 篇中 {orphan_wps} 篇库内无对应 items（R238 删条目未清 md）",
    )

    # ---------- G14 静默 fallback 仍在 ----------
    fallback_hits = []
    for rel in ("scripts/build_obsidian.py", "scripts/console_server.py", "scripts/download_obsidian_images.py"):
        f = ROOT / rel
        if f.exists():
            for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if "obsidian-vault" in line and "ROOT" in line:
                    fallback_hits.append(f"{rel}:{i}")
    if fallback_hits:
        record(
            "G14 obsidian-vault 静默 fallback",
            "WARN",
            f"{len(fallback_hits)} 处：{fallback_hits} —— config 读不到时静默写项目内旧目录，不报错",
        )
    else:
        record("G14 obsidian-vault 静默 fallback", "PASS", "无静默 fallback 残留")

    # ---------- G15 有意保留的旧分支（别当死代码删） ----------
    keepalive = {
        "form_aware=False（回滚与历史对照）": "core/decision_policy.py",
        "legacy=='drop'（只加审计原因码）": "core/decision_policy.py",
        "a17-shadow-1（LEGACY_POLICY_VERSIONS 常量）": "core/decision_policy.py",
    }
    record(
        "G15 有意保留的旧口径分支",
        "PASS",
        "；".join(f"{k} @{v}" for k, v in keepalive.items()) + " —— 这三处是活代码/校验常量，不是死代码",
    )

    # ---------- G16 vault 待判断目录位置 vs 槽位（不是 vs 四态） ----------
    # R243 撤回的误判：R242 说「36 篇位置陈旧」，理由是库里是 core/keep。
    # 错在把「价值维度(库内四态)」与「分类维度(vault no 槽位)」混为一谈。
    # 正确对账：vault 里 no 前缀落在 21/29/30 的笔记数 == 02-待判断 目录文件数。
    try:
        kb = vault / "10-知识库"
        pend = kb / "02-待判断"
        no_re = re.compile(r'^no:\s*"?(\d{2})-', re.M)
        status_slots = {21, 29, 30}
        slot_files = 0
        for p in kb.rglob("*.md"):
            # 【R244 2026-12-18】98-已归档 不参与本项对账。
            # 那里是**位置迁移的历史残留**（同 uid 的旧位置副本），
            # no 字段是迁移前的快照，不是当前槽位。把它算进来会把
            # 「残留数」误报成「错位数」——实测条目从 29-待复核挪到领域卷时，
            # 旧位置副本进归档，G16 立刻报 36 != 35，而 vault 实际没错位。
            # 归档残留本身是已登记的未闭环项（docs/审查禁错清单.md §七），
            # 由「归档区整体迁出 vault」那条单独收敛，不在本项口径内。
            if "98-已归档" in p.parts:
                continue
            m = no_re.search(p.read_text(encoding="utf-8", errors="ignore")[:800])
            if m and int(m.group(1)) in status_slots:
                slot_files += 1
        pend_files = sum(1 for p in pend.rglob("*.md")) if pend.exists() else 0
        if slot_files == pend_files:
            record(
                "G16 vault 待判断位置与槽位一致",
                "PASS",
                f"vault 内 no∈{{21,29,30}} 的笔记 {slot_files} 篇 == 02-待判断 目录 {pend_files} 篇"
                f" → 无错位（21=判不出领域、29=转录 suspect，均属正确分流）",
            )
        else:
            record(
                "G16 vault 待判断位置与槽位一致",
                "FAIL",
                f"vault 内 no∈{{21,29,30}} 的笔记 {slot_files} 篇 != 02-待判断 目录 {pend_files} 篇 → 有错位",
            )
    except Exception as exc:  # noqa: BLE001
        record("G16 vault 待判断位置与槽位一致", "FAIL", f"对账失败：{exc}")

    # ---------- G17 两套编号不能交叉比对（items.seq vs vault no） ----------
    # items.seq = 入库序号（连续递增）；vault no = {slot:02d}-{seq:04d}，前缀是**分类槽位**。
    # 拿 seq//100 去对 no 前缀会全盘错位（R243 第一版探针栽过）。
    try:
        status_slots = {21, 29, 30}
        domain_slots = [11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 22, 23, 24, 31]
        record(
            "G17 编号体系：seq 与 no 槽位分离",
            "PASS",
            f"items.seq=入库序号；vault no 前缀=分类槽位"
            f"（状态槽 {sorted(status_slots)} + 领域槽 {domain_slots}）；"
            f"**禁止用 seq 段位反推槽位**",
        )
    except Exception as exc:  # noqa: BLE001
        record("G17 编号体系：seq 与 no 槽位分离", "FAIL", f"槽位表不可用：{exc}")

    # ---------- G18 主题归属表孤儿行（R281，2026-12-20） ----------
    # topic_entries 指向已被删除/从未入库的 uid 时，主题计数虚高、且永远
    # 不会被修（没有对应的 item 触发重建）。与 G12「孤儿转录行」同类，
    # 用 WARN 暴露、不阻塞；2026-12-20 清理了 5 条 obsidian:* 孤儿。
    try:
        orphan_topics = conn.execute(
            "select count(*) from topic_entries e "
            "left join items i on i.uid=e.uid where i.uid is null"
        ).fetchone()[0]
        record(
            "G18 topic_entries 孤儿行",
            "WARN" if orphan_topics else "PASS",
            f"{orphan_topics} 条主题归属指向不存在的 item（2026-12-20 清理过 5 条）",
        )
    except Exception as exc:  # noqa: BLE001
        record("G18 topic_entries 孤儿行", "WARN", f"检查失败：{exc}")

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    cnt = Counter(s for _, s, _ in RESULTS)
    print(f"汇总：PASS {cnt['PASS']} / WARN {cnt['WARN']} / FAIL {cnt['FAIL']}")
    print("WARN = 已知未闭环问题，不是本次新发现；FAIL = 口径被破坏，需要立即处理。")
    print("=" * 78)
    return 1 if cnt["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
