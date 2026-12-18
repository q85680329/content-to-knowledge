"""人工裁定层：`human_decisions` 的读取与生效。

为什么必须有这一层：`decide()` 是纯函数，`shadow_decision --apply` 会**整列覆盖**
`decision_layer/status/reason_codes/policy_version`。而人工拍板（面板丢弃、A 类
554 条放行、OCR 三桶改判）只写进了 `items` 或 `keep_reason` 文本，没有任何地方
记录「这条是人定的，别动」。结果就是：任何一次全库重跑都会把人工结论冲掉。

实测（2026-12-08）：18 条 `keep_reason='手机复核丢弃'`，其中 16 条仍在 core/asset；
A 类 554 条放行只要重跑一次 `decide()` 就会被「历史 drop→送复核」打回弃权卷。

设计：
  * 写入方 `scripts/register_human_decisions.py`：把可考证的人工/已拍板改判
    登记成 `action='set_layer'`，`new_value` 存 `{"layer":..,"status":..}`。
  * 生效方：`load_overrides()` 给判定链路用（判定之后覆盖），
    `apply_pending()` 把 `applied=0` 的记录真正写进 `items`。
  * 只认 `undone=0`：撤销靠置 `undone=1`，不删行，留完整审计链。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from .decision_policy import (
    LAYER_ASSET,
    LAYER_CORE,
    LAYER_EXCLUDED,
    LAYER_REVIEW,
    POLICY_VERSION,
    REASON_CODES,
    R_HUMAN_DECIDED,
    Decision,
)
from .store import utc_now

ACTION_SET_LAYER = "set_layer"
_LAYERS = {LAYER_CORE, LAYER_ASSET, LAYER_REVIEW, LAYER_EXCLUDED}
_STATUS_OF = {
    LAYER_CORE: "keep", LAYER_ASSET: "keep",
    LAYER_REVIEW: "hold", LAYER_EXCLUDED: "drop",
}


@dataclass(frozen=True)
class Override:
    """一条已生效的人工裁定。"""

    uid: str
    layer: str
    reason_codes: tuple[str, ...]
    note: str = ""

    @property
    def status(self) -> str:
        return status_for(self.layer)


def status_for(layer: str) -> str:
    """层 → 状态（唯一映射，别在调用方再写一遍 if）。"""
    return _STATUS_OF[layer]


def override_decision(decision: Decision, over: Override | None) -> Decision:
    """人工裁定优先于算法结果。判定链路（shadow_decision / 差异对照）都走这里。"""
    if over is None:
        return decision
    # 去重保序：裁定登记时 reason_codes 往往已经是 [HUMAN_DECIDED]，
    # 再无条件 append 一次就成了 ["HUMAN_DECIDED","HUMAN_DECIDED"]。
    # 实测 9 条这样落库（凡是被 redecide_stale 重算过一次的人工条目都会中）。
    # 码重复不影响层态，但会让人工覆盖率统计与 reason_codes 面板重复计数。
    #
    # 【2026-12-18 补】只保留**已知码**。控制台复核页在 12-12/12-13 登记人工
    # 裁定时写的是野码 `manual_review_drop` / `manual_review_keep`（不在
    # dp.REASON_CODES 里）；12-14 修了写入端但存量没清。18 日升 policy_version
    # 触发全库重判时，这些野码被原样带进 items.reason_codes → Q6 亮红。
    # 存量已由 scripts/clean_wild_reason_codes.py 清洗；这里做防御，
    # 保证再有历史脏数据也不会流进 items。
    codes = tuple(c for c in dict.fromkeys((*over.reason_codes, R_HUMAN_DECIDED))
                  if c in REASON_CODES)
    if not codes:                      # 兜底：至少留一个已知码（Q6 要求非空）
        codes = (R_HUMAN_DECIDED,)
    return Decision(over.layer, over.status, codes, POLICY_VERSION)


def load_overrides(conn: sqlite3.Connection) -> dict[str, Override]:
    """已生效的人工裁定：uid → Override。同一条多次裁定取最后一次。"""
    out: dict[str, Override] = {}
    for row in conn.execute(
        "select uid, new_value, reason_codes, note from human_decisions"
        " where action = ? and applied = 1 and undone = 0 order by id",
        (ACTION_SET_LAYER,),
    ):
        try:
            payload = json.loads(row[1] or "{}")
            layer = str(payload.get("layer") or "")
        except (ValueError, TypeError):
            continue
        if layer not in _LAYERS:
            continue
        try:
            codes = tuple(json.loads(row[2] or "[]"))
        except (ValueError, TypeError):
            codes = ()
        out[row[0]] = Override(row[0], layer, codes, row[3] or "")
    return out


def register(conn: sqlite3.Connection, uid: str, layer: str, reason_codes,
             note: str, reviewer: str = "local", applied: bool = True) -> int:
    """登记一条人工裁定；返回新行 id。同 uid 同 note 已存在则跳过（幂等）。"""
    if layer not in _LAYERS:
        raise ValueError(f"非法层 {layer!r}")
    codes = json.dumps(list(reason_codes), ensure_ascii=False)
    exists = conn.execute(
        "select id from human_decisions where uid=? and action=? and note=?"
        " and undone=0", (uid, ACTION_SET_LAYER, note),
    ).fetchone()
    if exists:
        return int(exists[0])
    cur = conn.execute(
        "insert into human_decisions"
        " (uid, action, field, old_value, new_value, reason_codes, note,"
        "  reviewer, decided_at, applied, applied_at, undone)"
        " values (?,?,?,?,?,?,?,?,?,?,?,0)",
        (uid, ACTION_SET_LAYER, "decision_layer", "",
         json.dumps({"layer": layer}, ensure_ascii=False), codes, note,
         reviewer, utc_now(), 1 if applied else 0,
         utc_now() if applied else ""),
    )
    return int(cur.lastrowid or 0)


def apply_pending(conn: sqlite3.Connection, dry_run: bool = True) -> list[tuple]:
    """把 applied=0 的记录写进 items，并置 applied=1。返回 [(uid, layer, 旧层)]。"""
    rows = conn.execute(
        "select id, uid, new_value, reason_codes from human_decisions"
        " where action = ? and applied = 0 and undone = 0 order by id",
        (ACTION_SET_LAYER,),
    ).fetchall()
    changes = []
    for row in rows:
        try:
            layer = str(json.loads(row[2] or "{}").get("layer") or "")
        except (ValueError, TypeError):
            continue
        if layer not in _LAYERS:
            continue
        old = conn.execute(
            "select coalesce(decision_layer,'') from items where uid=?", (row[1],)
        ).fetchone()
        old_layer = old[0] if old else ""
        changes.append((row[1], layer, old_layer or "(空)"))
        if dry_run:
            continue
        conn.execute(
            "update items set decision_layer=?, decision_status=?, reason_codes=?,"
            " decided_at=? where uid=?",
            (layer, _STATUS_OF[layer], row[3] or "[]", utc_now(), row[1]),
        )
        conn.execute(
            "update human_decisions set applied=1, applied_at=? where id=?",
            (utc_now(), row[0]),
        )
    if not dry_run:
        conn.commit()
    return changes
