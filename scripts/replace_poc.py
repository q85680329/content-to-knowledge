"""REPLACE 覆盖同名策略 PoC（Q87 唯一前置实测，2026-12-05）。

背景：两份 ima 文档结论矛盾——
  - ima-capability-map.md（12-03 MCP 视角）：add_knowledge 支持
    duplicate_name_strategy=DUPLICATE_NAME_STRATEGY_REPLACE 覆盖同名
  - ima-capability-audit-2026-12.md（12-05 OpenAPI 实测）：覆盖同名不支持，只能改名重传
map.md 的说法来自 MCP 工具参数，audit 的说法来自 OpenAPI 实测但**未在
note 线（media_type=11 + note_info）上试过 duplicate_name_strategy 参数**。
本项目卷投递全走 note 线，Q87 路线（稳定卷名覆盖 vs 改名归档）取决于本实测。

做法：上传 zz-测试-REPLACE-PoC（可手动删除）v1 → 再传同名 v2 带 REPLACE
→ 数同名条目、比对 media_id。产物 1~2 条测试条目，API 无删除，请在 ima
客户端手动删（标题带「可手动删除」好找）。

用法：python scripts/replace_poc.py            # 干跑：只查重，不写入
      python scripts/replace_poc.py --apply   # 真实写入 PoC 条目
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from ima_openapi import ImaError, NOTE, WIKI, call, check_repeated_names, list_addable_kb  # noqa: E402

TITLE = "zz-测试-REPLACE-PoC（可手动删除）"


def add_note(kb_id: str, content: str, *, strategy: str = "") -> dict:
    """note 线入库：import_doc → add_knowledge。strategy 非空则带上参数。"""
    note = call(f"{NOTE}/import_doc", {"content_format": 1, "content": content})
    note_id = str(note.get("note_id") or "")
    if not note_id:
        raise ImaError("import_doc", "empty", "没有返回 note_id")
    body: dict = {
        "media_type": 11,
        "title": TITLE,
        "knowledge_base_id": kb_id,
        "note_info": {"content_id": note_id},
    }
    if strategy:
        body["duplicate_name_strategy"] = strategy
    try:
        result = call(f"{WIKI}/add_knowledge", body)
        return {"ok": True, "raw": result,
                "media_id": str(result.get("media_id") or "")}
    except ImaError as exc:
        return {"ok": False, "error": str(exc)}


def count_by_title(kb_id: str) -> list[dict]:
    """全量分页找同标题条目。"""
    hits: list[dict] = []
    cursor = ""
    while True:
        data = call(f"{WIKI}/get_knowledge_list",
                    {"knowledge_base_id": kb_id, "cursor": cursor, "limit": 50})
        for item in data.get("knowledge_list") or []:
            if "zz-测试-REPLACE-PoC" in str(item.get("title") or ""):
                hits.append({"title": item.get("title"),
                             "media_id": item.get("media_id")})
        cursor = data.get("next_cursor") or ""
        if data.get("is_end", True) or not cursor:
            return hits


def main() -> int:
    apply_mode = "--apply" in sys.argv
    kbs = list_addable_kb()
    if not kbs:
        print("没有可写知识库")
        return 1
    kb_id = str(kbs[0]["id"])
    kb_name = kbs[0].get("name") or ""
    print(f"目标库：{kb_name} ({kb_id})   模式：{'真实写入' if apply_mode else '干跑（只查重）'}")

    existing = check_repeated_names(kb_id, [TITLE])
    dup = existing.get("repeat_names") or existing.get("repeated_names") or []
    print(f"预查重：同名 {len(dup)} 条 {dup if dup else ''}")

    hits = count_by_title(kb_id)
    print(f"标题命中条目：{len(hits)} 条 {[h['media_id'] for h in hits]}")

    if not apply_mode:
        print("\n干跑结束。加 --apply 执行真实 PoC（会留下 1~2 条测试条目，"
              "标题含「可手动删除」，请在 ima 客户端手动清理）")
        return 0

    ts = time.strftime("%H:%M:%S")
    print("\n== 第 1 步：无策略上传 v1 ==")
    r1 = add_note(kb_id, f"# {TITLE}\n\n版本 v1（首次上传 {ts}）。REPLACE 策略实测用。")
    print(f"  ok={r1['ok']}  media_id={r1.get('media_id') or r1.get('error')}")

    print("\n== 第 2 步：同名 v2 带 DUPLICATE_NAME_STRATEGY_REPLACE ==")
    r2 = add_note(kb_id, f"# {TITLE}\n\n版本 v2（REPLACE 覆盖 {ts}）。看到这段说明覆盖生效。",
                  strategy="DUPLICATE_NAME_STRATEGY_REPLACE")
    print(f"  ok={r2['ok']}")
    print(f"  返回：{json.dumps(r2.get('raw') or r2.get('error'), ensure_ascii=False)[:300]}")

    time.sleep(2)
    hits2 = count_by_title(kb_id)
    ids = [h["media_id"] for h in hits2]
    print(f"\n== 第 3 步：复核同名条目 ==")
    print(f"  同名条目数：{len(hits2)}  media_ids={ids}")

    if not r2["ok"]:
        verdict = "B：note 线 REPLACE 被拒 → Q87 走「旧卷改名归档 + 新卷上传」"
    elif len(hits2) == 1:
        verdict = "A：REPLACE 生效（同名 1 条）→ Q87 走「稳定卷名直接覆盖」"
    else:
        verdict = "B'：REPLACE 未覆盖而是新增（同名 >1 条）→ Q87 走改名归档；新条目待手动清理"
    print(f"\n判定：{verdict}")
    Path(ROOT / "output").mkdir(exist_ok=True)
    out = ROOT / "output" / "replace-poc-result.json"
    out.write_text(__import__("json").dumps(
        {"kb_id": kb_id, "step1": r1, "step2": r2, "final_hits": hits2,
         "verdict": verdict}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果已存 {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
