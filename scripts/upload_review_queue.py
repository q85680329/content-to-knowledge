"""把本地 suspect 条目上报到云端复核队列（供手机面板通过/丢弃）。

数据源：catalog.sqlite3 中 faith_status='suspect' 或 halluc_status='suspect' 的条目。
上报内容：标题 / 摘要 / 疑点 / 来源 / 原文片段 / 链接，便于手机上判断。
去重：uid 唯一键；upsert 只更新内容字段，不碰云端的 decision（用户已决定的不动）。
增量：本地记录上次上报的 suspect 指纹集，无变化则跳过（可用 --force 全量重推）。

用法：python scripts/upload_review_queue.py [--force] [--dry-run]
"""

import argparse
import json
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import review_tiers  # noqa: E402  Q69 疑点分级
DB = ROOT / "config" / "state" / "catalog.sqlite3"
STATE = ROOT / "config" / "state" / "review_upload_state.json"
ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"
BATCH = 100


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with (ROOT / "logs" / "review_upload.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


# 复核队列的唯一取数口径：云端上报（fetch_suspects）和本机控制台
# （suspect_page / suspect_detail）共用同一段 SQL 与同一个疑点解析函数。
# 早先控制台另写了一套，一旦某边改了「排除 drop」的规则，两边就会给出
# 不同的待复核数——控制台显示 981、云端队列 1000，人根本没法对账。
_SUSPECT_COLS = ("i.uid, i.title, i.source_url, s.summary, s.faith_status, s.faith_note, "
                 "t.halluc_status, t.halluc_note, t.text, t.polished, "
                 "i.keep_status, t.polish_status")
_SUSPECT_FROM = """
    from items i
    left join summaries s on s.uid=i.uid and s.status='ok'
    left join transcripts t on t.uid=i.uid and t.status='ok'
    where (s.faith_status='suspect' or t.halluc_status='suspect')
      -- 已丢弃的内容不再上报：它不会进知识库，人工复核它没有意义
      and coalesce(i.keep_status, '') != 'drop'
"""
_SOURCE_COND = {
    "all": "1=1",
    "faith": "s.faith_status='suspect'",
    "halluc": "t.halluc_status='suspect'",
}

# ---------------------------------------------------------------- Q69 疑点分档
#
# 分档必须在 SQL 里做（不能只在 Python 里筛），否则分页会错：
# 先分页再筛 → 每页条数不对；先全量拉再分页 → 688 条全进内存。
#
# 档位判据与 core/review_tiers.py 一致（那边是权威定义，这里是它的 SQL 版）：
#   C 必须人看：转录疑似幻觉 / 纠错被拒 / 数字类疑点 / 摘要与原文主题不符
#   B 建议人看：摘要 suspect（其余情况）
#   A 高置信度误判：其余
_TIER_C = (
    "(t.halluc_status = 'suspect'"
    " or t.polish_status = 'rejected'"
    " or (s.faith_note like '%数字%' and s.faith_note like '%漂移%')"
    " or s.faith_note like '%完全未出现%'"
    " or s.faith_note like '%毫无关联%'"
    " or (s.faith_note like '%主题%' and s.faith_note like '%不符%'))"
)
_TIER_B = "(s.faith_status = 'suspect')"

_TIER_COND = {
    "A": f"not {_TIER_C} and not {_TIER_B}",
    "B": f"{_TIER_B} and not {_TIER_C}",
    "C": _TIER_C,
}


def _reasons(row) -> tuple[str, str]:
    """把 faith_note / halluc_note 解析成一句人话 + 来源标记。"""
    reasons, sources = [], []
    if row["faith_status"] == "suspect":
        reasons.append((row["faith_note"] or "摘要忠实度抽检不合格").strip())
        sources.append("faith")
    if row["halluc_status"] == "suspect":
        halluc_note = row["halluc_note"] or ""
        try:
            h = json.loads(halluc_note)
            flags = h.get("flags") or []
            if flags:
                reasons.append("；".join(str(f)[:120] for f in flags[:4]))
            else:
                reasons.append("转录疑似幻觉/数字漂移")
        except (json.JSONDecodeError, TypeError):
            reasons.append(halluc_note[:200] or "转录疑似幻觉/数字漂移")
        sources.append("halluc")
    return " | ".join(reasons)[:2000], "+".join(sources)


def _shape(row, *, with_text: bool) -> dict:
    reason, source = _reasons(row)
    # Q69：疑点分三档。控制台首页默认只显示 C 档（必须人看），
    # A 档（高置信度误判）可批量放行，B 档快速扫一眼。
    tier, tier_reason = review_tiers.classify_tier(
        faith_status=row["faith_status"] or "",
        faith_note=row["faith_note"] or "",
        halluc_status=row["halluc_status"] or "",
        halluc_note=row["halluc_note"] or "",
        polish_status=row["polish_status"] or "",
        keep_status=row["keep_status"] or "",
    )
    out = {
        "uid": row["uid"],
        "title": (row["title"] or "")[:200],
        "summary": (row["summary"] or "")[:4000 if with_text else 240],
        "reason": reason,
        "source": source,
        "tier": tier,
        "tier_reason": tier_reason,
        "note": "",
        "url": (row["source_url"] or "")[:500],
        # 正文字数给列表页做「值不值得点开」的参考，不必传正文
        "chars": len(row["text"] or ""),
    }
    if with_text:
        # 原文与纠错后文本都给全文：判断数字漂移必须两边对照，只给片段会
        # 导致「显示不全」而无法裁决。6000 字是手机一屏能读完的上限。
        out["raw_text"] = (row["text"] or "")[:6000]
        out["polished_text"] = (row["polished"] or "")[:6000]
    return out


def fetch_suspects() -> list[dict]:
    """全量 + 全文，只给云端上报用（一次性 push，不是每次面板轮询）。"""
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"select {_SUSPECT_COLS} {_SUSPECT_FROM} order by i.uid"
        ).fetchall()
    finally:
        conn.close()
    return [_shape(r, with_text=True) for r in rows]


