#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""R197：正文补抓待补队列——重试导入时补抓失败的公众号条目（默认 dry-run）。

背景：导入时 enrich（R191）只试一次，失败条目留「未取得文章正文」占位。
失败分三类：①文章已删（不可救）②需微信客户端验证（HTTP 拿不到，待
wxauto 兜底）③反爬波动（过段时间重试常能成功）。本脚本把失败条目落
``body_retry_queue`` 表，按指数退避逐轮重试，救回第③类，第②类留给后续 UI 兜底。

与 refresh_wxfav_bodies（R192）的关系：那是手动一次性存量刷新，无重试概念；
本脚本是被守护周期调用的队列消费者，失败会记账并安排下次重试。

安全约束（Q197 守卫锁定）：
- 只处理 body_retry_queue 里 url 为 https://mp.weixin.qq.com/ 的行；
- 直抓失败后走 jina（https://r.jina.ai/<url>）兜底——同样只允许 mp 链接，
  不带任何登录态；jina 是第三方只读代理，仅发送公开文章 URL，不发送正文/账号；
- 只在新正文显著更好（+100 字且 ≥1.5 倍）时才覆盖（与 R192 同阈值）；
  写库复用 refresh_wxfav_bodies 的 transcript 更新模式，不碰四态/ima/topic；
- 成功 → status=done；失败 → attempts+1、next_retry_at 按 2^n 小时退避
  （上限 72h）；attempts ≥ max-attempts → status=dead（等人工/wxauto）；
- 每轮 --limit 限批、--pause 限速；无到期任务时零网络零写库。
- 不做整库备份：本脚本只做行级幂等更新且由守护周期调用，整库备份由
  R198 夜间编排统一管理（避免 refresh 式每跑一次备份 1.4G 的堆积问题）。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402
from core.body_improve import (  # noqa: E402  判据与阈值单一来源（R264）
    MIN_GAIN,
    MIN_RATIO,
)
from core.body_improve import is_improvement as _is_improvement  # noqa: E402
import enrich_wechat as ew  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
JINA_HOST = "r.jina.ai"
# MIN_GAIN / MIN_RATIO 已从 core.body_improve 导入（见文件头），不再本地硬编码（R264）。
DEFAULT_LIMIT = 30
DEFAULT_MAX_ATTEMPTS = 8
BACKOFF_CAP_HOURS = 72
# 非文章链接：图片收藏落地页 / 视频号页 / 小程序升级页——HTTP 永远取不到正文，
# 重试是浪费配额；直接降级 dead，将来走 OCR（Moect 导出的 resources/ 有原图）
# 或 wxauto UI 自动化通道救。
NON_ARTICLE_PATTERNS = ("pages/image_detail", "pages/video_detail", "waerrpage")
NON_ARTICLE_REASON = "非文章链接（图片/视频/小程序页），HTTP 无法取正文；需 OCR/UI 通道"


def is_non_article_url(url: str) -> bool:
    return any(p in str(url or "") for p in NON_ARTICLE_PATTERNS)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_mp_url(url: str) -> str:
    """老导出里大量 http://mp.weixin.qq.com 链接——规范化成 https 再入队。

    mp.weixin.qq.com 全站支持 https；不做域名替换、只做协议升级，
    仍受 is_mp_url 的 https-only 白名单约束。
    """
    u = str(url or "").strip()
    if u.lower().startswith("http://mp.weixin.qq.com/"):
        return "https://" + u[len("http://"):]
    return u


def is_improvement(old: str, new: str) -> bool:
    """与 R192 同阈值：新正文显著更长才覆盖。

    【R264 2026-12-19】本地实现已删除，改用 core.body_improve.is_improvement
    —— 与 scripts/refresh_wxfav_bodies.py 共用同一判据与同一组阈值
    （此前两个文件各写一份，自检守卫 Q192/Q197 还把双写固化成标准）。
    """
    return _is_improvement(old, new)


