#!/usr/bin/env python
"""常驻流水线：转录 → 摘要，反复推进直到全部完成。

三个设计约束
------------
1. 单实例。绑定 127.0.0.1:18735 做互斥，端口被占说明已有实例在跑，
   第二次启动直接退出。进程崩溃时 socket 由系统释放，不会留下死锁文件。
2. 持续工作。不做夜间避让（用户 2026-12-03 明确要求跑到全部完成为止）；
   与定时 automation 的并发冲突由 automation 端 transcriber_busy()
   （refresh_new_favorites.py / backfill_image_urls.py，已改 PowerShell CIM
   检测）在 automation 侧等待解决。
3. 自愈。单轮失败不退出，记录后进入下一轮；连续多轮毫无进展才退出，
   避免登录态失效时无意义地空转。

日志追加到 logs/pipeline.log，可用 tail 实时看。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

# 计划任务改用 pythonw.exe 无窗口启动后 sys.stdout 是 None，不能无条件 reconfigure。
# log() 里的 print 已有 try/except；这里不再成为整个守护的启动 blockers。
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc_flags  # noqa: E402  统一的无窗口子进程标志（CREATE_NO_WINDOW）

from core.md_report import Report, clean_title  # noqa: E402
from core import store
from core.store import FAITH_PENDING_FROM, FAITH_PENDING_WHERE  # noqa: E402  待抽检口径唯一来源
from core import store as store_mod  # noqa: E402  # Q79 app_state 读写
from core import wakeup  # noqa: E402  Q74 探活
from core.daemon_ports import DAEMON_LOCK_PORT as LOCK_PORT  # noqa: E402  端口单一来源（R264）

PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
DB = ROOT / "config" / "state" / "catalog.sqlite3"


def _ro_conn() -> sqlite3.Connection:
    """S5：只读统一入口（mode=ro + 统一 timeout）。

    守护里 count_pending_* 每轮都会调用，若走 store.connect() 每次都跑
    SCHEMA+migrate+索引检查，开销大。只读路径用只读 URI 连即可。
    """
    conn = sqlite3.connect(f"file:{Path(DB).as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "pipeline.log"
# LOCK_PORT 已从 core.daemon_ports 导入（见文件头），不再本地硬编码。

MIN_FREE_GB = 5.0          # 磁盘剩余低于此值停止流水线，防止写满系统盘
OLLAMA_HOST = "http://127.0.0.1:11434"
TRASH_DIR = ROOT / "media" / "_trash"
TRASH_KEEP_DAYS = 7        # 转录完的视频在 _trash 保留 7 天，过期归档
LAST_BACKUP_FILE = ROOT / "config" / "state" / "last_backup.txt"  # 记录上次备份日期

# 用户明确要求：不避让定时任务，流水线持续运行直至积压清零。
# 与 23:30 夜间 automation 的冲突由其包装脚本的 transcriber_busy()（已改为
# PowerShell CIM 检测）负责等待，流水线这边不做暂停。


def cleanup_trash(now: datetime) -> None:
    """把 _trash 里超过保留期的文件归档进 expired-YYYY-MM/ 子夹。

    不直接删除——系统删除防护会把进程杀掉（transcribe_batch 的教训写在
    它的 _trash 注释里）。物理清空由人工确认后批量执行，磁盘告警兜底。
    """
    if not TRASH_DIR.exists():
        return
    cutoff = time.time() - TRASH_KEEP_DAYS * 86400
    try:
        entries = [
            p for p in TRASH_DIR.iterdir()
            if p.is_file() and p.stat().st_mtime < cutoff
        ]
    except OSError:
        return
    if not entries:
        return
    expired_dir = TRASH_DIR / f"expired-{now:%Y-%m}"
    moved = 0
    try:
        expired_dir.mkdir(exist_ok=True)
        for path in entries:
            try:
                path.rename(expired_dir / path.name)
                moved += 1
            except OSError:
                pass
    except OSError:
        return
    if moved:
        log(f"_trash 归档 {moved} 个过期文件到 {expired_dir.name}（保留期 {TRASH_KEEP_DAYS} 天已过，请人工清空释放磁盘）")


_DUAL = None  # Q85：DualLogger 延迟单例（log() 首次调用时创建）


def _dual():
    global _DUAL
    if _DUAL is None:
        from core.logio import DualLogger
        _DUAL = DualLogger(LOG_FILE, step="daemon")
    return _DUAL


def log(message: str, level: str = "info", **fields) -> None:
    """同时写 stdout 和日志文件。计划任务用 pythonw 启动时没有 stdout，
    所以文件是唯一可靠的落点。
    Q85（2026-12-05）：txt 走 10MB×5 轮转；并双写 pipeline.jsonl 结构化
    行（ts/level/step/msg + 额外字段），jq 可筛。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        _dual().write(message, level=level, **fields)
    except Exception:
        # logio 不可用时退回裸追加（老行为），绝不因日志拖垮守护
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass


def count_pending_images() -> int:
    """待下载+OCR 的图文条目数。独立于转录三元组，不参与空转判定。"""
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        return int(conn.execute(
            "select count(*) from items where media_kind = 'image' "
            "and image_urls != '' and image_urls is not null "
            "and (image_ocr_status = '' or image_ocr_status is null)"
        ).fetchone()[0])
    except sqlite3.OperationalError:
        # 迁移前的老库还没有 image_ocr_status 列
        return 0
    finally:
        conn.close()


def count_pending_keyframes() -> int:
    """待关键帧 OCR 的视频。

    2026-12-08：口径必须与 generate_video_keyframes.pick_items(process_all=True)
    完全一致，否则守护看到的待办数与脚本实际能捡到的条数不同 → 「无进展」死循环。

    原条件有两个错误（A17 切换后叠加成「永远 0 条」）：
      ① `coalesce(i.keep_status,'') != 'drop'`——A17 后全库 keep_status 变 drop，
         加此闸门后脚本一条都选不出来，视频帧 OCR 自 A17 起静默停摆；
         历史生产字段不作闸门（全库 426 条 core/keep + keep_status=drop 先例）。
      ② `transcript_status = 'ok'`——注释说「无语音多为音乐/壁纸，纯烧视觉调用」，
         但无口播视频恰恰是画面信息最需要补的（用户点名的吉他教学多在此列），
         把它们排除等于把最该做的挡在门外。
    改为只排除 excluded（游戏/硬推销不进知识库，不为它们烧 GPU）。
    """
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        return int(conn.execute(
            """
            select count(*) from items i
            where i.media_kind = 'video'
              and i.decision_layer != 'excluded'
              and (i.keyframe_status = '' or i.keyframe_status is null)
            """
        ).fetchone()[0])
    except sqlite3.OperationalError:
        return 0  # 老库没有 keyframe_status 列
    finally:
        conn.close()


