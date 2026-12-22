"""Execution layer for recorded console decisions (R289).

 ``core/pending`` records *what the user chose*; this module performs the
 machine-doable part of that choice. It never writes catalog.sqlite3 and never
 pushes to a remote by itself. Every run is appended to
 ``config/state/pending_executions.json`` so the console can show that a
 decision was actually carried out (or honestly blocked).

 Executors are a closed whitelist keyed by (item id, option key). An option
 without an executor is reported as manual-only; the UI must not pretend it
 ran something.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
VENV_PY = ROOT / "douyin-favorites-to-knowledge" / ".venv" / "Scripts" / "python.exe"
LOG = ROOT / "config" / "state" / "pending_executions.json"
OUTPUT = ROOT / "output"

Result = dict[str, Any]


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _gitee_push_readiness() -> Result:
    """Check whether the Gitee remote is reachable. Never pushes by itself."""
    sub = ROOT / "douyin-favorites-to-knowledge"
    try:
        r = _run(["git", "-C", str(sub), "ls-remote", "origin", "main"], 30)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "message": f"远端核验失败：{type(exc).__name__}: {exc}"}
    if r.returncode != 0:
        return {"ok": False,
                "message": "Gitee 凭据仍不可用，3 笔提交未推送（未执行 push）",
                "detail": _tail(r.stderr or r.stdout)}
    head = (r.stdout or "").splitlines()[0][:64] if r.stdout else ""
    return {"ok": True,
            "message": "已核验 Gitee 远端可达；推送仍需你确认并具备凭据",
            "detail": f"remote main={head}"}


def _archive_p6_evidence() -> Result:
    """Append a durable closure record; never touches人工裁定 or the DB."""
    src = OUTPUT / "P6-手机补正文清单-2026-12-20.md"
    if not src.exists():
        return {"ok": False, "message": f"证据文件不存在：{src}"}
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    out = OUTPUT / "P6-结案执行记录.md"
    stamp = datetime.now().isoformat(timespec="seconds")
    section = (
        f"\n## {stamp} · 结案：无正文来源，无法补回\n\n"
        f"- 决策：P6 / resolve_no_source\n"
        f"- 证据：`{src.relative_to(ROOT)}`（sha256 `{digest}`）\n"
        f"- 范围：不冲掉 P9 已有人工裁决；不改库、不重抓正文。\n"
    )
    with out.open("a", encoding="utf-8") as fh:
        fh.write(section)
    return {"ok": True, "message": "已把结案证据与决策追加到执行记录",
            "artifacts": [str(out.relative_to(ROOT))]}


def _run_signal_probe() -> Result:
    """Run the existing read-only P10 probe; writes only its JSON artifact."""
    script = ROOT / "scripts" / "audit" / "signal_prefilter_probe.py"
    if not VENV_PY.exists() or not script.exists():
        return {"ok": False, "message": "探针解释器或脚本缺失"}
    try:
        r = _run([str(VENV_PY), str(script), "--apply"], 300)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "message": f"探针执行失败：{type(exc).__name__}: {exc}"}
    out = OUTPUT / "signal-prefilter-report-20261220.json"
    if r.returncode != 0:
        return {"ok": False, "message": "探针返回非零", "detail": _tail(r.stderr or r.stdout)}
    if not out.exists():
        return {"ok": False, "message": "探针未产出清单，不能报执行成功",
                "detail": _tail(r.stdout)}
    try:
        payload = json.loads(out.read_text(encoding="utf-8"))
        total, hits = int(payload.get("total") or 0), int(payload.get("hits") or 0)
    except (OSError, ValueError) as exc:
        return {"ok": False, "message": f"清单损坏：{exc}"}
    return {"ok": True, "message": f"只读探针已执行：分析 {total} 条，标记无口播 {hits} 条",
            "artifacts": [str(out.relative_to(ROOT))], "detail": _tail(r.stdout)}


def _verify_baidu_channel() -> Result:
    """Verify the Baidu sync channel with a dry-run collect (no DB writes)."""
    cfg = ROOT / "config" / "config.json"
    try:
        conf = json.loads(cfg.read_text(encoding="utf-8"))
        roots = [str(r.get("path") or "") for r in
                 (conf.get("inputs") or {}).get("roots", []) if isinstance(r, dict)]
    except (OSError, ValueError) as exc:
        return {"ok": False, "message": f"配置读取失败：{exc}"}
    baidu = "F:\\BaiduSyncdisk"
    if baidu not in roots:
        return {"ok": False, "message": "百度同步根未登记在 inputs.roots", "detail": baidu}
    dirs = ["00-收件箱", "网页链接", "图片"]
    missing = [d for d in dirs if not (Path(baidu) / d).exists()]
    if missing:
        return {"ok": False, "message": "同步目录缺失：" + "、".join(missing)}
    if not VENV_PY.exists():
        return {"ok": False, "message": "venv 解释器缺失"}
    # 只核验百度通道：全量 dry-run 会因微信收藏导出的短正文失败返回 3，
    # 那与百度同步根无关，不能冒充「通道不可用」。用临时配置限定输入根。
    tmp_cfg = ROOT / "config" / "state" / "collect-baidu-verify.json"
    tmp_manifest = ROOT / "config" / "state" / "collect-baidu-verify-manifest.json"
    try:
        scoped = dict(conf)
        scoped["inputs"] = dict(conf.get("inputs") or {})
        scoped["inputs"]["roots"] = [r for r in
                                     (conf.get("inputs") or {}).get("roots", [])
                                     if isinstance(r, dict) and r.get("path") == baidu]
        tmp_cfg.write_text(json.dumps(scoped, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        r = _run([str(VENV_PY), str(ROOT / "scripts" / "collect_inputs.py"),
                  "--config", str(tmp_cfg), "--manifest", str(tmp_manifest)], 180)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "message": f"收网 dry-run 失败：{type(exc).__name__}: {exc}"}
    finally:
        tmp_cfg.unlink(missing_ok=True)
        tmp_manifest.unlink(missing_ok=True)
    if r.returncode != 0:
        return {"ok": False, "message": "收网 dry-run 返回非零",
                "detail": _tail(r.stderr or r.stdout)}
    out = OUTPUT / "P11-百度通道核验.md"
    stamp = datetime.now().isoformat(timespec="seconds")
    out.write_text(
        f"# P11 百度通道核验 · {stamp}\n\n"
        f"- inputs.roots 含 `{baidu}`：是\n"
        f"- 三个投递目录：{'、'.join(dirs)} 均存在\n"
        f"- collect_inputs.py 仅百度输入根 dry-run 返回 0（未写库）\n\n"
        f"## 输出尾部\n\n```\n{_tail(r.stdout)}\n```\n",
        encoding="utf-8")
    return {"ok": True, "message": "已核验同步根/目录并跑通收网 dry-run（未入库）",
            "artifacts": [str(out.relative_to(ROOT))], "detail": _tail(r.stdout)}


EXECUTORS: dict[str, Callable[[], Result]] = {
    "gitee_push_readiness": _gitee_push_readiness,
    "archive_p6_evidence": _archive_p6_evidence,
    "run_signal_probe": _run_signal_probe,
    "verify_baidu_channel": _verify_baidu_channel,
}


def executor_for(item_id: str, option_key: str,
                 options: list[dict[str, Any]] | None = None) -> str:
    """Return the whitelisted executor id, or '' when the choice is manual-only."""
    if options is None:
        from core import pending
        item = next((i for i in pending.list_items()
                     if str(i.get("id")) == str(item_id)), None)
        options = list(item.get("options") or []) if item else []
    opt = next((o for o in options if str(o.get("key")) == str(option_key)), None)
    if not isinstance(opt, dict):
        return ""
    name = str(opt.get("execute") or "").strip()
    return name if name in EXECUTORS else ""


def _append_log(entry: Result) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    table: list[Any] = []
    if LOG.exists():
        try:
            loaded = json.loads(LOG.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                table = loaded
        except (OSError, ValueError):
            table = []
    table.append(entry)
    if len(table) > 200:
        table = table[-200:]
    fd, tmp = tempfile.mkstemp(dir=str(LOG.parent), prefix=LOG.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(table, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, LOG)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def execute(item_id: str, option_key: str, confirmed: bool = False) -> Result:
    """Execute the recorded decision's machine-doable part.

    Refuses when the decision was not saved, when the saved key differs from
    the requested one (stale UI), or when the option has no executor.
    """
    from core import pending
    decisions = pending.load_decisions()
    rec = decisions.get(str(item_id))
    if not isinstance(rec, dict) or not rec.get("key"):
        return {"ok": False, "message": f"{item_id} 尚未保存选择，不能执行"}
    if str(rec.get("key")) != str(option_key):
        return {"ok": False, "message": "已保存的选择与本次执行不一致，请刷新后重试"}
    if not confirmed:
        return {"ok": False, "message": "需要二次确认后才能执行"}
    name = executor_for(item_id, option_key)
    if not name:
        return {"ok": False, "message": "该选项没有可自动执行的动作，需人工处理"}
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        out = dict(EXECUTORS[name]())
    except Exception as exc:  # noqa: BLE001 - 执行器故障必须回报，不能静默成功
        out = {"ok": False, "message": f"执行器异常：{type(exc).__name__}: {exc}"}
    entry = {"at": stamp, "id": str(item_id), "key": str(option_key),
             "executor": name, **out}
    _append_log(entry)
    return entry


def executions(limit: int = 20) -> list[Result]:
    """Recent execution records, newest first."""
    if not LOG.exists():
        return []
    try:
        rows = json.loads(LOG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)][-limit:][::-1]
