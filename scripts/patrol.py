#!/usr/bin/env python
"""常驻巡检：定时跑一轮自检与回归，发现问题推微信。

为什么单独一个脚本
------------------
流水线的守护/看护都依赖 ollama 与 GPU，只能在用户交互会话里跑；一旦会话
结束或被系统回收，看护会以 rc=5 连挂 10 次然后主动放弃（2026-12-04 23:08
的现场）。结果就是「没人看着的时候，恰恰是最需要人看的时候」。

这个脚本只做**只读**检查，不调模型、不占显存、不改一行数据，所以可以被
计划任务每 30 分钟拉起来跑，与流水线是否在跑无关。

检查内容
--------
1. 回归：selfcheck.py（26 项口径/状态机断言）与 test_drift.py（58 项数字漂移用例）
2. 不变量：状态组合非法、孤儿记录、keep 了却没有正文等
3. 正文漂移抽查：入库稿里是否有原文有、稿里没有的数值

告警策略
--------
同一问题 6 小时内只推一次（config/state/patrol-alert.json 记录指纹）。
巡检每 30 分钟一轮，若不去重，一个坏掉的口径能在半天里刷 200 条微信。

A3 冷却窗（2026-12-15）：Q19/G18 等暂态检查项在大批量导入/重试期间
「必然红一下再自愈」（首轮已自愈的实例：Q19 新条目未分流、G18 待办计数
不一致）。这类问题**首轮只观察不推送**，连续两轮仍命中才推——冷却状态记
config/state/patrol-cooldown.json，24 小时未复现自动过期。真异常照旧首
轮即推。

用法
----
  python scripts/patrol.py            # 跑一轮
  python scripts/patrol.py --quiet    # 只在有问题时输出
  python scripts/patrol.py --no-push  # 不推送，只落日志
"""
from __future__ import annotations

import argparse
import json
import hashlib
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "config" / "state" / "catalog.sqlite3"
LOG = ROOT / "logs" / "patrol.log"
STATE = ROOT / "config" / "state" / "patrol-alert.json"
CHANNELS = ROOT / "config" / "alert_channels.json"
PY = sys.executable

SAMPLE_DRIFT = 40          # 每轮抽查多少条入库正文
DEDUP_HOURS = 6            # 同一告警的静默期
# A3 暂态告警冷却窗：命中这些模式的异常首轮只观察，下一轮仍在才推送。
# 匹配串带检查项全名前缀，避免误伤 Q190/Q191 等编号更长的守卫。
TRANSIENT_PATTERNS = ("Q19 全库条目", "G18 看护")
COOLDOWN = ROOT / "config" / "state" / "patrol-cooldown.json"
COOLDOWN_MAX_HOURS = 24    # 冷却记录过期时长（超时未复现视为已自愈）