def suspect_page(limit: int = 20, offset: int = 0, source: str = "all",
                 tier: str = "") -> dict:
    """控制台复核列表：只回元信息，正文点开再取。

    981 条 suspect 全量带正文时单次响应 4.9MB，页面要一次性渲染 981 张
    卡片、每 60 秒重传一遍——这是「一开复核页就卡」的真正原因，不是前端
    不会优化。分页后单页 20 条约 40KB。

    **tier 参数（Q69）**：按疑点档位筛选。'C' = 必须人看（首页默认），
    'B' = 建议人看，'A' = 高置信度误判（可批量放行）。
    分档在 SQL 里做——先分页再筛会让每页条数不对，先全量拉再分页会让
    688 条全进内存。
    """
    if source not in _SOURCE_COND:
        source = "all"
    tier = (tier or "").strip().upper()
    if tier and tier not in _TIER_COND:
        tier = ""
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        cond = _SOURCE_COND[source]
        if tier:
            cond = f"({cond}) and {_TIER_COND[tier]}"
        total = int(conn.execute(
            f"select count(*) {_SUSPECT_FROM} and {cond}"
        ).fetchone()[0])
        rows = conn.execute(
            f"select {_SUSPECT_COLS} {_SUSPECT_FROM} and {cond} "
            "order by i.uid limit ? offset ?",
            (limit, offset),
        ).fetchall()
        # 三个口径一次算完：切换筛选不用再发请求
        both = conn.execute(
            "select sum(case when s.faith_status='suspect' then 1 else 0 end), "
            "       sum(case when t.halluc_status='suspect' then 1 else 0 end), "
            f"       count(*) {_SUSPECT_FROM}"
        ).fetchone()
        # Q69：三档数量（前端做筛选标签用）
        tier_counts = {}
        for t_name, t_cond in _TIER_COND.items():
            tier_counts[t_name] = int(conn.execute(
                f"select count(*) {_SUSPECT_FROM} and {_SOURCE_COND[source]} "
                f"and {t_cond}"
            ).fetchone()[0])
    finally:
        conn.close()
    return {
        "rows": [_shape(r, with_text=False) for r in rows],
        "total": total,
        "offset": offset,
        "limit": limit,
        "source": source,
        "tier": tier,
        "tier_counts": tier_counts,
        "counts": {
            "all": int(both[2] or 0),
            "faith": int(both[0] or 0),
            "halluc": int(both[1] or 0),
        },
    }


def suspect_detail(uid: str) -> dict | None:
    """单条全文：摘要、原文、纠错后文本，用于左右对照。"""
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            f"select {_SUSPECT_COLS} {_SUSPECT_FROM} and i.uid=? limit 1", (uid,)
        ).fetchone()
    finally:
        conn.close()
    return _shape(row, with_text=True) if row else None


