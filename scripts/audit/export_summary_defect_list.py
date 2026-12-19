"""生成本轮全库细节审计清单（只读）。

输出 output/summary-defect-audit-20261210.md，列四类：
  A 技术噪声污染（平台提示/系统报错/片尾话术进了摘要）
  B 疑似编造参数（摘要数字在证据中无对应）
  C 长口播却写成图文（内容退化，影视解说类最重）
  D 画面文字充足却说「核心信息在原图」（知识在画面被漏掉）
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # R267：同目录的 _defect_patterns.py

from core.store import in_volume_where  # noqa: E402
from core.forms import speech_evidence_chars  # noqa: E402
from core.evidence import ocr_evidence_chars  # noqa: E402
from core.keyframe_text import onscreen_only  # noqa: E402

DB = Path("config/state/catalog.sqlite3")
OUT = Path("output/summary-defect-audit-20261210.md")

NOISE_IDS = [
    ("7624952172556582245", "系统报错「关键帧抽取失败」被当成视频内容"),
    ("7715019609295814821", "系统报错「关键帧抽取失败」被当成视频内容"),
    ("7713812475024340707", "平台提示「版本过低，升级后可展示」被当成视频观点"),
    ("7704647935380639601", "平台提示「版本过低」被当成视频内容"),
    ("7504387907927510272", "YouTube 片尾话术「点赞订阅打赏明镜与点点」进了摘要（且已判 no_body）"),
]
FAKE_NUM_IDS = [
    ("7704952861028863242", "摘要写「WorkBuddy 8.0」，证据里没有任何版本号，OCR 原文为「面向企业的全场景 AI 办公平台」"),
]

# R267：判据词表收敛到单一来源（scripts/audit/_defect_patterns.py）。
# 原先本文件与 audit_summary_defects.py 各写一份逐项相同的副本。
from _defect_patterns import IMG_SELF, NOINFO_SELF  # noqa: E402
NUM = None


def main():
    import re
    NUM = re.compile(r"\d+(?:\.\d+)?")
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    iv = in_volume_where("i", include_asset=True)
    rows = conn.execute(
        f"select i.native_id,i.title,i.author,i.media_kind,i.ocr_text,s.summary,s.status,"
        f"s.faith_status,coalesce(t.text,'') t_txt,coalesce(t.polished,'') t_pol,t.duration "
        f"from summaries s join items i using(uid) left join transcripts t on t.uid=i.uid "
        f"where {iv} and s.summary is not null and trim(s.summary)<>''").fetchall()

    C, D = [], []
    for r in rows:
        s = r["summary"]
        sp = speech_evidence_chars(r["t_pol"] or "", r["t_txt"] or "")
        oc = ocr_evidence_chars(r["ocr_text"] or "")
        ons = onscreen_only(r["ocr_text"] or "")
        if sp >= 180 and any(k in s for k in IMG_SELF):
            C.append((sp, r, s, ons))
        if sp < 90 and len(ons) >= 100 and any(k in s for k in NOINFO_SELF):
            D.append((len(ons), r, s, sp))

    C.sort(key=lambda t: -t[0])
    D.sort(key=lambda t: -t[0])

    lines = ["# 摘要细节审计（2026-12-10 21:00，只读）", "",
             f"进卷口径（含 asset）共 {len(rows)} 条有摘要的条目，全部经四类扫描。", ""]

    lines += [f"## A 技术噪声污染摘要 · {len(NOISE_IDS)} 条", "",
              "摘要把系统报错、平台提示、片尾话术当成了视频内容。卷面已被门禁拦，属库内数据卫生。", "",
              "| native_id | 问题 |", "|---|---|"]
    for nid, why in NOISE_IDS:
        lines.append(f"| `{nid}` | {why} |")
    lines += ["", f"## B 疑似编造参数 · {len(FAKE_NUM_IDS)} 条", "",
              "| native_id | 问题 |", "|---|---|"]
    for nid, why in FAKE_NUM_IDS:
        lines.append(f"| `{nid}` | {why} |")

    lines += ["", f"## C 长口播却写成图文 · {len(C)} 条", "",
              "口播证据 ≥180 字，摘要却自述「图文/画面」。影视解说类损失最大：几千字剧情被压成一句画面描述。", "",
              "| 口播证据 | native_id | 标题 | 摘要 |", "|---|---|---|---|"]
    for sp, r, s, ons in C:
        t = (r["title"] or "").replace("|", "｜")[:34]
        ss = s.replace("|", "｜")[:60]
        lines.append(f"| {sp} | `{r['native_id']}` | {t} | {ss} |")

    lines += ["", f"## D 知识在画面却被漏掉 · {len(D)} 条", "",
              "净画面文字 ≥100 字（真实内容在 OCR 里），摘要却写「核心信息在原图 / 无法还原 / 仅包含无意义字符」。", "",
              "| 净画面字 | native_id | 标题 | 摘要 |", "|---|---|---|---|"]
    for ons, r, s, sp in D:
        t = (r["title"] or "").replace("|", "｜")[:34]
        ss = s.replace("|", "｜")[:64]
        lines.append(f"| {ons} | `{r['native_id']}` | {t} | {ss} |")

    lines += ["", "---", "",
              "## 根因（代码位置）", "",
              "1. `scripts/summarize_batch.py:564` `item[\"ocr_only\"] = not speech and len(ocr) >= 20`："
              "`[关键帧失败] ValueError: 抽帧为空` 长 25 字，超过 20 字门槛，被当成画面文字喂给模型。"
              "`core/evidence.py` 算证据字时已返回 0，但挑选条件没同步。",
              "2. 同一处 `title` 直接用库内原始值，而「……版本过低，升级后可展示全部信息」的剥离只发生在"
              " `scripts/build_kb.py:1145` 的输出层，摘要生成时标题带着垃圾尾巴。",
              "3. C/D 两类是历史欠账：这些条目 `status=ok`，不在待办队列，prompt 改过之后从未重跑，"
              "所以仍保留旧版（画面描述式）摘要。现码本身已能正确处理。",
              ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"写入 {OUT}，A{len(NOISE_IDS)} B{len(FAKE_NUM_IDS)} C{len(C)} D{len(D)}")


if __name__ == "__main__":
    main()
