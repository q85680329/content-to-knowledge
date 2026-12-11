#!/usr/bin/env python
"""A+B 结构化采集试点：A 侧（qwen3.5 VLM）独立入口，不进守护链。

2026-12-06 18:46 用户拍板「B 主 A 兜底 + A 不出 value + 四铁律」后的落地：
- 本脚本只产 A 的语义侧结果（每帧 types / interface_type / summary / param_names），
  **绝不产出参数值**；值由 B 的 RapidOCR bbox + 行聚类配对写入 pairs。
- blocks/pairs/diff 只由 B 写；semantic/interface_type 只由 A 写；A 不回改 B。
- 并存不覆盖：本脚本不写 items.ocr_text、不写 ocr_structured、不重建卷、不投递。
  产物只打印到 stdout，由试点人工核对；接渲染层属后续独立步骤（待 A1 拍板）。
- 失败一律 fail-closed：JSON 不可解析 / 语义校验不过 → 返回 None，不落库。

R33（2026-12-06 19:42 用户「按这个来」）：
- 单值 frame_type → frames[] 数组、每帧 types:[enum...] **多标签、允许空集**，
  与草案 §3 `frames[].layout` 对齐；修复「11.9% 混合帧被压成单标签」的结构性误判。
- 补 len(frames)==len(images) 显式校验：ollama / llama.cpp 的 JSON Schema 子集
  可能静默跳过 minItems，数组长度只能靠下游兜住（联网核实，未在本机实测）。
- A 只在 B 判不准时兜底、**不承担选帧**；选帧用条级文本信号 + 帧级纯 CPU 信号。
- 参数名互斥按「纯素材/装饰帧」判定，混合帧（photo+panel）不误杀。

参数：num_predict 1600（原关键帧 VLM 的 300 装不下结构化 JSON）、
num_ctx 按候选帧数算（≥16384）、temperature 0.1、think:false（chat_json 内置）。
真跑需要 ollama 在**用户交互会话**里启动（Agent 会话 spawn 必败 exit 5）。

用法：
  python scripts/pilot_structured_ocr.py                      # 默认内置自测，不联网
  python scripts/pilot_structured_ocr.py --images a.jpg b.jpg  # 真跑，只打印不写库
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

HOST = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"
TASK = "pilot_structured_ocr"

NUM_PREDICT = 1600
TEMPERATURE = 0.1
TOKENS_PER_FRAME = 1040      # check_toolchain 实测：长边 1024 的图最贵
PROMPT_OVERHEAD = 2400
CTX_ALIGN = 2048
MIN_NUM_CTX = 16384

VALID_FRAME_TYPES = {"panel", "tablature", "chart", "photo", "decor", "plain"}
INFO_FRAME_TYPES = {"panel", "tablature", "chart"}   # 信息帧：允许带参数名
# 四铁律第 1 条：这些字段只归 B / 渲染层，A 出现即越权。
FORBIDDEN_KEYS = {"value", "values", "params", "pairs", "blocks", "diff"}

# frames[] 数组 schema：多标签 + 逐帧独立，与草案 §3 对齐。
# 权衡：嵌套比扁平更易字段漂移，但「允许并存 / 空集」必须靠数组表达；
# 用 len 校验 + 逐帧语义校验在下游兜住形状，不依赖约束解码保证长度。
FRAME_ITEM_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "frame": {"type": "integer"},
        "types": {
            "type": "array",
            "items": {"type": "string", "enum": sorted(VALID_FRAME_TYPES)},
        },
        "interface_type": {"type": "string"},
        "summary": {"type": "string"},
        "param_names": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["frame", "types", "interface_type", "summary", "param_names"],
}

ARRAY_SCHEMA: dict = {
    "type": "object",
    "properties": {"frames": {"type": "array", "items": FRAME_ITEM_SCHEMA}},
    "required": ["frames"],
}

PROMPT = """这些是同一个抖音视频/图文按时间顺序排列的关键帧，共 {n} 张，依次编号 1~{n}。
只输出一个 JSON 对象，含 frames 数组；数组必须正好 {n} 个元素、一帧一个、按编号顺序，
不要解释、不要 Markdown。

frames 里每个元素的字段：
- frame：整数帧编号，从 1 到 {n}，不跳号、不重复。
- types：这一帧属于哪些类型，可以多选、也可以给空数组 []（判不准就留空，不要硬选）。
  可选值：panel(参数面板) / tablature(吉他谱等谱面) / chart(图表) /
  photo(壁纸/头像等纯图像素材) / decor(标题页/纯装饰) / plain(普通文字)。
  一帧同时是参数界面和谱面就写 ["panel","tablature"]，不要只选一个。