def log(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _recently_alerted(fp: str) -> bool:
    """同一问题在静默期内不重复推送。状态文件损坏时按「没推过」处理。"""
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    stamp = data.get(fp)
    if not stamp:
        return False
    try:
        return datetime.now() - datetime.fromisoformat(stamp) < timedelta(hours=DEDUP_HOURS)
    except ValueError:
        return False


def _mark_alerted(fp: str) -> None:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    # 顺手清掉过期条目，免得文件无限长
    cutoff = datetime.now() - timedelta(hours=DEDUP_HOURS * 4)
    data = {
        k: v for k, v in data.items()
        if _safe_dt(v) and _safe_dt(v) > cutoff
    }
    data[fp] = datetime.now().isoformat(timespec="seconds")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _safe_dt(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _is_transient(problem: str) -> bool:
    """A3：暂态类异常（批量操作期间必然红一下再自愈的检查项）。"""
    return any(p in problem for p in TRANSIENT_PATTERNS)


def _cooldown_seen(fp: str) -> bool:
    """该暂态异常上一轮已观察到且未过期 → 本轮复现，可以推了。"""
    try:
        data = json.loads(COOLDOWN.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    dt = _safe_dt(data.get(fp))
    if dt is None:
        return False
    return datetime.now() - dt < timedelta(hours=COOLDOWN_MAX_HOURS)


def _mark_cooldown(fp: str) -> None:
    try:
        data = json.loads(COOLDOWN.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    cutoff = datetime.now() - timedelta(hours=COOLDOWN_MAX_HOURS * 2)
    data = {k: v for k, v in data.items() if _safe_dt(v) and _safe_dt(v) > cutoff}
    data[fp] = datetime.now().isoformat(timespec="seconds")
    COOLDOWN.parent.mkdir(parents=True, exist_ok=True)
    COOLDOWN.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def push(title: str, msg: str, *, enabled: bool = True) -> None:
    """推送到已配置的渠道。失败只记日志，绝不因为推送失败让巡检本身报错。"""
    if not enabled:
        return
    try:
        channels = json.loads(CHANNELS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        channels = {}
    sendkey = str(channels.get("serverchan_sendkey") or "").strip()
    if not sendkey:
        log("  （未配置推送渠道，仅落日志）")
        return
    try:
        payload = urlencode({"title": title, "desp": msg}).encode("utf-8")
        request = urllib.request.Request(
            f"https://sctapi.ftqq.com/{sendkey}.send",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
        if str(result.get("code")) == "0":
            log("  已推送微信")
        else:
            log(f"  推送返回异常：{str(result)[:120]}")
    except Exception as exc:  # noqa: BLE001 - 推送是尽力而为
        log(f"  推送失败：{exc}")


def run_script(name: str, *args: str, timeout: int = 900) -> tuple[bool, str]:
    """跑子脚本，返回（是否通过，尾部输出）。超时按失败处理。"""
    path = ROOT / "scripts" / name
    if not path.exists():
        return False, f"脚本不存在：{name}"
    try:
        proc = subprocess.run(
            [str(PY), str(path), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"{name} 超时（>{timeout}s）"
    except OSError as exc:
        return False, f"{name} 无法启动：{exc}"
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-6:])
    return proc.returncode == 0, tail


def check_invariants(conn: sqlite3.Connection) -> list[str]:
    """状态组合与引用完整性。每条都必须能独立成立，不依赖别的检查。"""
    problems: list[str] = []

    def one(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0]) if row else 0

    bad = one(
        "select count(*) from transcripts where status='ok' and coalesce(chars,0)=0"
    )
    if bad:
        problems.append(f"{bad} 条转录标 ok 但字数为 0")

    # chars 记的是时长换算，text 才是正文。2026-12-05 发现 40 条 chars>0 但
    # text 为空串：items 判 empty（无语音），transcripts 却写了一条 status='ok'
    # 的空行，于是「有正文 2407」虚高 40，摘要模块还照着标题编了摘要。
    bad = one(
        "select count(*) from transcripts where status='ok' "
        "and trim(coalesce(text,''))='' and coalesce(chars,0)>0"
    )
    if bad:
        problems.append(f"{bad} 条转录标 ok 但正文是空串（chars 却有值）")

    bad = one(
        "select count(*) from items i join transcripts t on t.uid=i.uid "
        "where i.transcript_status='empty' and t.status='ok'"
    )
    if bad:
        problems.append(f"{bad} 条 items 判无语音、transcripts 却标 ok（两份状态打架）")

    # 2026-12-14 口径修正：摘要生成允许「无口播、但有画面文字」（图文条目的
    # ocr_only 分支，summarize_batch.pick_rows 的既定设计）。旧断言只认
    # transcript_status='empty' 就把这类合法摘要全打成「靠标题猜」——实测
    # 590 条全部有 ≥20 字画面材料、evidence 写「画面文字 OCR（图文）」，
    # 每轮巡检误报并推微信，把真告警淹掉。改用生成端同源判据：既无口播、
    # 又无可用画面文字（clean_ocr_input < MIN_OCR_INPUT）才算真异常。
    sys.path.insert(0, str(ROOT))
    from core.evidence import MIN_OCR_INPUT, clean_ocr_input  # noqa: PLC0415

    blind = [
        uid for uid, ocr in conn.execute(
            "select s.uid, i.ocr_text from summaries s join items i on i.uid=s.uid "
            "where s.status='ok' and i.transcript_status='empty'"
        ).fetchall()
        if len(clean_ocr_input(ocr or "")) < MIN_OCR_INPUT
    ]
    if blind:
        problems.append(f"{len(blind)} 条无语音且无画面文字仍生成摘要（只能靠标题猜）")

    bad = one(
        "select count(*) from transcripts where polish_status='ok' "
        "and trim(coalesce(polished,''))=''"
    )
    if bad:
        problems.append(f"{bad} 条纠错标 ok 但稿子为空")

    bad = one(
        "select count(*) from summaries where status='ok' "
        "and trim(coalesce(summary,''))=''"
    )
    if bad:
        problems.append(f"{bad} 条摘要标 ok 但内容为空")

    # 2026-12-14 口径修正：bilibili_transcribe.py 对「无口播(empty)、超长、
    # 无视频」三种终态**故意只记 transcripts、不落 items**（无正文不进知识库），
    # 重跑时靠 transcripts 终态去重，不是漏数据。实测 51 条全是这三类、
    # 集中在 12-13，且 items/mb 里都查无对应条目——属设计产物。旧断言把它们
    # 一律当孤儿，每轮误报。排除这三种设计性终态后，真孤儿仍照报。
    bad = one(
        "select count(*) from transcripts t where not exists "
        "(select 1 from items i where i.uid=t.uid) "
        "and not (t.platform='bilibili' and t.status in "
        "('empty','skipped_too_long','skipped_no_video','skipped_stuck'))"
    )
    if bad:
        problems.append(f"{bad} 条转录找不到对应条目（孤儿）")

    bad = one(
        "select count(*) from items i where i.transcript_status='ok' "
        "and not exists (select 1 from transcripts t where t.uid=i.uid)"
    )
    if bad:
        problems.append(f"{bad} 条标称有正文但转录记录缺失")

    # keep 是「价值判断」，不是「必须有正文」：纯音乐、无口播的图文也会标 keep。
    # 真正的问题是「想收录、却还没转出来」——empty 属正常终态，failed 是待补的
    # 缺口（如风控失败那 2 条），not_requested 才是漏跑。前者只提示，后两者报异常。
    bad = one(
        "select count(*) from items i where coalesce(i.keep_status,'')='keep' "
        "and i.transcript_status='not_requested'"
    )
    if bad:
        problems.append(f"{bad} 条判为收录却还没开始转录（漏跑）")
    note = one(
        "select count(*) from items i where coalesce(i.keep_status,'')='keep' "
        "and i.transcript_status='failed'"
    )
    if note:
        problems.append(f"提示：{note} 条收录条目转录失败（源侧问题，待风控解除）")

    bad = one(
        "select count(*) from (select platform,native_id,count(*) c from items "
        "group by 1,2 having c>1)"
    )
    if bad:
        problems.append(f"{bad} 组条目重复（同平台同视频出现多次）")

    return problems


def check_drift(conn: sqlite3.Connection, limit: int = SAMPLE_DRIFT) -> list[str]:
    """抽检入库正文：原文有的多位数值，稿子里整篇找不到就是漂移。

    用 core.drift 的判据，与流水线内部完全同源，避免「巡检说没事、
    流水线判脏」这种两套标准。
    """
    sys.path.insert(0, str(ROOT))
    try:
        from core.drift import vanished_values  # noqa: PLC0415
    except ImportError as exc:
        return [f"无法载入漂移判据：{exc}"]

    rows = conn.execute(
        "select t.native_id, t.text, t.polished from transcripts t "
        "join items i on i.uid=t.uid "
        "where t.status='ok' and t.polish_status='ok' "
        "and coalesce(i.keep_status,'')='keep' "
        "order by t.chars desc limit ?",
        (limit,),
    ).fetchall()
    problems: list[str] = []
    for native_id, raw, polished in rows:
        lost = vanished_values(raw or "", polished or "")
        if lost:
            problems.append(f"{native_id} 入库稿缺数值：{'、'.join(lost[:3])}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="只读巡检")
    ap.add_argument("--quiet", action="store_true", help="只在有问题时输出")
    ap.add_argument("--no-push", action="store_true", help="不推送")
    args = ap.parse_args()

    stamp = f"[{datetime.now():%Y-%m-%d %H:%M:%S}]"
    lines: list[str] = []
    problems: list[str] = []

    def say(text: str) -> None:
        lines.append(text)
        if not args.quiet:
            print(text)

    say(f"{stamp} 巡检开始")

    if not DB.exists():
        problems.append("数据库不存在")
    else:
        ok, tail = run_script("selfcheck.py", timeout=600)
        say(f"  selfcheck：{'通过' if ok else '失败'}")
        if not ok:
            problems.append(f"selfcheck 失败：{tail[:300]}")

        ok, tail = run_script("test_drift.py", timeout=600)
        say(f"  test_drift：{'通过' if ok else '失败'}")
        if not ok:
            problems.append(f"test_drift 失败：{tail[:300]}")

        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            inv = check_invariants(conn)
            hard = [p for p in inv if not p.startswith("提示：")]
            soft = [p for p in inv if p.startswith("提示：")]
            say(f"  不变量：{'通过' if not hard else f'{len(hard)} 项异常'}")
            for item in soft:
                say(f"    · {item}")
            problems.extend(hard)

            drift = check_drift(conn)
            say(f"  正文漂移抽查：{'通过' if not drift else f'{len(drift)} 条命中'}")
            problems.extend(drift)
        finally:
            conn.close()

    if problems:
        # A3 冷却窗：暂态类异常首轮只观察，下一轮仍在才进入推送队列。
        pushing: list[str] = []
        for p in problems:
            if not _is_transient(p):
                pushing.append(p)
                continue
            fp_c = _fingerprint("cooldown:" + p)
            if _cooldown_seen(fp_c):
                pushing.append(p)          # 连续两轮命中 → 不是暂态
            else:
                _mark_cooldown(fp_c)
                say(f"  ⏳ 暂态告警首轮观察（下轮仍在才推送）：{p[:100]}")
                log(f"  [冷却] 首轮观察：{p[:200]}")
        summary = "；".join(pushing[:6])
        if pushing:
            say(f"  ⚠ 共 {len(pushing)} 项异常（另 {len(problems) - len(pushing)} 项冷却观察中）")
            log(f"{stamp} 异常 {len(pushing)} 项（冷却观察 {len(problems) - len(pushing)} 项）")
            for item in pushing:
                log(f"    - {item}")
            fp = _fingerprint(summary)
            if not _recently_alerted(fp):
                push("抖音知识库巡检异常",
                     f"{stamp}\n" + "\n".join(f"- {p}" for p in pushing[:8]),
                     enabled=not args.no_push)
                _mark_alerted(fp)
            else:
                log("  （同一问题 6 小时内已推送过，跳过）")
            return 1
        # 只有暂态观察项：不算异常，绿脸退出（自愈后冷却记录自动过期）
        log(f"{stamp} 仅暂态观察 {len(problems)} 项，未推送")
        return 0

    say(f"{stamp} 巡检通过")
    log(f"{stamp} 通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
