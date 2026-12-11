"""只读审计：摘要与原始证据的支撑度（grounding）检测。

思路：把摘要切成中文 2~4 字片段，检查每个片段是否出现在
      「标题 + 口播 + 净画面文字」里。编造型摘要的片段命中率会异常低。
这不是新的判定口径，只是找可疑，不下结论。零写库。

输出分档：
  覆盖率 <0.15  极低（高度可疑：编造/串台）
  0.15~0.30     偏低
仅统计摘要长度 >= 30 字的条目（太短噪音大）。
"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.store import in_volume_where  # noqa: E402
from core.keyframe_text import onscreen_only  # noqa: E402

DB = Path("config/state/catalog.sqlite3")
CJK = re.compile(r"[\u4e00-\u9fa5]{2,}")
ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9\-\.]{2,}")
STOP = set("的 了 是 在 和 与 就 都 也 这 那 有 我 你 他 她 它 们 一个 可以 通过 以及 "
           "本条 内容 视频 图文 主要 展示 介绍 分享 提供 信息 核心 原图 画面 文字 "
           "针对 关于 相关 并且 但是 因为 所以 如果 没有 不能 无法 部分 一些".split())


def pieces(text):
    out = []
    for run in CJK.findall(text or ""):
        if run in STOP:
            continue
        # 2 字滑窗，外加 3/4 字
        for n in (2, 3):
            for i in range(len(run) - n + 1):
                g = run[i:i + n]
                if g in STOP:
                    continue
                out.append(g)
    for w in ASCII_WORD.findall(text or ""):
        out.append(w.lower())
    return out


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)
    q = (f"select i.native_id, i.title, i.ocr_text, i.media_kind, s.uid, s.summary, "
         f"s.status, s.faith_status, coalesce(t.text,'') tt, coalesce(t.polished,'') tp "
         f"from summaries s join items i using(uid) left join transcripts t on t.uid=i.uid "
         f"where {iv} and length(coalesce(s.summary,'')) >= 30")
    rows = conn.execute(q).fetchall()

    bad = []
    for r in rows:
        ev = " ".join([r["title"] or "", r["tt"], r["tp"], onscreen_only(r["ocr_text"] or "")])
        ev_l = ev.lower()
        ps = pieces(r["summary"])
        if not ps:
            continue
        hit = sum(1 for p in ps if p.lower() in ev_l)
        cov = hit / len(ps)
        bad.append((cov, r))

    bad.sort(key=lambda x: x[0])
    print(f"参与检测 {len(bad)} 条（进卷口径、摘要>=30字）")
    for label, lo, hi in [("极低 <0.15", 0.0, 0.15), ("偏低 0.15-0.30", 0.15, 0.30)]:
        sel = [b for b in bad if lo <= b[0] < hi]
        print(f"\n=== {label}  {len(sel)} 条")
        for cov, r in sel[:40]:
            print(f"  {cov:.2f} | {r['native_id']} | {r['media_kind']:5s} | "
                  f"{(r['title'] or '')[:26]:26s} | {r['status']}/{r['faith_status'] or '-'} "
                  f"| {(r['summary'] or '')[:60]}")


if __name__ == "__main__":
    main()