def count_pending_faith() -> int:
    """待忠实度抽检的摘要。口径必须与 scripts/faithfulness_check.py 的
    pending_count()/pick() 完全一致，否则守护永远等不到「抽检清零」。

    口径（2026-12-07 修正，A17 切生产）：
    - **按「进不进卷」筛，不再按 keep_status 筛**：core/keep 进主卷、
      review/hold 进 30 弃权卷，两者都会被用户看到，都要抽检；
      asset/excluded 不进卷，抽检无意义。
      旧口径的后果（实测）：378 条进卷摘要被算作「已完成」，
      守护永远认为抽检清零，这些摘要从不被检查。
    - 必须有可用转录（join transcripts），否则抽检脚本永远选不到这条，
      计数卡在固定值 → 守护每轮都认为还有活干 → 空转到退出为止。
    """
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
        if "faith_status" not in cols:
            return 0  # 老库没这列，抽检脚本首次运行时会自动加
        return int(conn.execute(
            f"select count(*) {FAITH_PENDING_FROM} where {FAITH_PENDING_WHERE}"
        ).fetchone()[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def count_pending_halluc() -> int:
    """待幻觉补扫的转录（Q61，2026-12-05 接入）。口径与 detect_hallucination.py
    rescan 的「未检」分支一致：status ok + 有正文 + halluc_status 为空。
    clean 的重审不计入（避免守护每轮都认为有活干而空转）。"""
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
        if "halluc_status" not in cols:
            return 0
        return int(conn.execute(
            """
            select count(*) from transcripts
            where status = 'ok' and chars > 0
              and (halluc_status = '' or halluc_status is null)
            """
        ).fetchone()[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def needs_rebuild_flag() -> bool:
    """Q79：复核裁决后置位的卷重建标记（app_state.needs_rebuild）。"""
    if not DB.exists():
        return False
    conn = _ro_conn()
    try:
        return store_mod.get_app_state(conn, "needs_rebuild") is not None
    except sqlite3.OperationalError:
        return False  # app_state 表尚未迁移时按无标记处理
    finally:
        conn.close()


def clear_rebuild_flag() -> None:
    # S5：写路径走 store.connect() 的迁移/PRAGMA 统一入口。
    # 迁移异常在 with 入口抛出（不被下面的降级分支吞）——库版本已对齐，
    # 真出迁移失败应显式暴露，而不是静默写坏。
    with store.connect(Path(DB)) as conn:
        try:
            conn.execute("delete from app_state where key='needs_rebuild'")
        except sqlite3.OperationalError:
            pass   # app_state 表尚未迁移时按无标记处理（历史降级）


# 收工空转保护（2026-12-10）：待办全 0 时，收工分支原本每轮都重建 67 卷 +
# 11.4MB 预览（pipeline.log 累积 569 轮），由计划任务每 5 分钟拉起周而复始。
# 用「内容签名」门禁：库里影响卷的字段 + 库外分类缓存的 hash 没变，就跳过重建
# 直接退出。签名存库外独立文件——若存进 app_state 表，写入签名本身会改变库
# dump → 签名自指，永远不相等。fail-safe：算不出签名时按「变了」处理（重建）。
VOLUME_SIGNATURE_FILE = ROOT / "config" / "state" / ".last_volume_signature"


def volume_content_signature() -> str:
    """影响 ima 卷内容的输入签名：库全表 dump + 分类缓存。

    dump 里 app_state 的 topic_overview:* 是综述卷正文（卷内容输入），必须计入；
    只剔除 needs_rebuild 这一个键的 INSERT 行（写/清标记本身不应改变签名，
    自指；且由调用方单独判断）。签名存库外文件，不进 dump。
    覆盖库外缓存：model_classify.json / human_classify.json 改了会换卷归属，
    但它们不在库 dump 里，必须单独计入，否则缓存变化会被误判为「无变化」。
    """
    h = hashlib.sha256()
    if DB.exists():
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            for line in conn.iterdump():
                # app_state 里两类键要区别对待：
                # - topic_overview:* 存着综述卷正文，是卷内容输入，必须计入；
                # - needs_rebuild 是重建标记，写/清它本身不应改变签名（自指），
                #   且它由调用方单独判断。只剔除这一个键的 INSERT 行。
                if line.startswith('INSERT INTO "app_state"') and "'needs_rebuild'" in line:
                    continue
                h.update(line.encode("utf-8", "replace"))
        finally:
            conn.close()
    else:
        h.update(b"NO_DB")
    for name in ("model_classify.json", "human_classify.json"):
        p = ROOT / "config" / "state" / name
        if p.exists():
            h.update(p.read_bytes())
        else:
            h.update(name.encode())  # 文件缺失也是确定状态，不能与空文件混淆
    return h.hexdigest()


def volume_signature_unchanged() -> bool:
    """本轮卷内容输入是否与上次成功重建一致（且无待处理的重建标记）。"""
    if needs_rebuild_flag():
        return False  # Q79 复核裁决等置位：必须重建，不能跳
    try:
        cur = volume_content_signature()
    except Exception:  # noqa: BLE001 — 签名算不出来就按「变了」重建（fail-safe）
        return False
    if not VOLUME_SIGNATURE_FILE.exists():
        return False  # 首次运行：没有基线，重建一次并落签名
    try:
        return VOLUME_SIGNATURE_FILE.read_text(encoding="utf-8").strip() == cur
    except OSError:
        return False


def record_volume_signature() -> None:
    """重建成功后落签名基线（库外文件，先写临时再替换，避免半截写入）。"""
    try:
        cur = volume_content_signature()
        tmp = VOLUME_SIGNATURE_FILE.with_suffix(".tmp")
        tmp.write_text(cur, encoding="utf-8")
        tmp.replace(VOLUME_SIGNATURE_FILE)
    except Exception as exc:  # noqa: BLE001 — 签名落盘失败不影响重建本身
        log(f"⚠ 卷签名落盘失败（下轮会多重建一次，无数据风险）：{exc}")


def auto_deliver_enabled() -> bool:
    """Q99：守护是否自动投递到 ima（config/settings.py 的 ima.auto_deliver）。

    默认 false——ima 没有删除接口，投错只能改名不能删。用户明确要求
    「我要确认本地无误再进 ima」，所以这个开关必须由用户显式打开，
    守护不替用户做不可逆操作的授权。
    """
    try:
        from config.settings import load_settings
        return bool(load_settings().ima_auto_deliver)
    except Exception:  # noqa: BLE001 — 配置读不到就按「不投」处理
        return False


def rebuild_briefs() -> bool:
    """刷新 01-每日简报 / 02-每周简报 / 03-知识库画像 三个聚合卷。

    R20（2026-12-06）：守护此前**从不调用 build_briefing**，这三个卷只在
    手工跑一次时生成 —— 库里的统计变了（摘要数、keep/drop、主题分布），
    画像卷还停在旧值，投进 ima 后跟分类卷勾稽不上（实测画像写「已生成
    摘要 2367」，库里已是 2359）。ima 不能删，投错的旧数字收不回来。

    **必须排在 build_kb 之前**：build_kb 投递时会顺带把这三个文件投出去
    （Q110 批次 F），顺序反了就投出上一版简报。

    纯 SQL、秒级、无 LLM。失败只告警，不阻塞卷重建与投递。
    """
    rc = call("build_briefing.py", "--all")
    if rc != 0:
        log("⚠ 简报/画像刷新失败（详见 logs/child-build_briefing.log），"
            "本次沿用上一版；交付前请手动跑 build_briefing.py --all")
        return False
    return True


def refresh_preview() -> bool:
    """重建 docs/kb-preview/index.html（投递前人工确认的唯一入口）。

    R25（2026-12-06）：此前守护**从不调用 build_preview** —— 预览页只在手工
    执行时生成。守护夜间重建卷之后，预览还停在上一版：用户打开看到的
    不是待投递的内容，人工确认这一步就失去了意义（ima 不可删，投出去
    的错误内容收不回来）。纯本地渲染、秒级，失败只告警。
    """
    rc = call("build_preview.py")
    if rc != 0:
        log("⚠ 预览页重建失败（详见 logs/child-build_preview.log），"
            "人工确认前请手动跑 build_preview.py")
        return False
    return True


def refresh_obsidian_mirror() -> bool:
    """重建 Obsidian 10-知识库 镜像（R275，2026-12-20 用户拍板）。

    此前守护只重建 ima-export 卷 + 预览页，从不生成 Obsidian 镜像 ——
    导致用户在 Obsidian 里搜不到新投的公众号文章，体验与抖音条目不一致。
    镜像是只读渲染（build_obsidian.py --incremental 只写变化条目，不碰
    00-收件箱/90-模板/.obsidian），秒级；失败只告警，不阻断主流程。
    开关：config.json inputs.auto_mirror=false 可关，默认开。
    """
    try:
        import json as _json
        _cfg = _json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        if (_cfg.get("inputs", {}).get("auto_mirror", True)) is False:
            return False
    except Exception:
        pass  # 读不到配置时按默认开处理
    rc = call("build_obsidian.py", "--incremental")
    if rc != 0:
        log("⚠ Obsidian 镜像重建失败（详见 logs/child-build_obsidian.log），"
            "手动补跑 build_obsidian.py --incremental")
        return False
    return True


def _inbox_has_notes() -> bool:
    """收件箱里有没有待处理的 .md/.txt（快速文件检查，零库操作）。"""
    try:
        import json as _json
        cfg = _json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        inp = cfg.get("inputs", {})
        vault = Path(inp.get("vault") or r"F:\Obsidian仓库")
        names = inp.get("dir_names", {}).get("obsidian", ["00-收件箱", "Obsidian收件箱"])
        exts = {".md", ".txt", ".markdown"}
        for name in names:
            d = vault / name
            if d.is_dir() and any(
                p.is_file() and p.suffix.lower() in exts and not p.name.startswith(".")
                for p in d.rglob("*")
            ):
                return True
    except Exception:
        pass
    return False


def process_local_inbox() -> bool:
    """扫描 Obsidian 收件箱 → 入库 → 图片归位 → 清理（R275，2026-12-20 用户拍板）。

    手机投的公众号文章由 WeChat Obsync 直接落进 `00-收件箱`。此前守护**不碰**
    本地收件箱（只有 R273 云端 ima 路径会入库），导致文章停在收件箱、要人工
    收网。本函数补上完整链路：

      1. 检测到收件箱有 .md/.txt → 写临时配置只扫收件箱根（避开 7.92GB 全量慢扫）
      2. collect_inputs.py --config 临时配置 --apply --no-enrich → manifest
      3. ingest_sources.py manifest → 入库（uid 幂等，重复跑安全）
      4. clean_ingested_inbox.py --apply：已入库文件的图片归位 + 送回收站

    截图/文字走百度网盘同步空间，仍由夜间维护全量收网处理（不在本函数范围）。
    开关：config.json inputs.auto_inbox=false 可关，默认开。
    失败只告警，不阻断主流程（清理脚本自身有多重安全判据）。
    """
    try:
        import json as _json
        _cfg = _json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        if (_cfg.get("inputs", {}).get("auto_inbox", True)) is False:
            return False
    except Exception:
        pass

    if not _inbox_has_notes():
        return False  # 收件箱空，零开销返回

    log("收件箱有新内容，执行入库 + 图片归位 + 清理")
    vault = None
    try:
        import json as _json
        cfg = _json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        vault = (cfg.get("inputs", {}) or {}).get("vault") or r"F:\Obsidian仓库"
    except Exception:
        pass
    tmp_cfg = ROOT / "config" / "state" / "_daemon_inbox_config.json"
    tmp_manifest = ROOT / "config" / "state" / "_daemon_inbox_manifest.json"
    try:
        tmp_cfg.write_text(
            _json.dumps({"inputs": {"input_dir": ".", "roots": [
                {"path": vault, "input_dir": "."}]}}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as _exc:  # noqa: BLE001
        log(f"⚠ 收件箱临时配置写入失败：{_exc}")
        return False

    # 入库（只扫收件箱根，快）
    rc = call("collect_inputs.py", "--config", str(tmp_cfg), "--no-enrich",
              "--apply", "--manifest", str(tmp_manifest))
    if rc == 0 and tmp_manifest.is_file():
        rc = call("ingest_sources.py", str(tmp_manifest))
    if rc != 0:
        log("⚠ 收件箱入库失败（详见 logs/child-collect_inputs.log / child-ingest_sources.log），下轮再试")
        return False

    # 清理（图片归位 + 已入库源文件送回收站）
    rc = call("clean_ingested_inbox.py", "--apply")
    if rc != 0:
        log("⚠ 收件箱清理失败（详见 logs/child-clean_ingested_inbox.log），下轮再试")
        return False
    return True


def deliver_to_ima() -> bool:
    """Q99：卷重建成功后把卷投到 ima。

    只在 ima.auto_deliver=true 时调用。走 build_kb.py 的同一条投递路径
    （台账、归档旧版、回读校验都在那里），不另开一套逻辑。

    失败不抛异常：投递失败由 build_kb 自己落 deadletter（Q102），
    这里只把结果返回给调用方决定要不要继续。
    """
    if not auto_deliver_enabled():
        return False
    log("ima.auto_deliver=true，开始投递到 ima…")
    # --confirm-upload：守护走的是「已授权自动投递」这条路，
    # 相当于用户对这一轮内容做了确认（开关本身就是授权）。
    rc = call("build_kb.py", "--apply", "--confirm-upload")
    if rc == 0:
        log("投递完成")
        _log_deliver_event("daemon", "投递成功", ok=True)
    else:
        log(f"⚠ 投递失败（rc={rc}，详见 logs/child-build_kb.log）；"
            "失败清单已落死信表，控制台可查")
        _log_deliver_event("daemon", f"投递失败 rc={rc}", ok=False)
    return rc == 0


def _log_deliver_event(ref: str, detail: str, *, ok: bool) -> None:
    """Q72/Q102：投递事件写 events 表，失败进死信表。"""
    if not DB.exists():
        return
    with store.connect(Path(DB)) as conn:   # S5 写路径
        try:
            store_mod.log_event(conn, "deliver", ref, detail, ok=ok)
            if not ok:
                store_mod.add_deadletter(
                    conn, uid=ref, platform="douyin", native_id=ref,
                    kind="deliver", detail=detail,
                )
        except sqlite3.OperationalError:
            pass
    # commit 由 store.connect 的 __exit__ 统一处理


def set_rebuild_flag() -> None:
    """置位卷重建标记（app_state.needs_rebuild）。

    自生长改完主题归属后要重建卷（综述卷的内容依赖主题），
    走的是 Q79 已有的同一套标记，不必另造一个。
    """
    if not DB.exists():
        return
    with store.connect(Path(DB)) as conn:   # S5 写路径
        try:
            store_mod.set_app_state(conn, "needs_rebuild", "1")
        except sqlite3.OperationalError:
            pass


def count_pending_filter() -> int:
    """待知识价值审查的条目（未转录未审 + 已转录未审的存量补审）。"""
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        return int(conn.execute(
            "select count(*) from items where (keep_status = '' or keep_status is null) "
            "and transcript_status in ('not_requested', 'ok', 'empty')"
        ).fetchone()[0])
    finally:
        conn.close()


def count_pending_llm_retry() -> int:
    """`keep_reason` 以「LLM异常」开头的条目——曾经因一次 API 失败被默认放行，
    `keep_score` 恒为 -1，之后默认 pick 只挑 `keep_status` 为空的条目，于是
    永远不会被复审。2026-12-08 实测积压 214 条（170 条在 core/keep），
    全部卡在弃权卷，原因不是内容差，是一次网络错误。
    """
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        return int(conn.execute(
            "select count(*) from items where keep_status = 'keep'"
            " and keep_reason like 'LLM异常%'"
        ).fetchone()[0])
    finally:
        conn.close()


def count_pending_topics() -> int:
    """真正还能被归属的条目（进卷 + 未归属 + 有可判信号）。

    自生长闭环的入口：新增条目落库后，这里会变成非零，守护就会
    跑一轮 topic_grow 把它归进主题，主题一变，综述卷跟着重写。

    【2026-12-10 口径统一】判据改为 in_volume_where（decision_* 四态 +
    gone_at），与 topic_grow.load_items()/assign() 的实际处理集合同源。
    原口径 keep_status in ('','keep') 是采集期快照：新收藏入库后 keep_status
    已置 keep 但 decision 尚未打标时会被计入，assign 却按 in_volume_where
    不处理它 → pending 永不归零 → 收工分支反复跑 assign 白烧 LLM。

    【R320 2026-12-24】进一步对齐 R282 信号门禁：改用
    topic_grow.pending_assignable_count()，与 assign() 的基线命中 +
    has_assignable_signal 判据同源。此前本函数只按「进卷 + 未归属」计数，
    3 条 wechatfav 无文本信号条目被 R282 阻断送 LLM 后永远停在 3，
    守护每 5 分钟刷「3 批无进展」。
    """
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        # 延迟导入：topic_grow 顶层有 sys.stdout.reconfigure，pythonw 无窗口
        # 启动时 sys.stdout 为 None，不能在守护顶层导入。
        from topic_grow import pending_assignable_count
        return int(pending_assignable_count(conn))
    except sqlite3.OperationalError:
        return 0          # 还没迁移到 schema v4，没有 topic_entries 表
    finally:
        conn.close()


# 摘要失败重试上限：唯一来源在 core/store.py（守护/看护/summarize_batch 共用）。
SUMMARY_MAX_ATTEMPTS = store.SUMMARY_MAX_ATTEMPTS


def _stage_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """(待纠错, 待摘要)——进度报告用。

    R25：不再自己写 SQL。原实现漏了 keep 过滤（946 条 drop/failed 转录
    被算成「待纠错」），控制台进度与守护实际判定长期对不上。
    """
    _, to_polish, to_summarize = count_pending()
    return int(to_polish), int(to_summarize)


def count_pending() -> tuple[int, int, int]:
    """返回 (待转录, 待纠错, 待摘要)。摘要在纠错之后跑，读到的是干净文本。

    待摘要口径与 scripts/summarize_batch.py 的 pick_rows 必须一致：
    失败重试超上限（attempts >= MAX_ATTEMPTS）的条目已落 'gave_up' 终态、
    转人工处理，不再计入——否则守护永远看到「待摘要不为 0」而反复空转。
    """
    if not DB.exists():
        return 0, 0, 0
    conn = _ro_conn()
    try:
        to_transcribe = conn.execute(
            "select count(*) from items where transcript_status = 'not_requested' "
            "and (keep_status is null or keep_status != 'drop')"
        ).fetchone()[0]
        to_polish = conn.execute(
            """
            select count(*) from transcripts t join items i on i.uid = t.uid
            where t.status = 'ok' and t.chars > 0
              and t.polish_status in ('not_requested', 'failed')
              and coalesce(i.keep_status, '') != 'drop'
        """
        ).fetchone()[0]
        to_summarize = store.count_summary_pending(conn)
        return int(to_transcribe), int(to_polish), int(to_summarize)
    finally:
        conn.close()


def count_pending_rewrite() -> int:
    """待重写摘要数（Q70：质检 suspect → 重写 → 再质检）。

    必须调 store.count_rewrites，**不能在这里另写 SQL**：
    口径一旦和 claim_rewrites 分叉，就会出现「触发器看到有活、
    子脚本却认领不到」或反过来的空转。
    """
    if not DB.exists():
        return 0
    conn = _ro_conn()
    try:
        return store.count_rewrites(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------- 健康检查


def check_disk() -> str | None:
    """磁盘剩余不足时返回告警文案。写满磁盘会让 SQLite 损坏，这是硬红线。"""
    try:
        free_gb = shutil.disk_usage(ROOT).free / 1e9
    except OSError:
        return None
    if free_gb < MIN_FREE_GB:
        return f"磁盘剩余仅 {free_gb:.1f} GB（阈值 {MIN_FREE_GB}），停止流水线防写满。先清 media/_trash/"
    return None


def check_ollama() -> str | None:
    """纠错/摘要依赖 ollama。不可达时告警，但不拦转录（转录不需要它）。"""
    try:
        urllib.request.urlopen(f"{OLLAMA_HOST}/api/tags", timeout=5)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"ollama 不可达（{exc}），纠错/摘要本轮跳过。启动方式：开始菜单打开 Ollama"


def check_login_markers() -> str | None:
    """扫最近日志找登录失效迹象。采集侧返回 login_required 说明登录态过期。"""
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    tail = text[-20000:]
    # 注意不能放"登录态"这种泛词：daemon 自己的无进展退出消息里就含它，
    # 会让之后每次启动都误报登录失效（2026-12-04 01:18 实测踩坑）。
    for marker in ("login_required", "登录已过期", "请先登录"):
        if marker in tail:
            return f"日志中出现「{marker}」，疑似抖音登录态失效。请运行 douyin.cmd login 后重启流水线"
    return None


def _wait_and_maybe_sync(seconds: float) -> bool:
    """等待 N 秒，期间低频探活；发现新收藏就同步。返回是否同步了。

    Q74（2026-12-05）：守护**不采集**（采集走 refresh_new_favorites.py，
    要开浏览器、账号级风控敏感）。所以「待办清零 → 收工」之后，新收藏
    进来没人接，要等计划任务。

    这里在等待期里分段探活：每 30 秒查一次「库里最近有没有新条目」，
    有就调 refresh_new_favorites.py 同步，然后回到主循环继续处理。

    **探活本身是轻量的**：只查库里的 last_seen，不打抖音接口。
    真正的同步动作才走浏览器——频率被间隔限制住（默认 10 分钟一次），
    不会把风控打满。
    """
    try:
        with store.connect(DB) as conn:
            if not wakeup.should_sync_now(conn, interval=SYNC_PROBE_INTERVAL):
                time.sleep(seconds)
                return False
    except Exception as exc:      # noqa: BLE001  探活失败不该影响主流程
        log(f"  ! 探活失败：{exc}")
        time.sleep(seconds)
        return False

    log("探活：库里有新条目，同步新收藏…")
    rc = call("refresh_new_favorites.py", "--max-items", "50")
    if rc != 0:
        log(f"  ! 同步失败（rc={rc}），下轮再试")
    return rc == 0


def call(script: str, *args: str) -> int:
    """每个子进程写独立日志，结束后把尾部并入主日志。

    不能把 LOG_FILE 的句柄传给子进程：Windows 下句柄会被继承链锁住，
    daemon 重启后再次 open(LOG_FILE, 'a') 就 PermissionError，子进程
    启动即失败（2026-12-03 空转 439 轮的教训）。

    2026-12-04 修复：并入主日志时只取「本次子进程新增的部分」。
    原实现读 child_log 最后 3000 字节 —— 但同一文件里堆着历次运行的
    历史输出，一旦本次输出较短（甚至为空），并进主日志的就是上几次的
    旧内容，看起来像「脚本没跑」（忠实度抽检连续几轮「无输出」就是
    这个假象）。现在用写入前的文件大小做基准，只取增量。
    """
    command = [str(PY), str(ROOT / "scripts" / script), *args]
    child_log = LOG_DIR / f"child-{Path(script).stem}.log"
    log(f"执行 {script} {' '.join(args)}（详情 logs/{child_log.name}）")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(child_log, "a", encoding="utf-8") as handle:
            handle.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} ===\n")
            handle.flush()
            # 增量起点必须取在**写完分隔行之后**：
            # 否则这行分隔符本身会被算成「本次子进程的输出」，
            # 于是「子进程零输出」永远被它遮住，rc 诊断永远不触发
            # （2026-12-05：关键帧/忠实度/纠错三个阶段连续多轮
            #  「只剩一行时间戳」，就是因为这里取错了位置）。
            offset = handle.tell()
            result = subprocess.run(
                command,
                cwd=str(ROOT),
                stdout=handle,
                stderr=subprocess.STDOUT,
                creationflags=proc_flags.HIDDEN,
                timeout=7200,
            )
        # 把「本次子进程新增的输出」并入主日志，保留可追溯性
        try:
            with open(child_log, "rb") as fh:
                fh.seek(offset)
                new_text = fh.read().decode("utf-8", errors="replace")
            lines = [ln for ln in new_text.splitlines() if ln.strip()]
            if lines:
                for line in lines[-40:]:
                    log("  | " + line)
            else:
                # 零输出必须带上 rc 和字节数：否则「脚本瞬间返回且什么都没打印」
                # 与「脚本根本没跑」在日志里长得一模一样，排查时只能靠猜
                # （2026-12-05 关键帧连续多轮「无进展」就是这个盲区耽误的）。
                log(f"  | （{script} 本次无输出，rc={result.returncode}，"
                    f"写入 {len(new_text)} 字节）")
        except OSError:
            pass
        return result.returncode
    except subprocess.TimeoutExpired:
        log(f"{script} 超过 2 小时被强制结束")
        return 1
    except Exception as exc:  # 任何异常都不该中断常驻循环
        log(f"{script} 异常 {type(exc).__name__}: {exc}")
        return 1


def acquire_lock() -> socket.socket | None:
    """绑定 18735 做单实例互斥。拿不到就说明已有实例在跑。

    关键：Windows 上不能设 SO_REUSEADDR。
    Windows 的 SO_REUSEADDR 语义和 POSIX 不同——它允许新 socket
    抢占已被其他 socket 监听的地址（POSIX 只对 TIME_WAIT 生效）。
    实测：设了它，第二个守护进程 bind 18735 依然成功，
    两个实例同时跑、互相抢数据库写锁、互相 kill 对方的工作。
    不设它，bind 在端口被占时必然失败，互斥才真正成立。
    """
    guard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        guard.bind(("127.0.0.1", LOCK_PORT))
        guard.listen(1)
        return guard
    except OSError:
        guard.close()
        return None


def maybe_daily_backup(now: datetime) -> None:
    """每天第一轮做一次数据库快照（backup_db.py 在线备份，并发安全）。"""
    today = f"{now:%Y-%m-%d}"
    try:
        if LAST_BACKUP_FILE.exists() and LAST_BACKUP_FILE.read_text(
            encoding="utf-8"
        ).strip() == today:
            return
        LAST_BACKUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        rc = call("backup_db.py")
        if rc == 0:
            LAST_BACKUP_FILE.write_text(today, encoding="utf-8")
            log(f"数据库每日快照完成（{today}）")
        else:
            log("⚠ 数据库备份失败（详见上方输出），明天重试")
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ 数据库备份异常：{exc}")


PROGRESS_REPORT = ROOT / "output" / "流水线进度报告.md"   # 每轮覆盖更新
# Q74：探活间隔（秒）。10 分钟一次——太频繁会打满抖音风控，
# 太稀疏就跟没探一样（计划任务本身是一天一次）。
SYNC_PROBE_INTERVAL = 600
REPORT_FAILED_LIMIT = 80   # 清单最多列多少条失败，超出只给总数
SELFCHECK_SCRIPT = ROOT / "scripts" / "selfcheck.py"
SELFCHECK_LOG = LOG_DIR / "selfcheck.log"


def run_selfcheck() -> str | None:
    """每轮跑一次项目自检（口径一致性 / 状态机 / 数值边界 / 互斥语义）。

    为什么放进守护：口径不一致是本项目最隐蔽的 bug 类型——
    守护以为还有活干、脚本却选不到那批数据，于是空转到退出为止。
    把自检挂进主循环，等于给「口径漂移」装了个自动报警器。

    只读，不改任何数据状态；失败只记录，不影响流水线继续跑。

    E5（2026-12-16）：跑 --fast 快模式（selfcheck.py 的 A+B+E 口径漂移守卫）。
    覆盖索引到位前 pending_counts 单次 42s、全量自检 18 分钟，守护 180s
    超时每轮被跳过；快模式实测 58s，真正每轮生效。全量仍由 patrol 覆盖。
    """
    if not SELFCHECK_SCRIPT.exists():
        return None
    try:
        # E5（2026-12-16）：守护每轮自检改跑 --fast（A+B+E 口径漂移守卫）。
        # 全量自检 18 分钟远超 180s 上限 → 每轮超时被跳过、形同虚设；
        # 快模式实测 58s，真正每轮生效。静态守卫（排版/源码/嵌套 pytest）
        # 由 patrol 的 600s 全量覆盖，不占守护轮次。
        proc = subprocess.run(
            [str(PY), str(SELFCHECK_SCRIPT), "--fast"],
            cwd=str(ROOT), capture_output=True, timeout=180,
            creationflags=proc_flags.HIDDEN,
        )
        out = (proc.stdout or b"").decode("utf-8", errors="ignore")
        err = (proc.stderr or b"").decode("utf-8", errors="ignore")
        try:
            with SELFCHECK_LOG.open("a", encoding="utf-8") as fh:
                fh.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} ===\n")
                fh.write(out)
                if err.strip():
                    fh.write(err)
        except OSError:
            pass
        if proc.returncode == 0:
            summary = ""
            for line in out.splitlines():
                if line.startswith("合计"):
                    summary = line.strip()
                    break
            return f"自检通过（{summary}）"
        fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("✗")]
        detail = "；".join(fails[:3]) or f"rc={proc.returncode}"
        return f"自检未通过：{detail}"
    except subprocess.TimeoutExpired:
        return "自检超时（>180s）"
    except Exception as exc:  # noqa: BLE001
        return f"自检异常：{type(exc).__name__}: {exc}"


def write_progress_report(round_no: int) -> None:
    """每轮结束把成功/失败/待办快照落盘——中途取消也有清单可看。

    覆盖式更新（不是追加），始终反映最新一轮的状态；
    全量历史在 logs/pipeline.log，最终清单由 final_report.py 出。

    排版走 core.md_report 的统一规范：报告开头有更新时间与一句话结论，
    失败清单清洗掉 hashtag 噪声，手机上能直接看。
    """
    try:
        conn = _ro_conn()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "select transcript_status, count(*) from items group by transcript_status"
        )
        item_stats = dict(cur.fetchall())
        cur.execute(
            """select t.uid, t.error, i.title, i.author, length(t.text) as chars,
                      i.transcript_status
               from transcripts t join items i on i.uid = t.uid
               where t.status = 'failed'
                 -- filtered = 已被价值过滤剔除（购物/娱乐），不是失败，
                 -- 不该出现在失败清单里吓人（实测 415 条全属此类）
                 and i.transcript_status != 'filtered'
               order by t.uid limit ?""",
            (REPORT_FAILED_LIMIT,),
        )
        failed_rows = cur.fetchall()
        cur.execute(
            """select count(*) from transcripts t join items i on i.uid = t.uid
               where t.status = 'failed' and i.transcript_status != 'filtered'"""
        )
        failed_total = cur.fetchone()[0]
        cur.execute("select coalesce(sum(chars),0) from transcripts where status='ok'")
        total_chars = cur.fetchone()[0]
        to_polish, to_summarize = _stage_counts(conn)
        to_rewrite = store.count_rewrites(conn)
        conn.close()

        ok = item_stats.get("ok", 0)
        empty = item_stats.get("empty", 0)
        skipped = item_stats.get("skipped_no_video", 0)
        filtered = item_stats.get("filtered", 0)
        failed = item_stats.get("failed", 0)
        pending = item_stats.get("not_requested", 0)
        processed = ok + empty + skipped
        pending_all = (pending + to_polish + to_summarize + to_rewrite
                       + count_pending_images() + count_pending_keyframes()
                       + count_pending_faith())

        rep = Report(
            "流水线进度报告",
            summary=(f"待办 {pending_all} 条｜已转录 {processed} 条"
                     f"（{total_chars} 字）｜价值过滤剔除 {filtered} 条"
                     f"｜失败待重试 {failed_total} 条"),
        )
        rep.h2("总览")
        rep.table(
            ["环节", "数量", "说明"],
            [
                ["已转录", f"{ok} 条", f"共 {total_chars} 字"],
                ["无语音", f"{empty} 条", "纯音乐/无人声，已排除"],
                ["无视频", f"{skipped} 条", "图文/图集"],
                ["价值过滤剔除", f"{filtered} 条", "购物/娱乐/低价值，不进知识库"],
                ["待转录", f"{pending} 条", f"含标记失败 {failed} 条"],
                ["待纠错", f"{to_polish} 条", "模型改写正文"],
                ["待摘要", f"{to_summarize} 条", "写索引卡片"],
                ["待重写", f"{to_rewrite} 条", "摘要被判可疑，用纠错后正文重写"],
                ["待图片OCR", f"{count_pending_images()} 条", "图集文字"],
                ["待关键帧", f"{count_pending_keyframes()} 条", "视频画面补信息"],
                ["待忠实度抽检", f"{count_pending_faith()} 条", "全量校验（单轮上限 200）"],
            ],
        )

        rep.h2("失败清单（可重试，守护每波自动重置重跑）")
        if failed_rows:
            rows = []
            for row in failed_rows:
                rows.append([
                    clean_title(row["title"] or ""),
                    (row["author"] or "")[:20],
                    (row["error"] or "")[:70],
                ])
            rep.table(["标题", "作者", "原因"], rows)
            if failed_total > len(failed_rows):
                rep.para(f"共 {failed_total} 条失败，上面只列了前 {len(failed_rows)} 条。")
        else:
            rep.para("当前无失败条目 ✅")

        rep.h2("日志索引")
        rep.bullets([
            "主日志：`logs/pipeline.log`",
            "转录：`logs/child-transcribe_batch.log`｜纠错：`logs/child-polish_transcript.log`",
            "摘要：`logs/child-summarize_batch.log`｜知识库：`logs/child-build_kb.log`",
            "看护：`logs/supervisor.log`｜自检：`logs/selfcheck.log`",
        ])
        rep.next_steps([
            "在手机面板的「待复核」页处理质检存疑条目",
            "全部加工完成后手动跑一次 `build_kb.py --export` 重建知识库卷",
        ])
        rep.write(PROGRESS_REPORT)
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ 进度报告写入失败：{exc}")


def diagnose_stall() -> str | None:
    """停滞归因：返回「硬故障原因」，None = 没有硬故障。

    硬故障只有两类（都需要人工介入）：
      1. 登录态失效——采集侧返回 login_required 等标记；
      2. 磁盘红线——剩余空间不足，继续跑会写满盘导致 SQLite 损坏。

    其余停滞（个别条目反复失败、某个阶段卡在少数坏数据上）都不算硬故障：
    退出只会让整条流水线停摆，代价远大于继续跑。
    """
    return check_disk() or check_login_markers()


# ── 大批次兜底采集窗口（2026-12-12 任务合并）────────────────────────────
# 原 DouyinKB_RefreshNewFavorites 计划任务（每天 12:30/21:30 跑
# refresh_new_favorites.py --max-items 300）并入守护：任务计划程序收敛为
# 每 5 分钟的守护拉起 + 登录自启的控制台两个任务。
# - 上一轮批处理超 5 分钟占着单实例锁导致窗口错过时，60 分钟宽限期内
#   下一轮补跑；
# - 标记文件 config/state/.last_big_refresh 保证每窗口每天只跑一次，
#   与原计划任务「到点跑一次、失败不重试」的语义一致；
# - 先写标记再执行：跑一半崩溃也不会在同一窗口反复重跑。
BIG_REFRESH_WINDOWS = ((12, 30), (21, 30))
BIG_REFRESH_GRACE_MIN = 60
BIG_REFRESH_MARKER = ROOT / "config" / "state" / ".last_big_refresh"


def big_refresh_marker_matches(marker: str, key: str, today: str) -> bool:
    """开机总入口成功后写 `YYYY-MM-DD-all`，抑制当天全部兜底窗口。

    R276（2026-12-21）：开机采集已拉过抖音，若还按旧口径比较单个窗口
    key，12:30 / 21:30 会再各拉一遍。哨兵值只由 startup_collect_all.py
    在抖音采集成功后写，失败时不写，兜底窗口仍可补。
    """
    marker = (marker or "").strip()
    return marker == key or marker == f"{today}-all"


def maybe_big_refresh() -> None:
    now = datetime.now()
    for hh, mm in BIG_REFRESH_WINDOWS:
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        end = start + timedelta(minutes=BIG_REFRESH_GRACE_MIN)
        if not (start <= now <= end):
            continue
        key = f"{now:%Y-%m-%d}-{hh:02d}{mm:02d}"
        try:
            if BIG_REFRESH_MARKER.exists() and big_refresh_marker_matches(
                    BIG_REFRESH_MARKER.read_text(encoding="utf-8"), key,
                    f"{now:%Y-%m-%d}"):
                return
        except OSError:
            pass
        tmp = BIG_REFRESH_MARKER.with_suffix(".tmp")
        tmp.write_text(key, encoding="utf-8")
        tmp.replace(BIG_REFRESH_MARKER)
        log(f"兜底采集窗口 {hh:02d}:{mm:02d}"
            f"（原 RefreshNewFavorites 任务职责），大批次同步…")
        rc = call("refresh_new_favorites.py", "--max-items", "300")
        log(f"兜底采集完成 rc={rc}")
        return


# ── B站收藏采集（2026-12-13）─────────────────────────────────────────────
# 用户拍板「B站挂进现有守护」，但守护每 5 分钟一轮、B站拉全量约 15 分钟，
# 若每轮都跑会拖垮抖音主流程。故照抄 maybe_big_refresh 的「每日窗口 + 标记
# 文件」范式：每天 23:00 一次、60 分钟宽限、先写标记再跑（崩溃不重复）。
# 凭证失效时 bilibili_import 的 nav 校验抛错（不会弹扫码），call 内 try/except
# 记日志后守护继续，不影响抖音。
BILI_REFRESH_WINDOW = (23, 0)
BILI_REFRESH_GRACE_MIN = 60
BILI_REFRESH_MARKER = ROOT / "config" / "state" / ".last_bili_refresh"


def maybe_bili_refresh() -> None:
    hh, mm = BILI_REFRESH_WINDOW
    now = datetime.now()
    start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    end = start + timedelta(minutes=BILI_REFRESH_GRACE_MIN)
    if not (start <= now <= end):
        return
    key = f"{now:%Y-%m-%d}"
    try:
        if BILI_REFRESH_MARKER.exists() and \
                BILI_REFRESH_MARKER.read_text(encoding="utf-8").strip() == key:
            return
    except OSError:
        pass
    tmp = BILI_REFRESH_MARKER.with_suffix(".tmp")
    tmp.write_text(key, encoding="utf-8")
    tmp.replace(BILI_REFRESH_MARKER)
    log(f"B站采集窗口 {hh:02d}:{mm:02d}（每日一次），拉取收藏…")
    rc = call("bilibili_import.py", "--favorites", "600")
    log(f"B站采集完成 rc={rc}（详情 logs/child-bilibili_import.log）")


# ── 夜间维护（2026-12-20：原 DouyinKB_NightlyMaintenance 任务并入守护）────
# 三个定时任务合并为二：控制台保持独立；夜间维护的 5 步（全量收网 → 补正文
# → 备份 → 轮转预览 → 全量自检）改为守护每日窗口触发一次。
# 照抄 maybe_big_refresh 的「每日窗口 + 标记文件」范式：
# - 21:00 起 180 分钟宽限，覆盖「电脑白天关机、晚上开机」的场景；
# - 标记 config/state/.last_nightly_maintenance 保证每天只跑一次；
# - 先写标记再执行：跑一半崩溃也不会在同一天反复重跑；
# - 以独立进程派生，失败/超时不阻塞守护主循环（与原独立任务同等失败隔离）。
#   注：nightly 与守护并发跑是合并前的既有状态（两个独立任务本就同时存在），
#   catalog 为 WAL 模式，不引入新的并发写风险。
# - 开关 config.json inputs.auto_nightly=false 可关，默认开。
NIGHTLY_WINDOW = (21, 0)
NIGHTLY_GRACE_MIN = 180
NIGHTLY_MARKER = ROOT / "config" / "state" / ".last_nightly_maintenance"


def maybe_nightly_maintenance() -> None:
    try:
        import json as _json
        _cfg = _json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        if (_cfg.get("inputs", {}).get("auto_nightly", True)) is False:
            return
    except Exception:
        pass
    hh, mm = NIGHTLY_WINDOW
    now = datetime.now()
    start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    end = start + timedelta(minutes=NIGHTLY_GRACE_MIN)
    if not (start <= now <= end):
        return
    key = f"{now:%Y-%m-%d}"
    try:
        if NIGHTLY_MARKER.exists() and \
                NIGHTLY_MARKER.read_text(encoding="utf-8").strip() == key:
            return
    except OSError:
        pass
    tmp = NIGHTLY_MARKER.with_suffix(".tmp")
    tmp.write_text(key, encoding="utf-8")
    tmp.replace(NIGHTLY_MARKER)
    log(f"夜间维护窗口 {hh:02d}:{mm:02d}（原 NightlyMaintenance 任务职责），派生独立进程…")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        out = open(LOG_DIR / "child-nightly_maintenance.log", "a", encoding="utf-8")
        try:
            proc_flags.popen(
                [str(PY), str(ROOT / "scripts" / "nightly_maintenance.py")],
                cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, close_fds=True,
            )
        finally:
            out.close()
        log("夜间维护已派生（详情 logs/child-nightly_maintenance.log）")
    except Exception as exc:  # noqa: BLE001 — 失败只告警，不中断守护
        log(f"⚠ 夜间维护派生失败：{type(exc).__name__}: {exc}")


# ── 云端收件箱（ima 笔记本 → 本地，2026-12-20）──────────────────────────
# 用户的现实约束：**电脑白天关机**，但想「手机随时随地把内容存进知识库」。
# 手机端把内容存进 ima 笔记本（ima App / 微信小程序「ima知识库」都能存），
# 电脑开机后这里把笔记本里的笔记拉回收件箱，再由既有入库链落库。
#
# 为什么用 OpenAPI 而不是 MCP：MCP 需要 WorkBuddy 注入的加密 token，
# 守护进程读不到；OpenAPI 用 ~/.config/ima/ 下的本地凭据即可，
# **不依赖 WorkBuddy 在跑**（实测回环：写入 → export_note → 下载命中）。
# 为什么是「笔记本」而不是「知识库」：知识库侧在本项目里是**输出端**
# （55 个卷投过去），且 OpenAPI 读不到它的条目正文（实测 export 全 404）。
def pull_ima_inbox_if_any() -> int:
    """拉取 ima 笔记本里有、而本地还没有的内容。

    返回**新增条数**（0 = 没有新内容，不触发后续入库，避免每轮白跑）。
    任何异常都抛给调用方兜住——云端不可用不该拖垮抖音主流程。
    """
    import pull_ima_inbox as pii  # 延迟导入：模块缺失时不影响守护启动

    before = _count_inbox_files(pii.INBOX_DIR)
    rc = call("pull_ima_inbox.py", "--apply")
    if rc != 0:
        log(f"  ! 云端收件箱拉取 rc={rc}（详情 logs/child-pull_ima_inbox.log）")
        return 0
    after = _count_inbox_files(pii.INBOX_DIR)
    return max(0, after - before)


def _count_inbox_files(inbox: Path) -> int:
    """收件箱里 ima-*.md 的数量（用于判断本轮是否真有新增）。"""
    try:
        return sum(1 for _ in inbox.glob("ima-*.md"))
    except OSError:
        return 0


def run(args: argparse.Namespace) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    guard = acquire_lock()
    if guard is None:
        log("已有实例在运行（端口 18735 被占用），本次退出")
        return 0

    os.environ.setdefault("DOUYIN_FAVORITES_PROFILE_DIR", str(ROOT / "profile"))
    os.environ.setdefault("HF_HUB_CACHE", str(ROOT / "models"))
    # Q64：离线开关统一到 core.offline
    from core.offline import apply_offline
    apply_offline()

    log("=" * 60)
    log("常驻流水线启动")
    # Q83（2026-12-05）：启动打印生效配置（config/settings.py 单一入口），
    # 配置坏键当场可见，不再等到半夜行为不对才排查
    try:
        from config.settings import load_settings
        _s = load_settings()
        log(f"生效配置：mode={_s.mode} "
            f"transcription={_s.transcription_provider}/{_s.transcription_whisper_model} "
            f"sync.max_items={_s.sync_max_items} enrich.plan_limit={_s.enrich_plan_limit} "
            f"notification.enabled={_s.notification_enabled} "
            f"knowledge_dir={_s.knowledge_dir}")
        _problems = _s.validate()
        if _problems:
            log("⚠ 配置校验警告：" + "；".join(_problems))
    except Exception as _exc:  # noqa: BLE001 — 配置读取失败不拦启动
        log(f"⚠ 配置加载失败（{_exc}），沿用脚本内默认值")
    stall_rounds = 0
    # 任务合并（2026-12-12）：12:30/21:30 兜底采集并入守护，见 maybe_big_refresh。
    # 兜底失败只记日志，不拦本轮流水线主流程。
    try:
        maybe_big_refresh()
    except Exception as _exc:  # noqa: BLE001
        log(f"⚠ 兜底采集窗口检查失败：{_exc}")
    try:
        maybe_bili_refresh()
    except Exception as _exc:  # noqa: BLE001
        log(f"⚠ B站采集窗口检查失败：{_exc}")
    try:
        maybe_nightly_maintenance()
    except Exception as _exc:  # noqa: BLE001
        log(f"⚠ 夜间维护窗口检查失败：{_exc}")
    round_no = 0

    while True:
        now = datetime.now()

        # 任务合并（2026-12-12）补丁：窗口检查不能只在循环外调一次。
        # 守护有活时会在 while 里连续处理多轮（大批新收藏能跑几小时），
        # 期间跨过 12:30/21:30 窗口且宽限耗尽的话，当天兜底采集就漏了——
        # 原计划任务是无条件到点触发。每轮开头补检一次：幂等（标记文件
        # 去重）、毫秒级开销（一次时间比较 + 一次文件读）。
        try:
            maybe_big_refresh()
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ 兜底采集窗口检查失败（不影响本轮）：{_exc}")
        try:
            maybe_bili_refresh()
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ B站采集窗口检查失败（不影响本轮）：{_exc}")
        try:
            maybe_nightly_maintenance()
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ 夜间维护窗口检查失败（不影响本轮）：{_exc}")

        # 健康检查：磁盘是硬红线，登录失效继续跑只会空转，都直接停
        cleanup_trash(now)
        maybe_daily_backup(now)
        alert = check_disk() or check_login_markers()
        if alert:
            log(f"⚠ 告警：{alert}")
            guard.close()
            return 1

        # R275：本地收件箱（Obsync 投的公众号文章）入库 + 图片归位 + 清理。
        # 放在计数之前：新投的内容必须先落库，否则本轮计数看不到它们、会误判
        # 「全部加工完成」而收工。收件箱空时零开销返回。
        try:
            process_local_inbox()
        except Exception as _exc:  # noqa: BLE001 不影响主流程
            log(f"⚠ 本地收件箱处理失败（不影响主流程）：{_exc}")

        # R30：富化队列僵尸行收尾（零 LLM、单条 UPDATE）。enrich_queue 没有
        # 消费方，status 里的 enrich_pending 只能靠这里同步；失败不影响主流程。
        try:
            with store_mod.connect(DB) as _conn:
                _closed = store_mod.close_finished_enrich(_conn)
                if _closed:
                    log(f"富化队列收尾 {_closed} 条（已有正文 / 已判 drop）")
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ 富化队列收尾失败（不影响主流程）：{_exc}")

        # R74：失效条目的重写标记收尾（零 LLM、单条 UPDATE）。条目取消收藏
        # （gone_at）或被排除后，needs_rewrite 残留会永远挂在质量页待办上，
        # 而 claim_rewrites 按进卷口径永不认领——假待办。失败不影响主流程。
        try:
            with store_mod.connect(DB) as _conn:
                _pruned = store_mod.prune_stale_needs_rewrite(_conn)
                if _pruned:
                    log(f"待重写标记收尾 {_pruned} 条（条目已不进卷，重写无意义）")
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ 待重写标记收尾失败（不影响主流程）：{_exc}")

        # R273：云端收件箱 → 本地。用户的现实约束是**电脑白天关机**，
        # 但想「手机随时随地存进知识库」——手机把内容存进 ima 笔记本，
        # 电脑开机后这里把它拉回收件箱，再由既有入库链接管。
        # 为什么放在「每轮计数之前」：新拉下来的条目必须先落库，
        # 否则本轮的待办计数看不到它们，会误判「全部加工完成」而收工。
        # 只在**有新增**时才继续跑入库（否则每轮都白跑一次 manifest）。
        try:
            _pulled = pull_ima_inbox_if_any()
            if _pulled:
                log(f"云端收件箱：ima 笔记本新增 {_pulled} 条，已落收件箱")
                _rc = call("collect_inputs.py")
                if _rc == 0:
                    _rc2 = call("ingest_sources.py",
                                "config/state/collect-manifest-latest.json")
                    if _rc2 != 0:
                        log(f"⚠ 云端收件箱入库失败（rc={_rc2}），下轮再试")
                else:
                    log(f"⚠ 生成入库清单失败（rc={_rc}），下轮再试")
        except Exception as _exc:  # noqa: BLE001
            log(f"⚠ 云端收件箱拉取失败（不影响主流程）：{_exc}")

        to_transcribe, to_polish, to_summarize = count_pending()
        to_rewrite = count_pending_rewrite()
        to_images = count_pending_images()
        to_keyframes = count_pending_keyframes()
        to_faith = count_pending_faith()
        round_no += 1
        log(f"第 {round_no} 轮：待转录 {to_transcribe} 条，待纠错 {to_polish} 条，"
            f"待摘要 {to_summarize} 条，待重写 {to_rewrite} 条，待图片OCR {to_images} 条，"
            f"待关键帧 {to_keyframes} 条，待忠实度抽检 {to_faith} 条")

        # 每轮自检：口径漂移是最隐蔽的 bug 类型，挂进主循环能自动发现
        selfcheck_msg = run_selfcheck()
        if selfcheck_msg:
            log(selfcheck_msg)

        # 幻觉补扫也必须是退出条件：它是纯规则（零 LLM），永远不会卡住，
        # 但每轮只扫 200 条。此前它不在这里 —— 新收藏一次进来 500 条时：
        # 第一轮扫 200 条、摘要 400 条；第二轮开头「其余计数都是 0」→
        # 直接退出，剩下 300 条**未经规则层检查**就当 clean 进了卷。
        # 这是质量闸门被跳过，不只是计数不好看。
        if (to_transcribe == 0 and to_polish == 0 and to_summarize == 0
                and to_rewrite == 0
                and to_images == 0 and to_keyframes == 0 and to_faith == 0
                and count_pending_halluc() == 0
                and count_pending_filter() == 0):
            # 全部加工完成：先重建卷（新字段/新OCR内容进 md），再退出。
            # 卷重建失败不阻塞退出——明天交付前还会手动重建一次兜底。
            log("全部加工完成，自动重建 ima 卷…")
            # R29：模型兜底分类。规则层判不出的条目（学区房、狗粮、公文写作）
            # 补词表也救不了，收工前让本地模型判一次，只收 ≥0.7 的高置信结果、
            # 写 config/state/model_classify.json（不入库）。它不参与退出判定：
            # 模型不在线就跳过，条目留在 21-待归类，不影响本轮收工。
            call("model_classify.py", "--limit", "200", "--apply")
            # 主题归属是**唯一不参与退出判定**的阶段（它依赖 LLM，模型不在线
            # 时会把退出条件永久卡住）。但也不能直接跳过：一轮只归 50 条，
            # 大批新收藏收尾时必然剩下一批未归属，综述卷就会缺条目。
            # 这里在收工前有界排空（最多 3 批），失败就放弃、不阻塞退出。
            # 【2026-12-10 护栏】批次间比对未归属数：若 assign 跑完没有减少，
            # 说明候选集与处理集口径分叉（如 purge 反复清掉刚写的归属），
            # 继续重试只会白烧 LLM，立即停并留痕。count_pending_topics 已统一
            # 到 in_volume_where，正常情况不会触发；这是一道独立于口径的保险。
            for _ in range(3):
                before = count_pending_topics()
                if before <= 0:
                    break
                if call("topic_grow.py", "assign", "--limit", "200") != 0:
                    log("⚠ 主题归属收尾未跑完，综述卷可能缺少部分条目")
                    break
                after = count_pending_topics()
                if after >= before:
                    log(f"⚠ 主题归属 3 批内无进展（{before}→{after}），停止重试避免白烧 LLM")
                    break
            # 收工前把综述刷新一遍（只重写条目数变过的主题，代价很低），
            # 否则最后一轮归属的结果不会进综述卷。
            call("topic_grow.py", "overview")
            # 【A17 增量断点 2026-12-07】新收藏必须打 A17 判定才能进卷：
            # build_kb 的进卷硬门槛是 core/keep + review/hold，decision 为空的
            # 新条目会被静默过滤、永远到不了 ima。这里在收工重建卷之前补打标。
            # --only-unmarked 只碰 policy_version 为空的新条目，不覆盖存量
            # 3387 条（含 A17 复核结论），无新条目时脚本静默跳过、零副作用。
            # 位置在转录/摘要/OCR 全部完成之后——判定要用到正文信号。
            call("shadow_decision.py", "--apply", "--only-unmarked")
            # 【R47 2026-12-08】证据变了就重判：转录/OCR/关键帧是**后补**的，
            # 判完之后证据还在长。不重判，`decided_at` 就永远停在判定那一刻
            # （实测 78% 停在 12-06 及更早，用今天的证据重算旧口径有 806 条
            # 对不上）。靠 `items.evidence_fp` 逐条比对，指纹没变一律不动，
            # 纯字符串、毫秒级、不调 LLM。
            call("redecide_stale.py", "--apply", "--limit", "600")
            # 【Q180 2026-12-13 bucket 回填自动化】新平台（B站/小红书）采集器
            # 落库时拿不到 model_tags（那是摘要阶段才从正文抽的），bucket 只能是
            # 「未归类」快照，此前每批都要人肉跑 backfill_bucket.py。摘要已就绪，
            # 这里自动回填；--auto 无待回填时零写库零输出，不破坏下面的签名门禁。
            # 位置必须在摘要/判定之后、签名比对之前：回填改了 bucket 要能被签名
            # 捕获触发重建，且拿到的是摘要后的完整 model_tags 证据。
            call("backfill_bucket.py", "--auto")
            # 【R197 2026-12-14 待补队列】导入时补抓失败的公众号条目在 enrich_queue
            # 排队（指数退避 + jina 兜底）。每轮低峰重试一小批；无到期任务时
            # 零网络零写库；连败 8 次降级 dead 等人工/wxauto 兜底。
            # 位置在 backfill 之后、签名比对之前：补抓成功会改 transcript，
            # 签名变化自然触发卷重建。
            call("enrich_retry.py", "--apply", "--seed", "--limit", "30")

            # 【2026-12-10 空转保护】上面 5 个前置脚本在无待办时都零写库
            # （model_classify「无需兜底」/ shadow_decision「跳过」/ redecide
            # 「写库 0」/ topic「未变跳过」/ backfill_bucket「--auto 无回填静默」），
            # 所以此处签名是稳定的。若与上次
            # 成功重建一致、且无 needs_rebuild 标记，说明这一轮没有任何输入
            # 变化，跳过 67 卷 + 11.4MB 预览的重复重建，直接收工。
            # fail-safe：签名算不出 / 无基线 / 有重建标记 → 照常重建。
            if volume_signature_unchanged():
                log("卷内容无变化（签名一致），跳过重复重建，流水线退出")
                write_progress_report(round_no)
                guard.close()
                return 0

            # R20：简报/画像先刷再建卷——build_kb 投递时会带上这三个文件
            rebuild_briefs()
            rc = call("build_kb.py", "--export")
            if rc == 0:
                log("卷重建完成，流水线退出")
                record_volume_signature()  # 空转保护：记本次重建的输入基线
                clear_rebuild_flag()  # Q79：重建已覆盖裁决结果，标记可清
                # 预览页是投递前人工确认的唯一入口，卷变了它必须跟着变
                refresh_preview()
                # R275：Obsidian 10-知识库 镜像同步（用户在 Obsidian 里搜到新知识）
                refresh_obsidian_mirror()
                # Q101：卷变了就同步刷新图片链接体检缓存（控制台 pill 读它）
                call("image_link_audit.py")
                # Q99：auto_deliver 打开时才真投；默认关（ima 不可删）。
                deliver_to_ima()
            else:
                log("⚠ 卷重建失败（详见 logs/child-build_kb.log），流水线退出；交付前请手动补跑 build_kb --export")
            write_progress_report(round_no)
            guard.close()
            return 0 if rc == 0 else 1

        progressed = False
        any_call_ok = False  # 至少有一个子进程正常跑完；全失败时即便计数动了也是假象

        # 知识价值审查：转录前先判类型（购物/娱乐/无效 → drop），省下 GPU
        # 转录成本；drop 条目全链路排除（转录/kb/投递）。审查无输出不判进展。
        # --limit 400：实测 200 条仅 ~2 分钟，限额是唯一瓶颈（2026-12-04 提速设计）。
        to_filter = count_pending_filter()
        if to_filter > 0:
            rc = call("quality_filter.py", "--limit", "400")
            any_call_ok = any_call_ok or rc == 0
            after = count_pending_filter()
            if after < to_filter:
                progressed = True
                log(f"价值审查推进 {to_filter - after} 条，剩余 {after} 条")

        # 历史「LLM异常默认保留」补判。`--retry-errors` 在 quality_filter 里是
        # 独占模式（走 elif 分支，替换默认选行），所以必须单独一次调用，不能
        # 和上面的 --limit 400 合并。不补这一步，API 一抖动就会留下永久弃权。
        to_retry = count_pending_llm_retry()
        if to_retry > 0:
            rc = call("quality_filter.py", "--retry-errors", "--limit", "200")
            any_call_ok = any_call_ok or rc == 0
            after_retry = count_pending_llm_retry()
            if after_retry < to_retry:
                progressed = True
                log(f"LLM异常补判推进 {to_retry - after_retry} 条，剩余 {after_retry} 条")

        if to_transcribe > 0:
            before = to_transcribe
            rc = call("transcribe_batch.py", "--limit", "300", "--max-minutes", str(args.transcribe_minutes),
                      "--rm-media")
            any_call_ok = any_call_ok or rc == 0
            after, _, _ = count_pending()
            if after < before:
                progressed = True
                log(f"转录推进 {before - after} 条，剩余 {after} 条")
            else:
                log("转录本轮无进展")

        # Q146（2026-12-11）：失败转录退避重试。此前 failed 是终态——
        # 35 条里 32 条 attempts=0、34 条错误写明「可重试」却无人捡起。
        # 每轮限 10 条 + 15 分钟上限；脚本内部按 failure_class 退避，
        # 未到期的下一轮再算，终态失败永不重捡。不参与 progressed 判定
        # （count_pending 只数 not_requested，failed 减少不体现在那里）。
        rc = call("transcribe_batch.py", "--retry-failed", "--limit", "10",
                  "--max-minutes", "15", "--rm-media")
        any_call_ok = any_call_ok or rc == 0

        # 幻觉补扫（Q61，2026-12-05 接入）：纯规则判定，零 LLM 开销。
        # 此前 detect_hallucination.py 无任何调用方，新条目以 halluc_status=''
        # 落库、build_kb 当 clean 处理——新内容静默免检。放转录之后、
        # 纠错/摘要之前，suspect 尽早暴露。--limit 200 收窄单轮。
        to_halluc = count_pending_halluc()
        if to_halluc > 0:
            rc = call("detect_hallucination.py", "--limit", "200")
            any_call_ok = any_call_ok or rc == 0
            after = count_pending_halluc()
            if after < to_halluc:
                progressed = True
                log(f"幻觉补扫推进 {to_halluc - after} 条，剩余 {after} 条")
            else:
                log("幻觉补扫本轮无进展")

        # 图片下载 + OCR：轻量，只处理已有图地址的条目。不做完成判定——
        # 图地址靠 backfill_image_urls.py 单独补（要开浏览器，不能与转录并发）。
        to_images = count_pending_images()
        if to_images > 0:
            rc = call("download_albums.py", "--limit", "60")
            any_call_ok = any_call_ok or rc == 0
            after = count_pending_images()
            if after < to_images:
                progressed = True
                log(f"图片OCR推进 {to_images - after} 条，剩余 {after} 条")
            else:
                log("图片OCR本轮无进展")

        _, to_polish, _ = count_pending()
        ollama_alert = check_ollama() if (to_polish or to_summarize or to_rewrite) else None
        if ollama_alert:
            log(f"⚠ 告警：{ollama_alert}")
        if to_polish > 0 and not ollama_alert:
            before = to_polish
            rc = call("polish_transcript.py")
            any_call_ok = any_call_ok or rc == 0
            _, after, _ = count_pending()
            if after < before:
                progressed = True
                log(f"纠错推进 {before - after} 条，剩余 {after} 条")
            else:
                log("纠错本轮无进展")

        # Q70 重写闭环：判 suspect 的摘要靠 summarize_batch 用纠错后正文重写。
        # 这批条目**本来就都有 ok 摘要**，不会被 count_pending 算作「待摘要」——
        # 只看 to_summarize 的话，触发器从上线起就没看过重写队列（Q70 断在触发器）。
        _, _, to_summarize = count_pending()
        to_rewrite_now = count_pending_rewrite()
        if (to_summarize > 0 or to_rewrite_now > 0) and not ollama_alert:
            rc = call("summarize_batch.py", "--limit", "400", "--max-minutes", str(args.summarize_minutes))
            any_call_ok = any_call_ok or rc == 0
            _, after_sum, _ = count_pending()
            after_rw = count_pending_rewrite()
            if after_sum < to_summarize:
                progressed = True
                log(f"摘要推进 {to_summarize - after_sum} 条，剩余 {after_sum} 条")
            if after_rw < to_rewrite_now:
                progressed = True
                log(f"重写推进 {to_rewrite_now - after_rw} 条，剩余 {after_rw} 条")
            if after_sum >= to_summarize and after_rw >= to_rewrite_now:
                # 重写后仍 suspect 会重新打标记、次数 +1，计数暂时不降；
                # 次数到 MAX_REWRITE 后才退出队列（转人工），所以不会无限空转。
                log("摘要/重写本轮无进展")

        # 摘要忠实度抽检：全量（--rate 1）验证摘要没有编造原文没有的内容。
        # suspect 由 build_kb 挪进待复核卷，不混主卷。跟着摘要阶段跑。
        # R322：显式传 --rate 1 钉住全量口径，防默认值回潮；--limit 200 仅单轮上限。
        to_faith = count_pending_faith()
        if to_faith > 0 and not ollama_alert:
            rc = call("faithfulness_check.py", "--rate", "1", "--limit", "200")
            any_call_ok = any_call_ok or rc == 0
            after = count_pending_faith()
            if after < to_faith:
                progressed = True
                log(f"忠实度抽检推进 {to_faith - after} 条，剩余 {after} 条")

        # 关键帧 OCR：转录完的视频从画面补信息（PPT/参数表 whisper 拿不到）。
        # 轻量（ffmpeg + 视觉模型），跟在摘要后面；count 不进空转判定。
        to_keyframes = count_pending_keyframes()
        if to_keyframes > 0 and not ollama_alert:
            # --all：守护按字数升序全量消化（脚本默认只挑<150字的优先批次）
            # --limit 200：实测 80 条仅 ~3.5 分钟，限额是唯一瓶颈（2026-12-04 提速设计）。
            rc = call("generate_video_keyframes.py", "--limit", "200", "--all")
            any_call_ok = any_call_ok or rc == 0
            after = count_pending_keyframes()
            if after < to_keyframes:
                progressed = True
                log(f"关键帧OCR推进 {to_keyframes - after} 条，剩余 {after} 条")
            else:
                log("关键帧OCR本轮无进展")

        # 自生长（Q109）：把新条目归进主题，主题变了综述卷就重写。
        # 位置在价值审查与摘要之后——drop 的条目不该进主题，
        # 而 LLM 判定要用到摘要信号。
        # --limit 50：判定是逐条 LLM 调用，限流避免一轮把 GPU 占满。
        to_topics = count_pending_topics()
        if to_topics > 0 and not ollama_alert:
            rc = call("topic_grow.py", "assign", "--limit", "50")
            any_call_ok = any_call_ok or rc == 0
            after_topics = count_pending_topics()
            if after_topics < to_topics:
                progressed = True
                log(f"主题归属推进 {to_topics - after_topics} 条，剩余 {after_topics} 条")
                # 主题变了，综述卷的内容就变了 → 置位重建标记，
                # 轮末的 rebuild 分支会把新综述写进卷。
                set_rebuild_flag()
            # 综述只在主题条目数变化时重写（topic_grow 内部按计数判断），
            # 所以这里每轮调用都很便宜——没变化就全部跳过。
            rc = call("topic_grow.py", "overview")
            any_call_ok = any_call_ok or rc == 0

        # Q79（2026-12-05）：复核裁决后的卷重建联动。手机/控制台每次
        # keep/drop/redo 都会置位 needs_rebuild；守护在轮末重建一次卷
        # （build_kb 只读库渲染，无 LLM、秒级开销），让「回主卷/剔除/
        # 重摘要」在一小时内反映到交付卷。失败保留标记，下轮重试。
        if needs_rebuild_flag():
            log("检测到复核裁决后的重建标记，重建知识库卷…")
            # 【A17 增量断点】同收工分支：重建前补打新条目的 A17 判定，
            # 否则这一轮重建仍会把 decision 为空的新收藏过滤掉。
            call("shadow_decision.py", "--apply", "--only-unmarked")
            call("redecide_stale.py", "--apply", "--limit", "600")
            # 【Q180】同收工分支：复核裁决可能把新条目放进卷，摘要阶段的
            # model_tags 已就绪，顺手回填 bucket，避免 G38 口径漂移。
            call("backfill_bucket.py", "--auto")
            # 【R197】同收工分支：待补队列重试（见上方注释）
            call("enrich_retry.py", "--apply", "--seed", "--limit", "30")
            # R20：裁决会改 keep/drop 与在库条数，画像卷必须同步刷
            rebuild_briefs()
            rc = call("build_kb.py", "--export")
            if rc == 0:
                record_volume_signature()  # 空转保护：记本次重建的输入基线
                clear_rebuild_flag()
                log("卷重建完成（裁决结果已反映到交付卷）")
                # 裁决会改卷内容，预览必须同步（人工确认入口不能停在旧版）
                refresh_preview()
                # R275：Obsidian 10-知识库 镜像同步（裁决改了 keep/drop 也要反映）
                refresh_obsidian_mirror()
                # Q101：卷变了就同步刷新图片链接体检缓存（控制台 pill 读它）
                call("image_link_audit.py")
                # Q99：auto_deliver 打开时，裁决结果直接进 ima。
                deliver_to_ima()
            else:
                log("⚠ 卷重建失败（详见 logs/child-build_kb.log），标记保留，下轮重试")

        if progressed and any_call_ok:
            stall_rounds = 0
        else:
            stall_rounds += 1
            log(f"连续 {stall_rounds} 轮无进展")
            # 停滞归因：区分「真的登录态失效」和「个别条目反复失败」。
            #
            # 2026-12-04 的严重教训：待摘要队列只剩 1 条时，它的 JSON 被
            # num_predict 截断而解析失败 → 该阶段「无进展」→ 3 轮后守护
            # 判定「登录态失效」并退出。但登录态一直正常，登录态失效的
            # 判据（check_login_markers）也从未触发。整条流水线因为一条
            # 坏数据停摆，是最坏的一种故障。
            #
            # 正确做法：只有「登录态失效」或「磁盘红线」这类硬故障才退出；
            # 其余停滞先看是不是个别条目反复失败——那就修那一类问题，
            # 而不是把整个管道停掉。
            if stall_rounds >= 3:
                reason = diagnose_stall()
                if reason:
                    # 硬故障：登录态失效 / 磁盘红线 —— 必须停，等人工处理
                    log(f"⚠ 告警：{reason}")
                    log("请检查 logs/pipeline.log 与 douyin.cmd login")
                    write_progress_report(round_no)
                    guard.close()
                    return 1
                # 非硬故障：个别条目反复失败导致某阶段卡住。
                # 退出只会让整条流水线停摆（代价远大于继续跑），
                # 所以不退出，只降频等待，留出人工修脚本/清数据的时间。
                log("连续 3 轮无进展，但未检测到登录态失效/磁盘告警。")
                log("多为个别条目反复失败导致该阶段卡住——不退出，"
                    "降频到 10 分钟一轮继续跑，等待人工修数据。")
                stall_rounds = 0
                write_progress_report(round_no)
                # Q74（2026-12-05）：等待期里低频探活。
                # 守护只处理已有条目、不采集，所以「收工」之后新收藏没人接——
                # 要等下一次计划任务。这里每隔一段时间探一次，
                # 发现有新收藏就同步回来。
                if _wait_and_maybe_sync(600):
                    log("探活发现新收藏，已同步，继续处理")
                    progressed = True
                continue
            # 正常轮次之间也探一次活（短等待）——
            # 队列快空的时候正是新收藏最容易进来的时刻。
            if _wait_and_maybe_sync(120):
                log("探活发现新收藏，已同步，继续处理")
                progressed = True

        write_progress_report(round_no)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="抖音知识库常驻流水线")
    parser.add_argument("--transcribe-minutes", type=float, default=55, help="单轮转录时间上限")
    parser.add_argument("--summarize-minutes", type=float, default=40, help="单轮摘要时间上限")
    return parser


if __name__ == "__main__":
    raise SystemExit(run(build_parser().parse_args()))
