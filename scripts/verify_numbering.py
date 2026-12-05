# -*- coding: utf-8 -*-
"""Q58/Q59 验收：在真实库的临时快照上验证编号稳定性与目录/正文一致性。"""
import sys
import re
import random
import tempfile
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")

from core.store import backup_database, connect  # noqa: E402

real = Path("config/state/catalog.sqlite3")

with tempfile.TemporaryDirectory() as td:
    snap = Path(td) / "snap.sqlite3"
    backup_database(real, snap)

    import build_kb  # noqa: E402
    build_kb.DB = snap  # 快照上跑，真实库零风险

    def capture():
        rows = build_kb.load_rows()
        content = build_kb.load_content()
        for row in rows:
            build_kb.clean_row(row)
            row["_cls"] = build_kb.classify(row)
        folders, inbox, junk = build_kb.plan(rows, content)
        diag = None
        for r in rows:
            if r["uid"] == "douyin:q59test":
                diag = ("rows有该条", r.get("_cls"), bool(r.get("desc")))
        for r in inbox:
            if r["uid"] == "douyin:q59test":
                diag = (diag or ()) + ("inbox",)
        for r in junk:
            if r["uid"] == "douyin:q59test":
                diag = (diag or ()) + ("junk:" + str(build_kb.junk_reason(r)),)
        mapping = {}
        for f in folders:
            for vol in f.volumes:
                for row, extra, no, _text in vol["blocks"]:
                    mapping[row["uid"]] = no
        return folders, mapping, diag

    folders1, m1, _d1 = capture()
    print(f"基线：{len(m1)} 条编号已捕获")

    # 插入 1 条测试数据：标题带 ai 域关键词 → 落进 AI与效率 夹（模拟中间插入）
    with connect(snap) as conn:
        conn.execute(
            "insert into items (uid, platform, native_id, title, bucket, first_seen) "
            "values ('douyin:q59test','douyin','q59test',"
            "'Q59插入稳定性测试 ChatGPT 提示词教程','AI与效率','2026-12-05')"
        )
    folders2, m2, diag = capture()
    diff = [(u, m1[u], m2.get(u)) for u in m1 if m2.get(u) != m1[u]]
    assert not diff, f"插入导致编号漂移: {diff[:5]}"
    assert "douyin:q59test" in m2, f"新条目未获得编号, 诊断={diag}"
    assert m2["douyin:q59test"].startswith("11-"), "新条目应落 AI与效率(11) 夹"
    print(f"插入后重排：其余 {len(m1)} 条编号零变化；新条目编号 {m2['douyin:q59test']}（领域夹内）")

    # Q58 验收：抽 5 个卷，目录行与正文 ### 行号逐一相等
    toc_re = re.compile(r"^(\d{2}-\d{4})　", re.M)
    body_re = re.compile(r"^### (\d{2}-\d{4})｜", re.M)
    random.seed(7)
    all_vols = [(f, v) for f in folders2 for v in f.volumes]
    for f, v in random.sample(all_vols, min(5, len(all_vols))):
        text = build_kb.volume_markdown(f, v, len(f.volumes))
        head = text.split("---")[0]
        toc = toc_re.findall(head)
        body = body_re.findall(text)
        assert toc == body, f"{f.name}-{v['index']} 目录/正文编号不一致"
        print(f"  PASS {f.name}-{v['index']}：{len(toc)} 个目录行 = {len(body)} 个正文行")

    # related 引用可解析：每处引用都指向存在的稳定编号
    ref_count = 0
    nos_all = set(m2.values())
    for f in folders2:
        for vol in f.volumes:
            for row, extra, no, _t in vol["blocks"]:
                for ref in extra.get("related") or []:
                    assert ref in nos_all, f"{no} 引用了不存在的编号 {ref}"
                    ref_count += 1
    print(f"  PASS related 引用 {ref_count} 处全部指向存在的稳定编号")

print("Q58+Q59 验收全部通过（快照上验证，真实库未动）")