def fetch_jina(url: str, *, timeout: int = ew.DEFAULT_TIMEOUT) -> tuple[str, str]:
    """jina 只读代理兜底：https://r.jina.ai/<url> 返回正文文本。

    只接受 mp.weixin.qq.com 链接（与直抓同一白名单）；不带 Cookie。
    返回 (正文, 空标题)——jina 不稳定提供标题，标题留原值。
    """
    if not ew.is_mp_url(url):
        raise ValueError(f"非公众号公开链接，拒绝走 jina：{url[:80]}")
    jina_url = f"https://{JINA_HOST}/{url}"
    req = urllib.request.Request(jina_url, headers={
        "User-Agent": ew.BROWSER_UA, "Accept": "text/plain",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(ew.MAX_HTML_BYTES)
    text = clean_jina_text(raw.decode("utf-8", errors="ignore"))
    if len(text) < ew.MIN_FETCHED_CHARS:
        raise ValueError(f"jina 未取到有效正文（仅 {len(text)} 字）")
    return text, ""


def wrap_long_lines(text: str, width: int = 240) -> str:
    """jina 常把整篇正文压成一行——按句子边界断行，避免 H6 超长行。

    只断普通段落；markdown 结构行（#/列表/表格/引用）整行保留不动。
    """
    out: list[str] = []
    for raw_line in text.splitlines():
        if len(raw_line) <= width or raw_line.lstrip().startswith(("#", "-", ">", "|", "*", "1.")):
            out.append(raw_line)
            continue
        buf = ""
        for ch in raw_line:
            buf += ch
            if len(buf) >= width and ch in "。！？；…!?)）":
                out.append(buf)
                buf = ""
        if buf:
            out.append(buf)
    return "\n".join(out)


def clean_jina_text(text: str) -> str:
    """轻清洗：掐掉 jina 输出的「Title:/URL Source:」头与 markdown 链接噪音。"""
    lines = text.splitlines()
    keep = [ln for ln in lines
            if not ln.startswith(("Title:", "URL Source:", "Markdown Content:"))]
    body = "\n".join(keep).strip()
    if any(mark in body for mark in ew.ANTI_CRAWL_MARKS):
        raise ValueError("jina 返回验证/反爬页，未取到正文")
    return wrap_long_lines(body)


def seed_queue(conn: sqlite3.Connection, *, apply: bool) -> tuple[int, int]:
    """把「占位/过短 + 有 mp 链接」的 wechatfav 条目补进队列。

    幂等：已在队的不动（保留重试进度）。dry-run 只盘点不写库。
    返回 (新入队, 已在队)。
    """
    rows = conn.execute(
        """select i.uid, i.source_url from items i join transcripts t on t.uid = i.uid
           where i.platform = 'wechatfav'
             and (i.source_url like 'https://mp.weixin.qq.com/%'
                  or i.source_url like 'http://mp.weixin.qq.com/%')
             and (instr(t.text, '未取得文章正文') > 0 or length(t.text) < 300)"""
    ).fetchall()
    queued = have = 0
    for r in rows:
        url = normalize_mp_url(r["source_url"])
        cur = conn.execute(
            "select 1 from body_retry_queue where uid = ?", (r["uid"],)).fetchone()
        if cur:
            # 已在队的老行补正 http 链接为 https；非文章链接直接降级
            if apply:
                if is_non_article_url(url):
                    conn.execute(
                        "update body_retry_queue set status='dead', last_error=?, "
                        "updated_at=? where uid=? and status='pending'",
                        (NON_ARTICLE_REASON, _now(), r["uid"]))
                else:
                    conn.execute(
                        "update body_retry_queue set url=?, updated_at=? "
                        "where uid=? and url like 'http://%'",
                        (url, _now(), r["uid"]))
            have += 1
            continue
        if apply:
            if is_non_article_url(url):
                conn.execute(
                    "insert into body_retry_queue (uid, url, status, last_error, "
                    "created_at, updated_at) values (?, ?, 'dead', ?, ?, ?)",
                    (r["uid"], url, NON_ARTICLE_REASON, _now(), _now()))
            else:
                conn.execute(
                    "insert into body_retry_queue (uid, url, status, created_at, updated_at) "
                    "values (?, ?, 'pending', ?, ?)",
                    (r["uid"], url, _now(), _now()))
        queued += 1
    if apply:
        conn.commit()
    return queued, have


def due_rows(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    now = _now()
    return conn.execute(
        """select q.uid, q.url, q.attempts, i.native_id, i.title, i.author,
                  i.source_url, t.text as body
           from body_retry_queue q
           join items i on i.uid = q.uid
           join transcripts t on t.uid = q.uid
           where q.status = 'pending' and q.next_retry_at <= ?
           order by q.attempts, q.uid limit ?""",
        (now, limit),
    ).fetchall()


def _write_body(conn: sqlite3.Connection, row: sqlite3.Row, text: str) -> None:
    """与 R192 相同的落库模式：transcript + polished + items 长度 + 摘要重写标记。"""
    store.save_transcript(
        conn, uid=row["uid"], native_id=row["native_id"], text=text,
        duration=0, model="enrich-retry", status="ok",
        halluc_status="clean", halluc_note="公众号公开正文补抓（队列重试），跳过幻觉检测",
        platform="wechatfav",
    )
    conn.execute(
        """update transcripts set polished=?, polish_status='ok',
               polish_model='enrich-retry',
               polish_note='公开文章补抓正文（队列重试），无需 LLM 纠错'
           where uid=?""", (text, row["uid"]))
    conn.execute(
        "update items set transcript_len=?, transcript_status='ok' where uid=?",
        (len(text), row["uid"]))
    cols = {r[1] for r in conn.execute("pragma table_info(summaries)")}
    if "needs_rewrite" in cols:
        conn.execute("update summaries set needs_rewrite=1 where uid=?", (row["uid"],))


def retry_one(conn: sqlite3.Connection, row: sqlite3.Row, *, apply: bool,
              max_attempts: int) -> tuple[str, str]:
    """重试一条。返回 (结果, 说明)；结果 in ok/no_gain/fail/dead。"""
    body = ""
    source = ""
    err = ""
    # 第一选择：直抓公开页（与导入时同一逻辑）
    try:
        body, _title = ew.fetch_article(row["url"])
        source = "mp_public_fetch"
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:160]
    # 兜底：jina 只读代理（同样仅 mp 白名单）
    if not body:
        try:
            body, _title = fetch_jina(row["url"])
            source = "jina_proxy"
        except Exception as exc:  # noqa: BLE001
            err = err or f"{type(exc).__name__}: {exc}"[:160]

    attempts = int(row["attempts"] or 0) + 1
    if body and is_improvement(row["body"] or "", body):
        if apply:
            _write_body(conn, row, body)
            conn.execute(
                "update body_retry_queue set status='done', attempts=?, last_error='', "
                "updated_at=? where uid=?",
                (attempts, _now(), row["uid"]))
            conn.commit()
        return "ok", f"补齐 {len(row['body'] or '')}→{len(body)} 字（{source}）"
    if body:
        # 抓到了但提升不足（验证页残句等）——按失败记账，原文保留
        err = err or f"提升不足（现 {len(row['body'] or '')} 字）"

    if attempts >= max_attempts:
        if apply:
            conn.execute(
                "update body_retry_queue set status='dead', attempts=?, last_error=?, "
                "updated_at=? where uid=?", (attempts, err, _now(), row["uid"]))
            conn.commit()
        return "dead", f"连败 {attempts} 次，降级人工（{err[:80]}）"

    backoff_h = min(2 ** attempts, BACKOFF_CAP_HOURS)
    next_at = (datetime.now() + timedelta(hours=backoff_h)).strftime("%Y-%m-%d %H:%M:%S")
    if apply:
        conn.execute(
            "update body_retry_queue set attempts=?, last_error=?, next_retry_at=?, "
            "updated_at=? where uid=?",
            (attempts, err, next_at, _now(), row["uid"]))
        conn.commit()
    return "fail", f"第 {attempts} 次失败，{backoff_h}h 后重试（{err[:80]}）"


def main() -> int:
    ap = argparse.ArgumentParser(description="R197 待补队列重试（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真正抓取并写库；不加则只预览")
    ap.add_argument("--seed", action="store_true", help="先把占位条目补进队列（幂等）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    ap.add_argument("--pause", type=float, default=0.5, help="每条之间限速秒数")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"数据库不存在：{db}")
        return 2
    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    store.migrate(conn)  # 确保 body_retry_queue 存在（v17 迁移幂等）

    mode = "写库" if args.apply else "dry-run（不联网不写库）"
    if args.seed:
        queued, have = seed_queue(conn, apply=args.apply)
        tag = "已入队" if args.apply else "将入队（dry-run 未写）"
        print(f"[seed] {tag} {queued} 条，已在队 {have} 条；seed 是纯本地登记，"
              "联网抓取只发生在 --apply")

    rows = due_rows(conn, args.limit)
    print(f"到期待重试 {len(rows)} 条｜模式 {mode}｜上限 {args.max_attempts} 次")
    stats = {"ok": 0, "no_gain": 0, "fail": 0, "dead": 0}
    for row in rows:
        if args.apply and args.pause > 0:
            time.sleep(args.pause)
        try:
            result, msg = retry_one(conn, row, apply=args.apply,
                                    max_attempts=args.max_attempts)
        except Exception as exc:  # noqa: BLE001 单条失败不影响其它
            result, msg = "fail", f"{type(exc).__name__}: {exc}"[:100]
        stats[result] = stats.get(result, 0) + 1
        print(f"  [{result:>7}] {row['title'][:32]}：{msg}")
    conn.close()
    print(f"\n完成：补齐 {stats['ok']}｜提升不足 {stats['no_gain']}｜"
          f"失败 {stats['fail']}｜降级 {stats['dead']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