- interface_type：界面或内容类型，如「压缩器参数页」「六线谱」「设置步骤列表」；
  纯图像素材写「无」。
- summary：一句人话说明这帧讲了什么，不超过 80 字。
- param_names：这一帧画面上出现的参数名清单，只给名字（如 ["Threshold","Ratio"]），
  没有参数就给空数组 []。
硬约束：严禁输出任何数值、单位、阈值；不要输出 value / params / pairs / blocks 字段；
types 里出现 photo/decor 且没有任何信息帧类型时，param_names 必须是空数组。"""


def ctx_for_frames(frame_count: int) -> int:
    """按候选帧数算窗口：图像 token + prompt + 输出余量，向上对齐到 2048。"""
    need = frame_count * TOKENS_PER_FRAME + PROMPT_OVERHEAD + NUM_PREDICT
    aligned = ((need + CTX_ALIGN - 1) // CTX_ALIGN) * CTX_ALIGN
    return max(MIN_NUM_CTX, aligned)


def validate_semantic(obj: object, expected_frames: int | None = None) -> tuple[bool, str]:
    """下游语义校验（schema 只保证形状，这层才管「合不合规」+ 长度）。

    fail-closed：任何一条不过都返回 False，调用方不得落库 / 不得进卷。
    expected_frames 由调用方传入真实图片数：ollama 的 schema 子集可能静默跳过
    minItems，数组长度只能在这里兜住。
    """
    if not isinstance(obj, dict):
        return False, "非 dict"
    extra = FORBIDDEN_KEYS & set(obj)
    if extra:
        return False, f"顶层越权输出值/结构字段：{sorted(extra)}"
    frames = obj.get("frames")
    if not isinstance(frames, list):
        return False, "frames 非数组"
    if expected_frames is not None and len(frames) != expected_frames:
        return False, f"帧数不符：期望 {expected_frames}，实得 {len(frames)}"
    if not frames:
        return False, "frames 为空"

    for i, fr in enumerate(frames, start=1):
        if not isinstance(fr, dict):
            return False, f"第 {i} 帧非 dict"
        bad = FORBIDDEN_KEYS & set(fr)
        if bad:
            return False, f"第 {i} 帧越权输出值/结构字段：{sorted(bad)}"
        required = ("frame", "types", "interface_type", "summary", "param_names")
        missing = [k for k in required if k not in fr]
        if missing:
            return False, f"第 {i} 帧缺字段 {missing}"
        no = fr["frame"]
        if not isinstance(no, int) or isinstance(no, bool) or no != i:
            return False, f"第 {i} 帧编号非法：{no!r}（须连续从 1 递增）"
        types = fr["types"]
        if not isinstance(types, list):
            return False, f"第 {i} 帧 types 非数组"
        if len(types) != len(set(types)):
            return False, f"第 {i} 帧 types 有重复"
        illegal = [t for t in types if t not in VALID_FRAME_TYPES]
        if illegal:
            return False, f"第 {i} 帧 types 非法：{illegal}"
        it = fr["interface_type"]
        if not isinstance(it, str) or not it.strip():
            return False, f"第 {i} 帧 interface_type 为空"
        sm = fr["summary"]
        if not isinstance(sm, str) or not sm.strip():
            return False, f"第 {i} 帧 summary 为空"
        if len(sm) > 200:
            return False, f"第 {i} 帧 summary 过长 {len(sm)} 字"
        names = fr["param_names"]
        if not isinstance(names, list):
            return False, f"第 {i} 帧 param_names 非数组"
        if len(names) > 20:
            return False, f"第 {i} 帧 param_names 过多 {len(names)} 项"
        for name in names:
            if not isinstance(name, str) or not name.strip():
                return False, f"第 {i} 帧 param_names 含空项"
            if any(ch.isdigit() for ch in name):
                return False, f"第 {i} 帧参数名含数字，疑似把值写进名字：{name!r}"
            if len(name) > 40:
                return False, f"第 {i} 帧参数名过长：{name[:20]!r}"
        if len(set(names)) != len(names):
            return False, f"第 {i} 帧 param_names 有重复"
        # 纯素材/装饰帧不该有参数名；混合帧（含信息类型）不误杀。
        if names and types and not (set(types) & INFO_FRAME_TYPES):
            return False, f"第 {i} 帧纯素材/装饰帧不该有参数名"
    return True, "ok"


def describe_frames(images: list[bytes]) -> dict | None:
    """调 A 并校验。形状层或语义层任一失败 → None（不写库、不进卷）。"""
    from core.schema_llm import chat_json

    n = len(images)
    obj = chat_json(
        host=HOST,
        model=MODEL,
        prompt=PROMPT.replace("{n}", str(n)),
        schema=ARRAY_SCHEMA,
        images=images,
        num_predict=NUM_PREDICT,
        num_ctx=ctx_for_frames(n),
        temperature=TEMPERATURE,
        task=TASK,
    )
    if obj is None:
        print("[fail-closed] JSON 不可解析 / 空回复 / 网络异常", file=sys.stderr)
        return None
    ok, reason = validate_semantic(obj, expected_frames=n)
    if not ok:
        print(f"[fail-closed] 语义校验未过：{reason}", file=sys.stderr)
        return None
    return obj


def self_test() -> int:
    """内置样本静态验证，不联网、不调 ollama、不写任何文件。"""
    def fr(no, types, names=None, interface="压缩器参数页",
           summary="压缩器阈值与比例设置"):
        return {"frame": no, "types": types, "interface_type": interface,
                "summary": summary, "param_names": names if names is not None else []}

    valid2 = {"frames": [fr(1, ["panel", "tablature"], ["Threshold", "Ratio"]),
                         fr(2, ["photo"], [], "无", "壁纸展示画面")]}
    cases: list[tuple[str, object, int | None, bool]] = [
        ("合法：2 帧 + 多标签 + 帧数匹配", valid2, 2, True),
        ("合法：types 空集（判不准不硬选）",
         {"frames": [fr(1, [], [])]}, 1, True),
        ("合法：混合帧 photo+panel 带参数名不误杀",
         {"frames": [fr(1, ["photo", "panel"], ["Threshold"])]}, 1, True),
        ("帧数不符（minItems 被跳过的典型漏网）",
         {"frames": [fr(1, ["panel"], ["Threshold"])]}, 2, False),
        ("帧编号跳号",
         {"frames": [fr(2, ["panel"])]}, 1, False),
        ("顶层越权带 params",
         {**valid2, "params": [{"name": "Threshold", "value": "-18 dB"}]}, 2, False),
        ("帧内越权带 value",
         {"frames": [{**fr(1, ["panel"]), "value": "-18 dB"}]}, 1, False),
        ("types 非法值",
         {"frames": [fr(1, ["unknown"])]}, 1, False),
        ("types 重复",
         {"frames": [fr(1, ["panel", "panel"])]}, 1, False),
        ("纯装饰帧却给参数名",
         {"frames": [fr(1, ["decor"], ["Threshold"])]}, 1, False),
        ("参数名含数字",
         {"frames": [fr(1, ["panel"], ["Threshold -18"])]}, 1, False),
        ("summary 超长",
         {"frames": [fr(1, ["panel"], [], "压缩器参数页", "长" * 201)]}, 1, False),
        ("缺 frames",
         {"frame_type": "panel"}, 1, False),
        ("frames 为空",
         {"frames": []}, 0, False),
        ("非 dict（形状层失败）", None, 1, False),
    ]
    failed = 0
    for label, obj, n, expect_ok in cases:
        ok, reason = validate_semantic(obj, expected_frames=n)
        passed = ok == expect_ok
        failed += 0 if passed else 1
        print(f"  {'✓' if passed else '✗'} {label}: 期望 {'通过' if expect_ok else '拒收'}，"
              f"实得 {'通过' if ok else '拒收'}（{reason}）")
    print(f"\n自测：{len(cases) - failed}/{len(cases)} 通过；"
          f"ctx_for_frames(8)={ctx_for_frames(8)}，"
          f"ctx_for_frames(12)={ctx_for_frames(12)}")
    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="A+B 试点：A 侧结构化描述（不写库）")
    parser.add_argument("--images", nargs="+", type=Path,
                        help="关键帧图片路径；给出则真跑 VLM（只打印，不写库）")
    args = parser.parse_args()
    if not args.images:
        print("=== pilot_structured_ocr 内置自测（不联网）===")
        return self_test()
    images = [p.read_bytes() for p in args.images]
    print(f"真跑：{len(images)} 帧，num_predict={NUM_PREDICT}，"
          f"num_ctx={ctx_for_frames(len(images))}", flush=True)
    result = describe_frames(images)
    if result is None:
        print("无结果（fail-closed，未写库）")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("（仅打印，未写 items.ocr_text / ocr_structured / 卷 / ima）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
