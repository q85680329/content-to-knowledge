"""转录净化模块的回归用例。

为什么要有这个文件：净化会**改写正文**，改错了就是内容损坏。
2026-12-05 就出过一次事故——collapse_alternating 用「按词下标算删除区间」
的方式重建文本，在长文本上把 277 字截成 38 字，还报告「无改动」，
差点把整条转录写坏。

所以这里把「不能误伤」写成断言：
  - 歌词/诗歌等正常英文长句不能被改；
  - 正常枚举（CPU、GPU、RAM）不能被改；
  - 短重复（重复 2 次）不能被改；
  - 真正的退化必须被清理，且清理后内容必须合理（不只剩残片）。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 输出里有 ✓ / ✗。被 selfcheck 以管道方式调用时，Python 默认按系统 GBK
# 编码写 stdout，遇到这两个符号直接 UnicodeEncodeError，整个测试以
# Traceback 退出 → selfcheck 报「F1 净化回归测试失败」。在控制台里直接
# 跑却看不出来（终端已是 UTF-8）。固定成 UTF-8，两种调用方式结论一致。
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.transcript_clean import (  # noqa: E402
    ALL_TERMS,
    TERM_WRONG,
    clean_transcript,
    collapse_alternating,
    collapse_repeats,
    to_simplified,
)

FAILED: list[str] = []


def expect(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name} — {detail}")
        FAILED.append(name)


def main() -> int:
    print("[1] 繁简统一")
    out, n = to_simplified("我們這個時間點實際上應該這樣做")
    expect("繁体转简体", out == "我们这个时间点实际上应该这样做", out)
    expect("替换字数正确", n == 12, str(n))
    out2, n2 = to_simplified("简体中文保持不变")
    expect("简体不被改动", out2 == "简体中文保持不变" and n2 == 0, out2)
    out3, _ = to_simplified("")
    expect("空串安全", out3 == "", repr(out3))

    print("\n[2] 术语校准")
    out, fixes = clean_transcript("这个软件简直汤爆了").text, None
    expect("汤爆→夯爆", "夯爆" in out, out)
    out = clean_transcript("用了 Gremini 和 Teenage").text
    expect("Gremini→Gemini", "Gemini" in out, out)
    expect("Teenage→Grok", "Grok" in out, out)
    # 原文本来就正确的专名不能被改坏
    out = clean_transcript("刚装上反重力Antigravity的朋友").text
    expect("Antigravity 保持", "Antigravity" in out and "Anti-Gravity" not in out, out)

    print("\n[3] 重复词清理（应该清理的）")
    out = clean_transcript("MIDI、CPU、CPU、CPU、CPU、CPU，然后继续").text
    expect("连续重复压成一个", "CPU、CPU" not in out and "CPU" in out, out)
    out = clean_transcript(
        "ChatGPT、GPT-4o、Claude、Grok、Teenage、Grok、Teenage、Grok、Teenage").text
    expect("交替循环被清理", out.count("Teenage") == 0, out)
    out = clean_transcript("No no no no no no no").text
    expect("单词全重复被压缩", out.strip().lower() == "no", repr(out))

    print("\n[4] 重复词清理（不能误伤的）")
    safe_cases = [
        ("英文歌词", "I need somebody to heal, somebody to know, somebody to have, somebody to hold."),
        ("歌名重复", "Dada Baldy,Dada Baldy,Dada Masokin,Dada Message,Rather my poems"),
        ("硬件枚举", "支持 CPU、GPU、RAM、SSD 四种硬件规格"),
        ("短重复2次", "好的好的，我们继续看下一个"),
        ("正常句子", "今天讲三个要点，第一个是效率，第二个是准确，第三个是稳定。"),
        ("中英混说", "我用 ChatGPT 和 Claude 对比了一下，效果还不错。"),
    ]
    for name, text in safe_cases:
        result = clean_transcript(text)
        expect(f"{name} 不被改", not result.changed or result.text == text,
               f"变成：{result.text[:70]}")

    print("\n[5] 关键回归：长文本不得被截短（2026-12-05 事故）")
    # 真实退化样本：前缀 MCP、RUN + 3 词周期 MIDI、FUNK、GENU 循环 12 轮
    long_degenerate = ("MCP、RUN、" + "MIDI、FUNK、GENU、" * 12)
    collapsed, removed = collapse_alternating(long_degenerate)
    expect("退化长文本被压缩", len(collapsed) < len(long_degenerate),
           f"{len(long_degenerate)} → {len(collapsed)}")
    expect("压缩后仍保留内容", len(collapsed) >= 10, f"只剩 {len(collapsed)} 字")
    expect("压缩计数正确", removed > 0, f"removed={removed}")
    expect("不留重复分隔符", "、、" not in collapsed, collapsed[:60])
    # 整段就是一个周期（7 词）循环 —— 周期上限 8，必须也能识别
    whole_cycle = ("MCP、RUN、MIDI、GENU、MIDI、FUNK、GENU、" * 12)
    collapsed2, removed2 = collapse_alternating(whole_cycle)
    expect("整段周期也能压缩", len(collapsed2) < len(whole_cycle),
           f"{len(whole_cycle)} → {len(collapsed2)}")
    # 正常长文本绝不能被截短
    normal_long = "这是" + "一段正常的中文内容" * 200 + "结束。"
    kept, removed3 = collapse_alternating(normal_long)
    expect("正常长文本不变", kept == normal_long and removed3 == 0,
           f"长度 {len(normal_long)} → {len(kept)}，removed={removed3}")

    print("\n[6] 术语表自洽性")
    # 错写表的键不该同时是规范表的键（否则「原文已对」与「原文错写」判定打架）
    wrong_keys = {k.lower() for k in TERM_WRONG}
    canonical_keys = {k.lower() for k in ALL_TERMS if k not in TERM_WRONG}
    overlap = wrong_keys & canonical_keys
    expect("错写表与规范表键不重叠", not overlap, str(overlap))
    expect("错写表条目正确", TERM_WRONG.get("汤爆") == "夯爆", str(TERM_WRONG.get("汤爆")))
    # 错写表的正确值不应本身是错写表的键
    bad_target = [k for k, v in TERM_WRONG.items() if v.lower() in wrong_keys]
    expect("错写表的纠正目标不是错写", not bad_target, str(bad_target))

    print("\n[7] collapse_repeats 不越界")
    src = "AAA、BBB、CCC"
    out, n = collapse_repeats(src)
    expect("无重复时不改", out == src and n == 0, f"{out} n={n}")

    print()
    if FAILED:
        print(f"失败 {len(FAILED)} 项：")
        for name in FAILED:
            print(f"  ✗ {name}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
