#!/usr/bin/env python
"""致幻漂移判据回归测试（典型 / 边界 / 异常 三类样本）。

为什么必须有这套测试
--------------------
`core/drift.py` 的两条判据都是**启发式规则**，改动一个正则就可能
把「进一步」判成数字 1、把「B6600」判成 6600——这类回归不会报错，
只会静默地把好条目拒掉或用上编造内容，比崩溃危险得多。

本测试把已经踩过的坑逐条写成断言：
  典型：13→三 必须抓；三种写法等价必须放过
  边界：型号数字、切分差异、副词搭配、繁简转换
  异常：整段编造、退化重复、空串、超长文本
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core.drift import (  # noqa: E402
    audit,
    char_coverage,
    fabricated,
    numeric_rewrites,
    vanished_values,
)

FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------- 第 1 组：典型

def group_typical() -> None:
    print("\n[1] 典型：真数字漂移必须抓到")

    cases = [
        ("一共13个案例", "一共三个案例", "13→3"),
        ("13 个案例", "三个案例", "13→3（带空格）"),
        ("我测试了26个品牌", "我测试了二十六个品牌", "26→26 同值，不算"),
        ("支持 500 级", "支持五百级", "500→五百 同值，不算"),
        ("花了2000块", "花了1000块", "2000→1000 必须抓"),
        ("采样率 48000", "采样率 44100", "48000→44100 必须抓"),
    ]
    for raw, out, label in cases:
        rw = numeric_rewrites(raw, out)
        should_hit = "不算" not in label
        got = bool([r for r in rw if r.before and r.after])
        check(f"典型/{label}", got == should_hit,
              f"改写={[r.describe() for r in rw]}")

    # 语义反转：13 个案例 → 三个案例，必须阻断
    rep = audit("今天我们一共13个案例，三个维度", "今天我们一共三个案例，三个维度")
    check("典型/13→3 必须 blocking", not rep.ok, f"note={rep.note()}")


# ---------------------------------------------------------------- 第 2 组：边界

def group_boundary() -> None:
    print("\n[2] 边界：容易误报的形态必须放过")

    # 型号数字：紧邻字母的数字是型号一部分，改了也不是「数量漂移」
    for raw, out in [
        ("主板是B6600M迫击炮", "主板是B660M迫击炮"),
        ("显卡V10016G", "显卡 V100 16G"),
        ("编码H264和H265", "编码 H.264 和 H.265"),
        ("跑在N95上", "跑在 N95 上"),
    ]:
        rw = [r for r in numeric_rewrites(raw, out) if r.before and r.after]
        check(f"边界/型号不改判 {raw[:12]}", not rw, f"改写={[r.describe() for r in rw]}")

    # 切分差异：456 → 4,5,6 是同一个东西
    rw = [r for r in numeric_rewrites("从456开始", "从4、5、6开始") if r.before and r.after]
    check("边界/切分差异不判改写", not rw, f"改写={[r.describe() for r in rw]}")

    # 副词搭配：「进一步」「一起」「一定」不是数量
    for phrase in ["进一步写清楚", "一起做", "一定能行", "统一编号", "逐一检查"]:
        rw = numeric_rewrites(phrase, phrase)
        check(f"边界/副词不误判「{phrase}」", not rw, f"改写={[r.describe() for r in rw]}")

    # 时长/量词写法变化
    for raw, out in [("十分钟后", "10 分钟后"), ("三个小时", "3个小时")]:
        rw = [r for r in numeric_rewrites(raw, out) if r.before and r.after]
        check(f"边界/写法等价 {raw}", not rw, f"改写={[r.describe() for r in rw]}")

    # 繁转简不能被当成编造
    raw = "這個視頻我們來講解一下相關的設定"
    out = "这个视频我们来讲解一下相关的设定"
    cov, _ = char_coverage(raw, out)
    check("边界/繁转简不算编造", cov > 0.95 and not fabricated(raw, out), f"cov={cov:.2f}")

    # 加标点分句不能算编造
    rep = audit("今天我们来聊一下这个话题后面还有很多内容", "今天我们来聊一下这个话题，后面还有很多内容。")
    check("边界/只加标点不阻断", rep.ok, f"note={rep.note()}")

    # 对齐块切在数字中间：报出来的必须是完整数值，不能是碎片
    #
    # 2026-12-05 实锤 douyin:7603428185996315944：difflib 把对齐点落在
    # 「2020年」中间，原文块只剩 '0'、纠错块只剩 '4'，于是判据报出
    # 「0→4」这种谁都看不懂的原因（真实改动是 2020→2024）。
    # 碎片组合随机，同一处改动可以被报成任意一对数字，复核时无法判断。
    rep = audit("其次，2020年的长文本推理模型，无论是采用哪家",
                "其次，2024年的长文本推理模型，无论是采用哪家")
    check("边界/数字被切开仍报完整值", "2020→2024" in rep.summary(), rep.summary()[:60])

    # 小数点属于数字内部：12.5 与 12.50 同值，被切开也不能误判
    rep = audit("这个价格是12.5元一份，买两份", "这个价格是12.50元一份，买两份")
    check("边界/小数被切开不误报", rep.ok, rep.summary()[:60])


# ---------------------------------------------------------------- 第 3 组：异常

def group_abnormal() -> None:
    print("\n[3] 异常：编造与退化必须阻断")

    # 整段编造：原文是 ASR 重复退化，纠错却输出通顺教程
    raw = "业务业务业务业务业务业务业务业务业务业务业务业务"
    out = "今天咱们来聊聊图生视频，这可是个热门话题。大家经常问首尾帧怎么对齐，长宽比怎么设置。"
    rep = audit(raw, out)
    check("异常/整段编造必须阻断", not rep.ok, f"note={rep.note()}")

    # 幻觉句被"纠正"成另一段幻觉
    raw = "在评论中,请不吝点赞 订阅 转发 打赏支持明镜与点点栏目表现化分作规范"
    out = "有啦，齐耶耶音彩中塑料乾对词只会更辣瓜上干流行对一对系统识别圈乱马"
    rep = audit(raw, out)
    check("异常/幻觉换皮必须阻断", not rep.ok, f"note={rep.note()}")

    # 空串不能崩
    for a, b in [("", ""), ("正常内容", ""), ("", "正常内容")]:
        try:
            char_coverage(a, b)
            fabricated(a, b)
            numeric_rewrites(a, b)
            audit(a, b)
            ok = True
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"      空串异常: {type(exc).__name__}: {exc}")
        check(f"异常/空串不崩 {a[:4]!r}/{b[:4]!r}", ok)

    # 长文本性能与稳定性（12000 字，实际存在的最大转录量级）
    long_raw = ("我们来讲一下这个技巧，首先要打开软件，然后设置参数。" * 300)[:12000]
    long_out = long_raw.replace("软件", "应用程序")
    import time
    t0 = time.time()
    rep = audit(long_raw, long_out)
    elapsed = time.time() - t0
    check(f"异常/12000字耗时 {elapsed:.2f}s < 8s", elapsed < 8.0, f"{elapsed:.2f}s")
    check("异常/长文本正常改写不阻断", rep.ok, f"note={rep.note()}")


# ---------------------------------------------------------------- 第 5 组：批注泄漏

def group_commentary() -> None:
    print("\n[5] 批注泄漏：模型写进正文的旁白必须阻断")

    # 全部取自 2026-12-05 在真实库里逐条核对过的 20 条（精确度 100%）
    leaks = [
        "大脑身处有个地方叫做背侧中分合（注：应为背侧中缝），会自动释放血清素",
        '第三，Type、Control 加 I。（注：原文此处"Tab"疑似被听错为"Type"）',
        '录转写（应为"飞书妙记"或口误，但按硬性要求保留原样？根据语境应为"飞书"）',
        '把短的光轴做成这个形状（这里应该是"孔"被听成了"恐惧"，结合上下文应为"孔"）',
        "半减七和弦，相比相缩相思（此处保留原意指根音到三音）",
    ]
    for text in leaks:
        rep = audit("原文里根本没有这些内容，只是正常的口播词句而已", text)
        check(f"批注/必须阻断 {text[:16]}…", not rep.ok and "批注" in rep.summary(),
              f"note={rep.note()[:60]}")

    # 「当作」「说明」「可能」是正常词，不能误伤（实测「当作」在 16 条正常正文里出现）
    clean = [
        "我们大部分时间还是手写代码嘛，只拿 AI 当作辅助，已经习惯以 Vibe Coding 为主",
        "大部分人只是把豆包当作是能够聊天的百度，那真的就是太浪费了，只发挥出它 1% 的能力",
        "我用小星星原本的歌词，填进去当作副歌，然后后面我加了一段饶舌的 Verse",
    ]
    for text in clean:
        rep = audit(text, text)
        check(f"批注/正常用词不误判 {text[:14]}…", rep.ok, f"note={rep.note()[:60]}")


# ---------------------------------------------------------------- 第 6 组：长文本局部插入

def group_injection() -> None:
    print("\n[6] 长文本局部插入：比例判据稀释不到，只记不拒")

    # 构造 8000+ 字、句子各不相同的长文本（真实转录的样子）。
    # 不能用同一句重复 300 遍来测：那样对齐本身就有歧义——difflib 面对
    # 全等句子无法判断插入点在哪，插在哪都等价，测出来的结论没有意义。
    topics = ["软件设置", "参数调节", "素材导入", "字幕对齐", "音轨分离",
              "导出格式", "快捷键", "插件冲突", "显存占用", "渲染队列"]
    body = "".join(
        f"第{i}步我们要处理{topics[i % len(topics)]}的问题，先把对应的开关找出来再按实际情况调整。"
        for i in range(120)
    )
    cut = len(body) // 2
    raw = body
    injection = "顺便补充一句这个功能其实还有个隐藏用法很多人都不知道它能把整段素材一起批量处理掉。"
    injected = body[:cut] + injection * 3 + body[cut:]
    rep = audit(raw, injected)
    check("插入/长文本注入必须留痕", "插入" in rep.note(), f"note={rep.note()[:70]}")

    # 正常同值改写不应留痕，也不应阻断
    rep = audit(raw, raw.replace("第1步", "第一步"))
    check("插入/长文本正常改写不留痕", rep.ok and "插入" not in rep.note(),
          f"note={rep.note()[:70]}")

    # 繁简差异不得造出假插入（原文繁体、纠错稿简体的真实形态）
    hant = "這張 Private Space 來聽聽看這支近年崛起的靈魂樂團是怎麼成為西岸硬漢的新頭號"
    repo = audit(hant, hant)
    check("插入/繁体原文不因繁简差异误报", repo.ok and "插入" not in repo.note(),
          f"note={repo.note()[:70]}")


# ---------------------------------------------------------------- 第 4 组：不变量

def group_invariant() -> None:
    print("\n[4] 不变量：同值写法必须恒等价")

    pairs = [
        ("12.5", "12.50"),
        ("4万", "40000"),
        ("3千", "3000"),
        ("七十六中", "76中"),
        ("2x", "2 x"),
        ("1分钟", "一分钟"),
    ]
    for raw, out in pairs:
        rw = [r for r in numeric_rewrites(raw, out) if r.before and r.after]
        check(f"不变量/同值等价 {raw}={out}", not rw, f"改写={[r.describe() for r in rw]}")


def group_vanished() -> None:
    print("\n[7] 数值全篇消失：位置无关，长文本稀释不到")

    # 实锤漏洞（2026-12-05）：6912 字的整篇被合并成一个对齐块，
    # span 远超 60 被降级为 advisory，于是「一共13个案例」被改成
    # 「一共三个案例」也能拿到 polish_status='ok' 入库。
    # 用同样形态的长文本复现：整篇都被改写措辞，句子级对齐全部失配。
    base = ("今天的这部分内容我们讲的是方案的细节还有实现的路径"
            "以及过程中遇到的一些问题和对应的处理办法。") * 120
    raw = "Hello大家好,今天这个视频一共13个案例,详细的给大家解读Gemini的技巧。" + base
    out = "Hello 大家好，今天这个视频，一共三个案例。详细的给大家解读 Gemini 的技巧。" + base
    check("消失/长文本 13→三 必须阻断", not audit(raw, out).ok,
          f"note={audit(raw, out).note()[:60]}")
    check("消失/13 出现在消失清单", "13" in vanished_values(raw, out),
          str(vanished_values(raw, out)[:4]))

    # 写法拆分不是值改写：1920*1080 → 1920 x 1080
    check("消失/分辨率写法拆分不误判",
          not vanished_values("分辨率1920*1080的屏幕", "分辨率 1920 x 1080 的屏幕"))

    # 「第一个…第三个」的 1、3 曾被拼成 13，把真漂移洗白——间隔含汉字必须拒绝豁免
    check("消失/中文量词不拼成数值",
          not vanished_values("第一个讲完了，第二个讲完了", "第一课讲完了，第二课讲完了"))

    # 同一数值在输出里出现多次，不能因为次数不等就报消失（多重集陷阱）
    check("消失/出现次数不等不算消失",
          not vanished_values("一共500人", "一共500人，另有500人，还有500人"))

    # 正常纠错删掉「一个」这类量词，不该触发
    check("消失/删量词不误判",
          not vanished_values("我们先看一个例子，再讲一个例子",
                              "我们先看例子，再讲例子"))

    # 值真的被整段吞掉：必须报
    check("消失/单位数值被吞必须报",
          "300" in vanished_values("三个网卡的速度大概都是300兆", "三个网卡的速度大概都是兆"))

    # 空串与短文本不能崩
    check("消失/空串不崩", vanished_values("", "") == [])
    check("消失/单字数字不进清单",
          vanished_values("一共有三个人", "一共有个人") == [])

    # 型号数字的本侧不对称误报（2026-12-05 实测把技术类条目全误伤）：
    # 原文「弯2.2」前面是汉字算数值，纠错稿「Wan2.2」前面是字母被型号规则
    # 排除，于是 2.2 被判「消失」。消失判据必须两侧同口径（都含型号数字）。
    check("消失/型号改写不算消失（弯2.2→Wan2.2）",
          not vanished_values("大模型是弯2.2,也就是弯视频大模型",
                              "大模型是 Wan2.2，也就是 Wan 视频大模型"))
    check("消失/型号改写不算消失（千问3.7→Qwen3.7）",
          not vanished_values("千问3.7 Text Embedding",
                              "Qwen3.7 Text Embedding"))


def main() -> int:
    group_typical()
    group_boundary()
    group_abnormal()
    group_invariant()
    group_commentary()
    group_injection()
    group_vanished()
    print()
    if FAILED:
        print(f"失败 {len(FAILED)} 项：")
        for name in FAILED:
            print(f"  - {name}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
