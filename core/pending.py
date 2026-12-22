"""待拍板决策清单：读取 config/pending.json、校验结构、记录用户选择。

【为什么单独成模块】
控制台要弹一个「未闭环任务 · 让你选」的窗，数据源是结构化的
``config/pending.json``（不是 Markdown 台账）。理由：
  · Markdown 台账是**散文表格**——长段落、✅/⚠️ 混排、~~删除线~~ 表销账，
    靠正则解析「当前未决项」必然脆（改一个符号就漂）；
  · 弹窗要展示的是**选项**，选项带后果说明与推荐理由，这是结构化数据，
    塞进 Markdown 表格会被挤成散文。

【与台账的关系（防漂移）】
``config/pending.json`` 是弹窗数据源，``docs/未闭环与计划总表.md`` 是
**唯一权威未闭环口径**。两者由 Q272 守卫做**双向严格对账**：
  · pending.json 每项的 ``ledger_anchor`` 必须在台账里出现；
  · 台账 §八「待拍板清单」表里的每个编号必须在 pending.json 里有对应项。
任何一侧单独改动而另一侧没跟上 → 自检报红。

【本模块的边界：只记录，不执行】
「用户选了 A」这件事落盘到 ``config/state/pending_decisions.json``，
**不执行任何动作**、**不写生产库**。破坏性操作（删文件、推送、改库）
由下一步按落盘的决策单独做，且仍需各自的前置检查（如备份、实测）。
这样弹窗不构成一个「点一下就删 4GB」的按钮。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PENDING_FILE = ROOT / "config" / "pending.json"
DECISIONS_FILE = ROOT / "config" / "state" / "pending_decisions.json"

# 清单里允许的严重度。severity 只影响前端排序，不影响业务。
SEVERITIES = ("blocker", "normal", "low")

# severity → 前端展示顺序（blocker 最先）。数值越小越靠前。
SEVERITY_ORDER = {"blocker": 0, "normal": 1, "low": 2}


def _err(msg: str) -> ValueError:
    return ValueError(msg)


def load_pending(raw: str | None = None) -> dict[str, Any]:
    """读取并**校验**决策清单。

    :param raw: 直接给 JSON 文本（测试用）；不给则读磁盘文件。
    :raises ValueError: 文件缺失 / JSON 非法 / 结构不合法。
    """
    if raw is None:
        if not PENDING_FILE.exists():
            raise _err(f"决策清单不存在：{PENDING_FILE}")
        raw = PENDING_FILE.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _err(f"决策清单不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise _err("决策清单根节点必须是对象")
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise _err("决策清单缺少非空 items 数组")
    validate_items(items)
    return data


def validate_items(items: list[Any]) -> None:
    """校验 items 数组的结构合法性。

    规则（每条都对应一种真实会发生的错）：
      · id 必须唯一且非空 —— 决策落盘按 id 索引，重复 id 会静默覆盖；
      · options 至少 2 个 —— 只有 1 个选项不构成「选择」；
      · **有且只有一个** recommended —— 0 个则弹窗无法默认选中，
        多个则「推荐」失去意义（曾出现过两项都标推荐的错误）；
      · option key 必须唯一 —— key 是回传标识，重复会导致落盘歧义；
      · 每项必须有 title/background/why_recommended/ledger_anchor ——
        缺 background 的选项等于让用户盲选。
    """
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise _err(f"items[{idx}] 必须是对象")
        iid = str(item.get("id") or "").strip()
        if not iid:
            raise _err(f"items[{idx}] 缺少 id")
        if iid in seen_ids:
            raise _err(f"items[{idx}] id 重复：{iid}")
        seen_ids.add(iid)
        for field in ("title", "background", "why_recommended", "ledger_anchor"):
            if not str(item.get(field) or "").strip():
                raise _err(f"items[{idx}]（{iid}）缺少 {field}")
        sev = str(item.get("severity") or "normal").strip()
        if sev not in SEVERITIES:
            raise _err(f"items[{idx}]（{iid}）severity 非法：{sev}")
        opts = item.get("options")
        if not isinstance(opts, list) or len(opts) < 2:
            raise _err(f"items[{idx}]（{iid}）options 至少要有 2 个")
        keys: set[str] = set()
        rec = 0
        for oidx, opt in enumerate(opts):
            if not isinstance(opt, dict):
                raise _err(f"items[{idx}]（{iid}）options[{oidx}] 必须是对象")
            okey = str(opt.get("key") or "").strip()
            if not okey:
                raise _err(f"items[{idx}]（{iid}）options[{oidx}] 缺少 key")
            if okey in keys:
                raise _err(f"items[{idx}]（{iid}）options key 重复：{okey}")
            keys.add(okey)
            if not str(opt.get("label") or "").strip():
                raise _err(f"items[{idx}]（{iid}）options[{oidx}] 缺少 label")
            if not str(opt.get("detail") or "").strip():
                raise _err(f"items[{idx}]（{iid}）options[{oidx}] 缺少 detail")
            if opt.get("recommended") is True:
                rec += 1
        if rec != 1:
            raise _err(
                f"items[{idx}]（{iid}）必须恰好有 1 个 recommended，实际 {rec} 个"
            )


def list_items(
    raw: str | None = None,
    decisions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """返回按严重度排序的待拍板项，附带已记录的选择。

    已做出选择的项仍然返回（``decided`` 标记 + ``chosen_*`` 字段），
    前端据此显示「已选 X」，而不是让已决项凭空消失——消失会让用户
    以为没记录过。
    """
    data = load_pending(raw)
    items = [dict(i) for i in data["items"]]
    for it in items:
        it["severity"] = str(it.get("severity") or "normal").strip()
        it["decided"] = False
        it["chosen_key"] = ""
        it["chosen_label"] = ""
        it["decided_at"] = ""
    if decisions:
        for it in items:
            rec = decisions.get(it["id"])
            if not isinstance(rec, dict):
                continue
            key = str(rec.get("key") or "")
            label = ""
            for opt in it.get("options", []):
                if str(opt.get("key")) == key:
                    label = str(opt.get("label") or "")
                    break
            it["decided"] = True
            it["chosen_key"] = key
            it["chosen_label"] = label
            it["decided_at"] = str(rec.get("at") or "")
    items.sort(key=lambda i: (SEVERITY_ORDER.get(i["severity"], 9), i["id"]))
    return items


def pending_count(items: list[dict[str, Any]]) -> int:
    """未决项数量（已排除已做出选择的）。"""
    return sum(1 for i in items if not i.get("decided"))


def recommended_key(item: dict[str, Any]) -> str:
    """取该项的推荐选项 key；没有则返回空串。"""
    for opt in item.get("options", []):
        if isinstance(opt, dict) and opt.get("recommended") is True:
            return str(opt.get("key") or "")
    return ""


def ledger_decision_mismatches(
    items: list[dict[str, Any]],
    decisions: dict[str, Any],
    section8: str,
) -> list[dict[str, Any]]:
    """已记录的决策键与台账 §八 写明的选项键对账（R288）。

    台账里 P1/P11 写的是中文标签，没有机器可读的 key，跳过；
    P6/P10 写的是 `resolve_no_source` / `signal_prefilter_readonly`
    这种真实 option key，就必须与侧车记录一致。2026-12-21 曾出现
    「弹窗显示已选 link_only、台账写 resolve_no_source」的漂移，
    Q272 只对账编号，发现不了，故补这一层。
    """
    import re

    rows: dict[str, str] = {}
    for line in section8.splitlines():
        m = re.match(r"^\|\s*(P\d+)\s*\|", line)
        if m:
            rows[m.group(1)] = line
    out: list[dict[str, Any]] = []
    for it in items:
        pid = str(it.get("id") or "")
        rec = decisions.get(pid)
        if not isinstance(rec, dict):
            continue
        key = str(rec.get("key") or "")
        option_keys = {
            str(o.get("key")) for o in it.get("options", [])
            if isinstance(o, dict) and o.get("key")
        }
        row = rows.get(pid, "")
        ledger_keys = {
            k for k in option_keys
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(k) + r"(?![A-Za-z0-9_])", row)
        }
        if ledger_keys and key not in ledger_keys:
            out.append({"id": pid, "chosen": key, "ledger": sorted(ledger_keys)})
    return out


def save_decision(
    item_id: str,
    option_key: str,
    raw: str | None = None,
    decisions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """记录一次选择并原子落盘。

    **只记录，不执行。** 返回落盘后的完整决策表。

    落盘用「临时文件 + os.replace」原子替换，避免进程中断留下半个
    JSON 文件（Windows 下 os.replace 可覆盖已存在文件，语义安全）。
    """
    data = load_pending(raw)
    items = data["items"]
    target = next((i for i in items if str(i.get("id")) == item_id), None)
    if target is None:
        raise _err(f"未知的事项编号：{item_id}")
    valid_keys = {str(o.get("key")) for o in target.get("options", [])}
    if option_key not in valid_keys:
        raise _err(
            f"{item_id} 的选项 {option_key} 不存在（可选：{sorted(valid_keys)}）"
        )
    table = dict(decisions) if decisions else load_decisions()
    table[item_id] = {
        "key": option_key,
        "label": next(
            (str(o.get("label")) for o in target.get("options", [])
             if str(o.get("key")) == option_key), ""
        ),
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    _write_json_atomic(DECISIONS_FILE, table)
    return table


def load_decisions() -> dict[str, Any]:
    """读已记录的决策；文件不存在返回空表。

    文件损坏时**不静默当空**——那会让已做的选择凭空消失，
    用户重新选一遍还可能选到不同结果。这里向上抛，由调用方决定
    是提示用户还是让它失败。
    """
    if not DECISIONS_FILE.exists():
        return {}
    try:
        data = json.loads(DECISIONS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise _err(f"决策记录文件损坏，无法读取：{DECISIONS_FILE}（{exc}）") from exc
    if not isinstance(data, dict):
        raise _err("决策记录文件结构非法（根节点应为对象）")
    return data


def _write_json_atomic(path: Path, payload: Any) -> None:
    """原子写 JSON：同目录临时文件 → fsync → os.replace。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        # 失败时清掉临时文件，避免留下半成品
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
