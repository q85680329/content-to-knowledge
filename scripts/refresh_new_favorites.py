"""增量刷新包装：定时任务调用，把抖音新收藏接进流水线。

为什么不是直接跑 douyin.cmd sync：daemon 的转录"取地址"阶段也会开
浏览器（与采集共用同一个 profile 目录），同时开会锁冲突。本脚本先
检测转录进程是否在跑，忙则等待，闲则执行 sync。

用法
----
  python scripts/refresh_new_favorites.py            # 同步一次
  python scripts/refresh_new_favorites.py --max-items 300
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

# 计划任务改用 pythonw.exe 无窗口启动后 sys.stdout 是 None，不能无条件 reconfigure。
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc_flags  # noqa: E402  统一的无窗口启动方式，见 proc_flags.py
SYNC_EXE = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "douyin-favorites-knowledge.exe"
LOG = ROOT / "logs" / "refresh.log"
ALERT_LOG = ROOT / "logs" / "sync_alerts.log"

MAX_WAIT_MINUTES = 40  # 转录轮次（下载300+批量转录）最长约 30 分钟，超时放弃本轮


def log(msg: str, level: str = "info", **fields) -> None:
    # Q85（2026-12-05）：走 core/logio 双写轮转；logio 不可用退回裸追加
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line)
    except Exception:
        pass
    try:
        sys.path.insert(0, str(ROOT))
        from core.logio import DualLogger
        DualLogger(LOG, step="refresh").write(msg, level=level, **fields)
    except Exception:
        try:
            with LOG.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def alert(msg: str, tech: str | None = None) -> None:
    """告警：msg 是给用户看的大白话（进日志+推送）；tech 是技术细节，只落本地日志。
    配置了推送渠道（config/alert_channels.json）则同步推手机微信/飞书。

    渠道文件格式（可选，缺哪个渠道就跳过哪个）：
      {"serverchan_sendkey": "SCT...", "feishu_webhook": "https://..."}
    """
    line = f"[{datetime.now():%m-%d %H:%M:%S}] ALERT {msg}"
    try:
        print(line)
    except Exception:
        pass  # pythonw 无 stdout；日志已落 refresh / alert 文件
    for target in (LOG, ALERT_LOG):
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    if tech:
        with ALERT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"    技术细节: {tech[:500]}\n")
    cloud_report({"kind": "alert", "status": "warn", "message": msg, "tech": (tech or "")[:500]})

    channels_path = ROOT / "config" / "alert_channels.json"
    channels = {}
    if channels_path.exists():
        try:
            channels = json.loads(channels_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            channels = {}

    # Server酱：推送到微信服务号（手机微信直接收）。成功判定看响应体 code==0，
    # HTTP 200 不代表送达；SendKey 在 URL 路径里，任何日志都不落盘。
    sendkey = str(channels.get("serverchan_sendkey") or "").strip()
    if sendkey:
        try:
            payload = urlencode({"title": "抖音收藏同步告警", "desp": msg}).encode("utf-8")
            request = urllib.request.Request(
                f"https://sctapi.ftqq.com/{sendkey}.send",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
            if str(result.get("code")) == "0":
                with ALERT_LOG.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{datetime.now():%m-%d %H:%M:%S}] Server酱已推送微信\n")
            else:
                _log_alert_error(f"Server酱响应业务码异常: {result.get('code')} {result.get('message', '')[:100]}")
        except Exception as exc:
            # 只记异常类型不带 URL（URL 含 SendKey，不能落日志）
            _log_alert_error(f"Server酱推送异常: {type(exc).__name__}")

    webhook = str(channels.get("feishu_webhook") or os.environ.get("FEISHU_WEBHOOK_URL", "")).strip()
    if webhook:
        try:
            payload = {"msg_type": "text", "content": {"text": f"抖音收藏同步告警：{msg}"}}
            request = urllib.request.Request(
                webhook,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(request, timeout=10)
        except Exception as exc:
            _log_alert_error(f"飞书 webhook 推送异常: {type(exc).__name__}")


def humanize(msg: str) -> str:
    """把技术报错翻译成用户能看懂的大白话（用于推送，推送里不出现代码/堆栈）。
    技术细节照常落本地日志，推送只讲结论和下一步。"""
    low = msg.lower()
    if "timed out" in low or "rate limit" in low or "超时" in msg:
        return "抖音暂时限流了，这一轮同步没跑成。定时任务会自动重试，不用管～"
    if "login is required" in low or "登录" in msg and "过期" in msg:
        return "抖音登录过期了，有空在电脑上重新登录一次（跑一下登录命令即可）。"
    if "max_items" in low or "truncation" in low or "漏掉" in msg:
        return "你最近收藏得比较多，一次只扫到了最新 300 条，可能有更早的漏掉了。跟我说一声，我帮你补扫一次。"
    if "browser" in low or "浏览器" in msg:
        return "采集浏览器出了点状况，这一轮同步没跑成，下一轮会自动重试。"
    return "同步出了个没见过的状况，技术细节我记在电脑日志里了。你回来说一声「看告警」，我去查。"


def _log_alert_error(msg: str) -> None:
    with ALERT_LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}\n")


def extract_truncation_warning(stdout: str) -> str | None:
    """从 sync 输出的最后一行 JSON 里取 truncation_warning 字段（解析失败不影响主流程）。"""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            warning = data.get("truncation_warning")
            return str(warning) if warning else None
    return None


def transcriber_busy() -> bool:
    """转录进程在跑 = 浏览器/显存都别碰。

    原实现用 wmic，本环境 wmic 无输出导致检测永不生效；
    改用 PowerShell Get-CimInstance，与 daemon 端夜间避让互为双保险。
    """
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\").CommandLine"],
            capture_output=True, text=True, timeout=30,
            creationflags=proc_flags.HIDDEN,
        ).stdout or ""
    except Exception:
        return False
    return "transcribe_batch" in out or "refresh_play_urls" in out


def wait_for_idle() -> bool:
    deadline = time.time() + MAX_WAIT_MINUTES * 60
    while time.time() < deadline:
        if not transcriber_busy():
            return True
        time.sleep(120)
    return False


def parse_last_json(stdout: str) -> dict | None:
    """取 sync 输出里最后一行 JSON（成功时含 promoted_count/ids/truncation_warning 等）。"""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


CLOUD_ENDPOINT = "https://douyin-kb-admin.app.workbuddy.host"
CLOUD_PUBLISHABLE_KEY = "wbpk_XwqGmW7zA25MSYh9jmIuEK_zimQFJ7oE5vhMn7l2Pnu0M7hPoAHILVs"


def cloud_report(event: dict) -> None:
    """把状态事件上报到管理面板的云端表（手机可看）。
    失败只记本地日志，绝不影响同步主流程；SendKey 类敏感值不在此路径。"""
    try:
        payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{CLOUD_ENDPOINT}/.cloud/database/rest/events",
            data=payload,
            headers={
                "x-wb-webapp-access-key": CLOUD_PUBLISHABLE_KEY,
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status // 100 != 2:
                _log_alert_error(f"云端上报异常响应: HTTP {response.status}")
    except Exception as exc:
        _log_alert_error(f"云端上报失败(不影响同步): {type(exc).__name__}")


def new_item_titles(stdout: str) -> list[str]:
    """从 review.json 取本次新接入条目的标题（面板展示"新增了哪些"）。
    ids 来自 sync 输出，review.json 是同一轮写入的候选清单。"""
    data = parse_last_json(stdout) or {}
    ids = data.get("ids") or []
    if not isinstance(ids, list) or not ids:
        return []
    review_path = ROOT / "config" / "state" / "sync" / "review.json"
    try:
        manifest = json.loads(review_path.read_text(encoding="utf-8"))
        by_id = {item.get("aweme_id"): str(item.get("title") or "")[:60]
                 for item in (manifest.get("items") or []) if isinstance(item, dict)}
        return [by_id[i][:60] for i in ids if by_id.get(i)]
    except (OSError, json.JSONDecodeError):
        return []


def _port_in_use(port: int) -> bool:
    """bind 判定端口占用——与守护自己的单实例锁口径一致。
    不用 socket.connect：Windows 残留监听会让 connect 假成功（2026-12-04 踩坑）。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def ensure_daemon() -> None:
    """兜底自恢复：若守护没在跑，拉起看护；若看门狗没在跑，也拉起它。
    本机计划任务注册权限受限，每天两次的同步任务是现成调度入口。
    全部是空操作条件式检查；启动失败只记日志，绝不影响同步本身结果。"""
    py = str(ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe")
    if not _port_in_use(18735):
        try:
            proc_flags.popen(
                [py, str(ROOT / "scripts" / "pipeline_supervisor.py")],
                cwd=str(ROOT),
                stdout=(ROOT / "logs" / "supervisor_autostart.log").open("a", encoding="utf-8"),
                stderr=subprocess.STDOUT,
            )
            log("守护未运行，已拉起看护进程（自动接管后续流水线）")
        except Exception as exc:
            log(f"看护拉起失败（不影响本轮同步）: {type(exc).__name__}")
    # 看门狗：每 5 分钟巡检一次，守护卡死也能自动干预（守护自己只看端口）
    try:
        # 看门狗每 5 分钟写一次 watchdog.log；15 分钟没写 = 已死，重新拉起
        hb = ROOT / "logs" / "watchdog.log"
        watchdog_running = hb.exists() and (time.time() - hb.stat().st_mtime) < 15 * 60
        if not watchdog_running:
            proc_flags.popen(
                [py, str(ROOT / "scripts" / "pipeline_watchdog.py")],
                cwd=str(ROOT),
                stdout=(ROOT / "logs" / "watchdog_autostart.log").open("a", encoding="utf-8"),
                stderr=subprocess.STDOUT,
            )
            log("看门狗未运行，已拉起（每 5 分钟巡检，卡死自动干预）")
    except Exception as exc:
        log(f"看门狗检查失败（不影响本轮同步）: {type(exc).__name__}")


def _offline_env() -> dict[str, str]:
    """Q64：给子进程用的离线环境变量（统一来源）。"""
    sys.path.insert(0, str(ROOT))
    from core.offline import apply_offline
    return apply_offline()


def restore_gone_mark(sync_payload: dict | None) -> list[str]:
    """用户「加回收藏」→ 自动清 gone_at，返回恢复的 uid 列表。

    【为什么必须有这一步】
    抖音笔记的 md 是**档案**：取消收藏不删 md，所以宿主靠「md 在不在」永远
    判不出失效、也判不出恢复（core/catalog.py 有完整说明）。采集侧是唯一
    权威信号——它这一轮在收藏夹里又看到了这条，说明用户把它加回去了。

    【安全边界】
    - 只清 gone_at，不动四态/归卷/摘要；恢复后由正常判定链重新归位。
    - 纯增量：seen 里没有的条目一律不动，绝不因为「没抓到」就判失效
      （B站 411 条误杀案底，见 core/catalog.py 注释）。
    - 失败只记日志不抛：恢复是锦上添花，绝不能拖垮同步主流程。
    """
    if not sync_payload:
        return []
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from core import gone
        from core.cli import DB_PATH
        from core import store

        with store.connect(DB_PATH) as conn:
            restored = gone.restore_from_sync_payload(conn, sync_payload)
    except Exception as exc:
        log(f"gone 恢复失败（不影响同步）: {type(exc).__name__}", level="error")
        return []
    if restored:
        log(f"重新加回收藏的条目已自动恢复 {len(restored)} 条: {restored[:10]}")
    return restored


def rebuild_catalog() -> dict:
    """同步后把新写出的 md 收进编目（2026-12-14 P1）。

    本脚本为避开转录抢 profile 锁，直接调底层 exe 的 ``sync``，绕过了
    ``core.cli.cmd_sync`` 末尾的 ``catalog.rebuild``。后果：12:30/21:30 刷新
    写出的新 md 当天不进 catalog，下游转录/摘要/建卷全读 catalog，条目卡到
    23:00 那次走 knowledge.cmd 的同步才补上（实测 12-14 三条新收藏卡一整天）。

    这里显式补一次，参数复用 core.cli 的单一来源，与 cmd_sync 完全一致。
    幂等；失败不吞——编目没跟上比同步失败更隐蔽，必须留日志和告警。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from core import catalog
    from core import cli as cli_mod

    result = catalog.rebuild(
        cli_mod.DB_PATH, cli_mod.knowledge_dir(),
        scanned_platforms=cli_mod.scanned_platforms(),
        extra_note_roots=cli_mod.extra_note_roots(),
    )
    log(f"编目重建完成: indexed={result.get('indexed')} removed={result.get('removed')} "
        f"restored={result.get('restored')} extra_seen={result.get('extra_seen')}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-items", type=int, default=300)
    parser.add_argument("--force", action="store_true", help="不等待转录轮次，直接跑")
    parser.add_argument("--include-shopping", action="store_true",
                        help="关闭购物过滤，捞回此前被跳过的推销条目")
    args = parser.parse_args()

    if not args.force and not wait_for_idle():
        log("等待转录轮次超时，本轮刷新放弃（下次定时任务继续）")
        return 1

    log(f"开始增量同步（max-items={args.max_items}，购物过滤={'关' if args.include_shopping else '开'}）")
    result = subprocess.run(
        [str(SYNC_EXE), "sync", "--max-items", str(args.max_items)],
        capture_output=True, text=True, timeout=1800,
        creationflags=proc_flags.HIDDEN,
        env={**dict(__import__("os").environ),
             "DOUYIN_FAVORITES_CONFIG": str(ROOT / "config" / "config.json"),
             "DOUYIN_FAVORITES_PROFILE_DIR": str(ROOT / "profile"),
             "HF_HUB_CACHE": str(ROOT / "models"),
             # Q64：离线开关统一到 core.offline（子进程环境变量）
             **_offline_env(),
             "DOUYIN_SHOPPING_FILTER": "0" if args.include_shopping else "1"},
    )
    tail = (result.stdout or result.stderr or "")[-500:]
    log(f"同步完成 rc={result.returncode} 输出尾部: {tail}")
    sync_out = parse_last_json(result.stdout or "")
    promoted = int(sync_out.get("promoted_count") or 0) if sync_out else 0
    skipped = int(sync_out.get("skipped_count") or 0) if sync_out else 0
    warning = extract_truncation_warning(result.stdout or "")
    # 【R244 2026-12-18】用户「加回收藏」→ 自动清 gone_at（重新回到主卷）。
    # 采集侧的 seen_aweme_ids 是唯一权威信号（抖音 md 是档案，取消收藏不删 md；
    # 采集侧还会因账本命中跳过重新收藏的条目，宿主从文件系统拿不到收藏夹现状）。
    # 纯增量恢复：只清 gone_at，不动四态/归卷/摘要。
    restored_gone = restore_gone_mark(sync_out)

    if result.returncode != 0:
        human = humanize(tail)
        alert(human, tech=tail)
        cloud_report({"kind": "sync", "status": "failed", "message": human,
                      "tech": tail[:500], "promoted_count": 0, "skipped_count": 0})
    else:
        titles = new_item_titles(result.stdout or "")
        if warning:
            human = f"同步成功，但有提醒：{humanize(warning)}"
            status = "truncated"
            alert(humanize(warning), tech=warning)
        else:
            human = f"同步成功：新增接入 {promoted} 条新收藏，跳过 {skipped} 条（之前已整理过，不重复处理）。"
            status = "ok"
        if restored_gone:
            human += f" 另有 {len(restored_gone)} 条重新加回收藏的条目已自动恢复入卷。"
        meta = json.dumps({"new_titles": titles}, ensure_ascii=False)
        cloud_report({"kind": "sync", "status": status, "message": human,
                      "tech": tail[:500], "promoted_count": promoted,
                      "skipped_count": skipped, "meta": meta})
        # 编目补齐：本脚本绕过 knowledge.cmd，cmd_sync 里的 rebuild 不会执行。
        # 只要有新条目（promoted>0）就必须重建，否则新 md 当天不进 catalog；
        # 恢复的条目（restored>0）同理——清掉 gone_at 后要重建才能回到卷面。
        # 失败告警但不中断后续守护/复核流程——同步本身已成功，编目可下轮补。
        if promoted > 0 or restored_gone:
            try:
                rebuild_catalog()
            except Exception as exc:
                human_rebuild = f"同步成功但编目重建失败，新条目暂不可检索: {type(exc).__name__}"
                log(human_rebuild, level="error")
                alert(human_rebuild, tech=repr(exc))
    ensure_daemon()
    # 复核闭环：执行手机上做的决定 + 把新增 suspect 推上云端供下次复核
    py = str(ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe")
    for script in ("apply_review_decisions.py", "upload_review_queue.py"):
        try:
            subprocess.run([py, str(ROOT / "scripts" / script)], cwd=str(ROOT),
                           capture_output=True, timeout=300,
                           creationflags=proc_flags.HIDDEN)
        except Exception as exc:
            log(f"复核脚本 {script} 执行失败（不影响同步）: {type(exc).__name__}")
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
