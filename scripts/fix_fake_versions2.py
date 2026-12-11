"""一次性修：2 条摘要里的「编造版本号」。

背景（2026-12-10 21:25 全库审计）：
  全库只有 2 条摘要出现证据里不存在的版本号，且都是把原文的粗略说法
  「精确化」成模型知道的具体版本——这不是 ASR 错，是模型拿先验补的：

  7704952861028863242  WorkBuddy 8.0    证据：标题/口播/OCR 全文都没有 "8.0"
  7614062173521743154  GLM-4.5          原文口播是「GLM5」，摘要写成 4.5

  另外两条「查无版本号」经核实是等价表述，不能动：
  7582814231670623497  口播「16,12月最新版本」→ 16.12，是正确还原
  7207022392818896128  口播「原32…变成13块5」→ 13.5 元，是正确还原

本脚本只改这 2 条的摘要与要点，其余字段原样保留；faith_status 重置为 ''
（新摘要待检），交 faithfulness_check 下一轮重判。默认 dry-run。
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import store  # noqa: E402

DB = ROOT / "config/state/catalog.sqlite3"

FIX = {
    "7704952861028863242": {
        "summary": (
            "WorkBuddy 是能自主拆解并执行办公任务的 AI 智能体：把资料交给它，"
            "它会自己规划步骤、读写本地文件、调用常用办公工具并交付成品，"
            "用户只需审核结果。演示以 PPT 自动生成为例。"
        ),
        "points": [
            "把任务交给 AI 智能体，它会自主规划并拆解步骤，用户只审核结果",
            "能直接读写电脑内的本地文件，按类型整理并创建文件夹",
            "集成腾讯会议、企业微信等国内常用办公工具",
            "可处理多模态任务，一键完成文案、作图、剪辑等创作",
            "演示以 PPT 自动生成为例：丢进资料即可产出完整成品",
        ],
        "why": "原摘要「WorkBuddy 8.0 是专为生活办公设计的…」：8.0 无任何证据，"
               "「面向企业」被写成「生活办公」也与 OCR 相反",
    },
    "7614062173521743154": {
        "summary": (
            "演示用谷歌 Stitch 上传参考图生成 UI 设计稿并导出素材，再用 Trae "
            "搭配 GLM5 大模型把 HTML 页面复刻为 Vue 组件。"
        ),
        "points": [
            "在 Stitch 中上传参考图生成 UI 设计稿并导出 ZIP 作为素材",
            "用 Trae 搭建 Vue 项目",
            "把导出的 HTML 页面与 PNG 参考图放进项目目录",
            "用 GLM5 大模型把 HTML 页面复刻为 Vue 组件",
            "运行代码验证复刻效果",
        ],
        "why": "原摘要写「GLM-4.5」，口播原文只说「GLM5」，4.5 是模型补的版本号",
    },
}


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
        print(f"--- {nid}  {(row['title'] or '')[:40]}")
        print(f"  改前: {row['summary'][:80]}")
        print(f"  改后: {fix['summary'][:80]}")
        print(f"  原因: {fix['why']}")
        if not apply:
            continue
        store.save_summary(
            conn,
            uid=row["uid"],
            native_id=nid,
            summary=fix["summary"],
            points=fix["points"],
            value=row["value"] or "",
            tags=[t for t in (row["tags"] or "").split("|") if t],
            tools=json.loads(row["tools"]) if row["tools"] else [],
            questions=[q for q in (row["questions"] or "").split("|") if q],
            concepts=json.loads(row["concepts"]) if row["concepts"] else [],
            evidence=row["evidence"] or "",
            model=row["model"] or "manual-fix",
            source_len=row["source_len"] or 0,
            status="ok",
            platform=row["platform"] or "douyin",
            prompt_hash=(row["prompt_hash"] or "") + "-vfix",
        )
        conn.execute(
            "update summaries set faith_status='', faith_note='', needs_rewrite=0 "
            "where uid=?", (row["uid"],))
        conn.commit()

    if not apply:
        print("\n（dry-run；加 --apply 写库）")
        return
    print("\n已写库。faith 重置为待检。")


if __name__ == "__main__":
    main()
