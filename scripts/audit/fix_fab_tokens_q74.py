"""一次性修：Q74 扫描发现的 4 条「产品名写歪」摘要（2026-12-11）。

背景：Q74 机械回溯全库扫描（output/fab-token-scan-20261211.txt）10 命中，
人工复核 4 条真违规——摘要把产品名写成证据里不存在的形状，而标题/口播
里有正确名。用户拍板：改写摘要 + 重判 ok。

  7699391216764390683  Ops 5.5 → Opus 5.5        标题「Opus 5.5」
  7630846270319496484  LOVEWARS→Love Art        口播「Love Art 这类设计 agent」
                       CDPUB→City Pop           口播「City Pop 风格」
                       海豹→海报                口播「海报」（顺带同型纠错）
  7563655165589552122  VideoFX 3.1 → Veo3.1     标题「Veo3.1」
  7619236370183163170  TRIPHO H3.1→Tripo H3.1   标题话题 #Tripo + 口播「TRIPLE H3.1」
                       缺步 P1.0→P1.0           口播原词即「步骤 P1.0」，专名不可辨，
                                                保留可核验的 P1.0、去掉不可核验的「缺步」
                       拓捕→拓扑                口播「拓扑结构」（顺带同型纠错）

6 条误报（ASR/VLM 合法纠错 + 翻译等价）不处置，见扫描报告复核结论。
本脚本只改列出的替换对，其余字段原样保留；faith_status 重置为 ''（待检），
交 faithfulness_check 重判。默认 dry-run，--apply 写库。
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"

# 摘要/points/value 逐串替换；tags 去重保序；tools/questions/concepts JSON 内替换
FIX = {
    "7699391216764390683": {
        "repl": [("Ops 5.5", "Opus 5.5")],
        "summary": None,  # 用替换即可
        "why": "标题「Opus 5.5」，摘要写成 Ops 5.5（产品名拼错）",
    },
    "7630846270319496484": {
        "repl": [("LOVEWARS", "Love Art"), ("CDPUB", "City Pop"), ("海豹", "海报")],
        "summary": None,
        "why": "口播「Love Art」「City Pop」，摘要写成 LOVEWARS / CDPUB（两处名字全歪）",
    },
    "7563655165589552122": {
        "repl": [("VideoFX 3.1", "Veo3.1"), ("VideoFX", "Veo3.1")],
        "summary": None,
        "why": "标题「Veo3.1」，摘要写成 VideoFX 3.1（张冠李戴）",
    },
    "7619236370183163170": {
        "repl": [("TRIPHO H3.1", "Tripo H3.1"), ("缺步 P1.0", "P1.0"),
                 ("拓捕", "拓扑"), ("实测P1.0", "实测 P1.0")],
        "summary": None,
        "why": "标题话题 #Tripo、口播「TRIPLE H3.1」→摘要写 TRIPHO；"
               "「缺步」是口播「步骤 P1.0」的再歪曲，P1.0 本身有据故保留原词",
    },
}


def _apply_repl(text: str, repl) -> str:
    for a, b in repl:
        text = text.replace(a, b)
    return text


def main():
    apply = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    for nid, fix in FIX.items():
        row = conn.execute(
            "select s.*, i.uid, i.title from summaries s join items i using(uid) "
            "where i.native_id=?", (nid,)).fetchone()
        if not row:
            print(f"!! {nid} 没有摘要行，跳过")
            continue
        new_summary = _apply_repl(row["summary"] or "", fix["repl"])
        print(f"--- {nid}  {(row['title'] or '')[:40]}")
        print(f"  改前: {row['summary'][:90]}")
        print(f"  改后: {new_summary[:90]}")
        print(f"  原因: {fix['why']}")
        if not apply:
            continue

        tags = [_apply_repl(t, fix["repl"])
                for t in (row["tags"] or "").split("|") if t.strip()]
        tags = list(dict.fromkeys(tags))  # CDPUB→City Pop 后可能重复，去重保序
        tools = [{k: _apply_repl(str(v), fix["repl"]) if isinstance(v, str) else v
                  for k, v in t.items()}
                 for t in (json.loads(row["tools"]) if row["tools"] else [])]
        questions = [_apply_repl(q, fix["repl"])
                     for q in (row["questions"] or "").split("|") if q]
        concepts = [{k: _apply_repl(str(v), fix["repl"]) if isinstance(v, str) else v
                     for k, v in c.items()}
                    for c in (json.loads(row["concepts"]) if row["concepts"] else [])]

        store.save_summary(
            conn,
            uid=row["uid"],
            native_id=nid,
            summary=new_summary,
            points=[_apply_repl(p, fix["repl"])
                    for p in (row["points"] or "").split("|") if p],
            value=_apply_repl(row["value"] or "", fix["repl"]),
            tags=tags,
            tools=tools,
            questions=questions,
            concepts=concepts,
            evidence=row["evidence"] or "",
            model=row["model"] or "manual-fix",
            source_len=row["source_len"] or 0,
            status="ok",
            platform=row["platform"] or "douyin",
            prompt_hash=(row["prompt_hash"] or "") + "-qfix",
        )
        conn.execute(
            "update summaries set faith_status='', faith_note='', needs_rewrite=0 "
            "where uid=?", (row["uid"],))
        conn.commit()

    if not apply:
        print("\n（dry-run；加 --apply 写库）")
        return
    print("\n已写库。faith 重置为待检，跑 rejudge_uids.py 重判。")


if __name__ == "__main__":
    main()