def _existing_uids(uids: list[str]) -> set[str]:
    """查哪些 uid 已经在云端队列里。"""
    found: set[str] = set()
    for i in range(0, len(uids), 50):
        chunk = uids[i:i + 50]
        filt = ",".join(f"eq.{urllib.parse.quote(u, safe='')}" for u in chunk)
        url = (f"{ENDPOINT}/.cloud/database/rest/review_queue"
               f"?uid=in.({filt})&select=uid&limit=200")
        try:
            req = urllib.request.Request(url, headers={"x-wb-webapp-access-key": KEY})
            with urllib.request.urlopen(req, timeout=60) as resp:
                rows = json.loads(resp.read().decode("utf-8")) or []
            found.update(r.get("uid") for r in rows if r.get("uid"))
        except Exception:
            # 查不到就当全部不存在，走 INSERT（可能部分失败）
            continue
    return found


def _patch_one(row: dict) -> bool:
    uid = row["uid"]
    payload = {k: v for k, v in row.items() if k not in ("decision", "decided_at")}
    req = urllib.request.Request(
        f"{ENDPOINT}/.cloud/database/rest/review_queue"
        f"?uid=eq.{urllib.parse.quote(uid, safe='')}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-wb-webapp-access-key": KEY,
            "Prefer": "return=minimal",
        },
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.status in (200, 201, 204)


def _patch_batch(rows: list[dict]) -> int:
    """批量 PATCH：一批行里共用同一个 uid 过滤会打错行（uid 是唯一键，
    无法用 in 过滤批量更新），所以按行逐个 PATCH，但并发执行以提速。"""
    from concurrent.futures import ThreadPoolExecutor

    def one(row: dict) -> bool:
        try:
            return _patch_one(row)
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        return sum(1 for r in pool.map(one, rows) if r)


def push(batch: list[dict]) -> bool:
    """已存在的用 PATCH 更新（不动 decision），不存在的用 INSERT 新建。

    云端 review_queue.uid 是唯一键，直接 POST 会 23505 冲突；
    Prefer: resolution=merge-duplicates 这套 REST 层并不认。
    """
    uids = [r["uid"] for r in batch]
    existing = _existing_uids(uids)
    ok = True
    new_rows = []
    to_patch = [r for r in batch if r["uid"] in existing]
    new_rows = [r for r in batch if r["uid"] not in existing]
    if to_patch:
        done = _patch_batch(to_patch)
        if done != len(to_patch):
            ok = False
    if new_rows:
        body = json.dumps(new_rows, ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"{ENDPOINT}/.cloud/database/rest/review_queue",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "x-wb-webapp-access-key": KEY,
                    "Prefer": "return=minimal",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status not in (200, 201, 204):
                    ok = False
        except urllib.error.HTTPError:
            # 并发下可能撞唯一键：退化为逐条 PATCH
            done = _patch_batch(new_rows)
            if done != len(new_rows):
                ok = False
        except Exception:
            ok = False
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="忽略增量指纹，全量重推")
    ap.add_argument("--dry-run", action="store_true", help="只统计不推送")
    args = ap.parse_args()

    rows = fetch_suspects()
    old = set()
    if STATE.exists():
        try:
            old = set(json.loads(STATE.read_text(encoding="utf-8")).get("uids") or [])
        except (OSError, json.JSONDecodeError):
            pass
    current = {r["uid"] for r in rows}
    if not args.force and current == old:
        log(f" suspects 无变化（{len(rows)} 条），跳过上报")
        return 0
    if args.dry_run:
        log(f"[DRY-RUN] 待上报 {len(rows)} 条（新增 {len(current - old)} 条）")
        if rows:
            log(f" 样例: {rows[0]['uid']} | {rows[0]['title'][:40]} | {rows[0]['reason'][:60]}")
        return 0

    ok = 0
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        try:
            if push(chunk):
                ok += len(chunk)
            else:
                log(f" 第 {i // BATCH + 1} 批 push 返回异常，稍后重试")
        except Exception as exc:
            log(f" 第 {i // BATCH + 1} 批上报失败: {type(exc).__name__}")
    STATE.write_text(json.dumps({"uids": sorted(current), "at": datetime.now().isoformat()},
                                ensure_ascii=False), encoding="utf-8")
    log(f"上报完成：{ok}/{len(rows)} 条 suspect 已进云端复核队列")
    return 0 if ok == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
