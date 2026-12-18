"""拉取手机端复核决定并写回本地知识库。

云端 review_queue.decision：
  keep → 清 faith_status='ok' / halluc_status='clean'，退出重写队列；
         弃权卷（review/hold）条目同时挪回主卷 core/keep 并登记人工裁定
         （R83，2026-12-12 用户拍板 1B）；asset 维持素材层只清疑点
  drop → items.keep_status='drop' + 四态 excluded/drop + 登记人工裁定
  keep_transcript → **只清转录质量标记**（R244，2026-12-18）：
         不动摘要忠实度、不动四态、不丢弃、不挪层。给「转录核查」栏用——
         用户看到的是「转录疑似幻觉」，他要表达的是「这条我要留着，
         正文没问题」，而不是「把摘要也判通过」或「把它扔掉」。
执行后把云端 decision 改成 applied_keep / applied_drop / applied_keep_transcript，
避免重复执行。

用法：python scripts/apply_review_decisions.py [--dry-run] [--limit N]
"""

import argparse
import json
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "config" / "state" / "catalog.sqlite3"
# 【2026-12-14 修】原因码必须取登记表单源。此前 keep 分支用了 dp.R_HUMAN_DECIDED
# 但文件里从没 import dp → 每次「通过并把弃权条目挪回主卷」都抛 NameError，
# 被 main 的 except Exception 吞成「执行失败」，云端 decision 不置 applied，
# 下一轮再拉同一条 → 用户点了通过永远不生效。模块级导入一次，两处共用。
from core import decision_policy as dp
from core import human_decide as hd
from core.store import HUMAN_TRANSCRIPT_OK_NOTE  # noqa: E402  人工确认备注单一来源
ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with (ROOT / "logs" / "review_apply.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def cloud_request(path: str, method: str = "GET", payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{ENDPOINT}/.cloud/database/rest/{path}",
        data=data,
        headers={"Content-Type": "application/json", "x-wb-webapp-access-key": KEY,
                 "Prefer": "return=representation"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else []


def fetch_decisions(limit: int) -> list[dict]:
    # 只取用户已决定、尚未执行的
    # 【R244 2026-12-18】取值集合加 keep_transcript——云端「转录核查」行新增的
    # 「保留 · 仅清转录标记」按钮，落回本机走同一个执行通道。
    rows = cloud_request(
        "review_queue?decision=in.(keep,drop,keep_transcript)&select=uid,decision,title&limit=" + str(limit)
    )
    return rows or []


def apply_local(uid: str, decision: str) -> bool:
    """把一条复核决定落到本地库，返回「是否有记录被命中」。

    修复（2026-12-05）：原来 return 的是**最后一条 UPDATE** 的 rowcount。
    只命中摘要疑点（faith suspect）、转录本身是 clean 的条目，点「通过」时
    摘要已改、最后那条 transcripts UPDATE 命中 0 行 → 函数返回 False →
    控制台弹「没有匹配的记录」。用户以为失败又点一次，其实第一次已经写进去了。

    decision 支持 keep / drop / redo（Q79）：
    - redo = 强制重摘要一次：删 summaries + summary_chunks，摘要脚本
      按「不存在 summaries 行」的口径自动重挑，faith 标记随之清空重检。
    - keep_transcript = 只清转录质量标记（R244，2026-12-18）：
      不动摘要忠实度、不动 needs_rewrite、不动四态、不丢弃。
    任何成功落库的决定都会置位 needs_rebuild（Q79），守护轮末重建卷。
    """
    if decision not in ("keep", "drop", "redo", "keep_transcript"):
        # 兜底：未知 decision 绝不能落到 else 分支被当成 drop——
        # 那会把用户的条目误标丢弃。宁可报错也不能猜。
        raise ValueError(
            f"decision 必须是 keep / drop / redo / keep_transcript，收到 {decision!r}")
    conn = sqlite3.connect(DB, timeout=30)
    try:
        cur = conn.cursor()
        changed = 0
        if decision == "keep_transcript":
            # 【R244 2026-12-18】「转录核查」栏的用户动作：**保留这条**。
            #
            # 为什么要单开一个 decision：转录质量标记（halluc_status）是
            # **质量留痕**，不是内容门禁（R220 用户拍板：转录质量独立于摘要
            # 忠实度，两栏分开）。用户在这一栏看到的提示是「转录疑似有幻觉」，
            # 他要表达的是「这条我要留着，正文没问题」——既不是「把摘要也判
            # 通过」（那是 keep 的语义），更不是「把它扔掉」（drop 会写
            # excluded/drop，内容真的从库里消失）。
            #
            # 之前没有这个出口，用户只有两个按钮：「通过·回主卷」（实际不会
            # 回主卷，asset/core 条目只清标记）和「丢弃·不入库」（真的会丢）。
            # 后者对「我想要的留着的」条目是危险操作。
            #
            # 备注里带「复核通过」= store.HUMAN_APPROVE_MARK → 机器复扫
            # （rescan_hallucination / reclassify_transcript_quality）认得
            # 这是人工终审，不会把它重判回 suspect。
            cur.execute(
                "update transcripts set halluc_status='clean', halluc_note=? "
                "where uid=? and halluc_status='suspect'",
                (HUMAN_TRANSCRIPT_OK_NOTE, uid))
            changed += cur.rowcount
        elif decision == "keep":
            # 清质检标记；保留摘要/转录正文
            # 【R262，2026-12-18】'insufficient'（证据不足）也要能被人工通过。
            # 人工在控制台点「通过」时，看到的可能是证据不足栏里的条目
            # （它们不在 suspect 队列里，但同样需要人工表态「这条我认」）。
            # 若这里只认 'suspect'，点下去**静默无反应**——用户以为通过了，
            # 状态却没变，机器下轮照样按证据不足处理。这是最典型的
            # 「点了没反应」型坑，必须支持。
            cur.execute("update summaries set faith_status='ok', faith_note='复核通过' "
                        "where uid=? and faith_status in ('suspect', 'insufficient')", (uid,))
            # R25：人工判「通过」必须同时退出自动重写队列。此前只改 faith_status，
            # needs_rewrite 仍是 1 → 守护下一轮照样 claim 去重写，
            # 把人工确认过的摘要覆盖掉（人判的结果被机器推翻）。
            cur.execute("update summaries set needs_rewrite=0, rewrite_attempts=0 "
                        "where uid=?", (uid,))
            cur.execute("update transcripts set halluc_status='clean', halluc_note='复核通过' "
                        "where uid=? and halluc_status='suspect'", (uid,))
            changed += cur.rowcount
            # R83（2026-12-12 用户拍板 1B）：弃权卷条目人工通过 = 挪回主卷。
            # 旧实现只清疑点不改层级，用户「点了通过却没回主卷」的预期落空
            # （库内实测 8 条非主卷条目带「复核通过」标记仍留原层）。
            # asset 维持素材层：素材/主卷是**分类**不是待审状态，通过≠它算
            # 知识条目；excluded 不在复核队列口径里，keep 分支命中不到，不加。
            cur.execute("update items set decision_layer='core', decision_status='keep' "
                        "where uid=? and decision_layer='review'"
                        " and decision_status='hold'", (uid,))
            moved_to_core = cur.rowcount
            changed += moved_to_core
            if moved_to_core:
                # 登记人工裁定：redecide_stale 以 human_decisions 为准，
                # 不会把「用户通过挪回主卷」再翻回弃权（与 drop 同款保护）。
                hd.register(conn, uid, "core", (dp.R_HUMAN_DECIDED,),
                            "控制台复核页通过，弃权回主卷",
                            reviewer="console", applied=True)
        elif decision == "redo":
            cur.execute("delete from summaries where uid=?", (uid,))
            changed += cur.rowcount
            cur.execute("delete from summary_chunks where uid=?", (uid,))
        else:
            cur.execute("update items set keep_status='drop', keep_reason='手机复核丢弃' "
                        "where uid=?", (uid,))
            changed += cur.rowcount
            # 【2026-12-12 修「点了丢弃数不降」】只改 keep_status 不够：
            # build_kb / 复核队列 / 首页快照都按 decision_layer 判进卷（A17 口径），
            # keep_status 只是采集期残留字段。用户点完复核队列，条目仍留在主卷、
            # 待复核数也不降（实测 24 条点不动）。
            # 这里同步把四态写成 excluded/drop，并登记人工裁定——
            # redecide_stale 以 human_decisions 为准，不会把人工结论翻回来。
            # 【2026-12-14 修 Q6】此处原先写死字符串 "manual_review_drop"，
            # 但 core.decision_policy.REASON_CODES 里没有这个码（同义码是
            # R_HUMAN_EXCLUDED = "HUMAN_EXCLUDED"，登记表唯一）。落库后
            # items.reason_codes 变成未知码，自检 Q6 亮红（实测 2 条）。
            # 原因码必须走登记表单源，不能再写字面量。
            hd.register(conn, uid, "excluded", (dp.R_HUMAN_EXCLUDED,),
                        "控制台复核页丢弃", reviewer="console", applied=True)
            cur.execute("update items set decision_layer='excluded', "
                        "decision_status='drop' where uid=?", (uid,))
        if changed == 0:
            # 幂等重放（重复点击、或决定已经落过库）：条目存在就算成功，
            # 不能让用户看到「没有匹配的记录」。
            changed = 1 if conn.execute(
                "select 1 from items where uid=?", (uid,)).fetchone() else 0
        if changed:
            # Q79：裁决改变了库内容 → 卷需要重建。标记幂等，守护读后清除。
            from core import store
            store.set_app_state(conn, "needs_rebuild", uid)
            # R83（2026-12-12 用户拍板）：裁定留痕。此前 decide 端点不记
            # 请求体，出了「我刚才点的是哪条」无法回查（只能靠 notes 无
            # 时间戳硬推断）。events 表 kind=review：ref=uid，
            # detail=动作+层级变化。幂等重放不记，避免刷屏。
            detail = decision
            if decision == "keep":
                detail += ";layer=" + ("core" if moved_to_core else "unchanged")
            elif decision == "drop":
                detail += ";layer=excluded"
            elif decision == "keep_transcript":
                detail += ";layer=unchanged;仅清转录质量标记"
            store.log_event(conn, "review", uid, detail, ok=True)
        conn.commit()
        return changed > 0
    finally:
        conn.close()


def apply_local_batch(uids: list[str], decision: str) -> tuple[int, list[str]]:
    """批量裁决。返回 (成功条数, 失败的 uid)。逐条提交，一条失败不影响整批。"""
    ok, failed = 0, []
    for uid in uids:
        try:
            if apply_local(uid, decision):
                ok += 1
            else:
                failed.append(uid)
        except sqlite3.Error:
            failed.append(uid)
    return ok, failed


def mark_applied(uid: str, decision: str) -> None:
    cloud_request(
        f"review_queue?uid=eq.{urllib.parse.quote(uid, safe='')}",
        method="PATCH",
        payload={"decision": f"applied_{decision}", "decided_at": datetime.now().isoformat()},
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    args = ap.parse_args()

    try:
        rows = fetch_decisions(args.limit)
    except Exception as exc:
        log(f"拉取决定失败: {type(exc).__name__}（不影响流水线，下次重试）")
        return 1
    if not rows:
        log("没有待执行的用户复核决定")
        return 0
    if args.dry_run:
        log(f"[DRY-RUN] 待执行 {len(rows)} 条: {[r['uid'][:30] for r in rows[:5]]}")
        return 0

    ok = 0
    for r in rows:
        uid, decision = r["uid"], r["decision"]
        try:
            apply_local(uid, decision)
            mark_applied(uid, decision)
            ok += 1
        except Exception as exc:
            log(f" 执行失败 {uid}: {type(exc).__name__}")
    log(f"复核决定执行完成：{ok}/{len(rows)} 条（keep 回主卷 / drop 排除）")
    return 0 if ok == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
