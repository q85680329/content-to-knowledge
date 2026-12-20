"""生成 iOS 快捷指令「存知识库」（.shortcut 文件）。

【为什么要有这个脚本】
iPhone 上要往百度网盘投一份「链接 / 文本 / 截图」到本地知识库，最省事的动作是
一个快捷指令：读剪贴板 → 写成一个 .txt → 分享到百度网盘。
手工在「快捷指令」App 里搭容易点错，本脚本按 Apple 的 plist 规范把动作写出来。

【产物】
  存知识库.shortcut      二进制 plist（Apple 的原生格式）
  存知识库.plist         XML 版（便于人工检查/改）

【重要：签名】
iOS 15+ 拒绝**未签名**的 .shortcut —— 导入会报「不支持导入未签名的快捷指令」。
签名只有两条路：
  ① macOS 的 `shortcuts sign`（需要 iCloud 登录，Windows 上做不了）；
  ② 第三方签名服务（如 sign.shortcuty.app）或自签 CA 路线。
本脚本只负责**生成未签名的载荷**，签名由上面两条路完成。

【链路（本项目）】
手机（剪贴板里的链接/文字）→ .txt → 分享到百度网盘 → 落到
`知识库链接/` 或 `00-收件箱/` → 坚果云/百度同步盘 → 电脑 F:\\BaiduSyncdisk
→ collect_inputs 收网 → 抓正文 / OCR → 入库。
"""

from __future__ import annotations

import argparse
import plistlib
import uuid
from pathlib import Path

# ── 动作 UUID（每条动作一个，后续动作靠它引用上一步的输出）──────────────────
U_CLIPBOARD = "A1B2C3D4-0001-4000-8000-000000000001"
U_TEXT = "A1B2C3D4-0002-4000-8000-000000000002"
U_DATE = "A1B2C3D4-0003-4000-8000-000000000003"
U_RANDOM = "A1B2C3D4-0004-4000-8000-000000000004"
U_NAME = "A1B2C3D4-0005-4000-8000-000000000005"
U_SAVE = "A1B2C3D4-0006-4000-8000-000000000006"
U_SHARE = "A1B2C3D4-0007-4000-8000-000000000007"

PLACEHOLDER = "\uFFFC"  # 快捷指令里代表「变量」的占位符


def _output(uuid_: str, name: str) -> dict:
    """引用某条动作的输出。"""
    return {"Type": "ActionOutput", "OutputUUID": uuid_, "OutputName": name}


def _magic(kind: str) -> dict:
    """引用系统内置变量（CurrentDate / Clipboard / ExtensionInput）。"""
    return {"Type": kind}


def _attachment(value: dict) -> dict:
    """裸引用（变量选择器类参数用这种）。"""
    return {"WFSerializationType": "WFTextTokenAttachment", "Value": value}


def _token_string(text: str, refs: list[tuple[int, dict]]) -> dict:
    """带变量的文本参数。

    text 里每个 U+FFFC 是一个占位符，refs 与之一一对应：
    (占位符在 UTF-16 码元里的起始下标, 引用对象)。
    """
    return {
        "WFSerializationType": "WFTextTokenString",
        "Value": {
            "string": text,
            "attachmentsByRange": {f"{{{off}, 1}}": ref for off, ref in refs},
        },
    }


def _action(identifier: str, params: dict, uuid_: str) -> dict:
    return {
        "WFWorkflowActionIdentifier": identifier,
        "WFWorkflowActionParameters": {"UUID": uuid_, **params},
    }


def build_shortcut() -> dict:
    """组装快捷指令的 plist 根字典。"""
    actions = [
        # 1) 取剪贴板（微信里「复制链接」/「拷贝正文」之后，点桌面图标触发）
        _action("is.workflow.actions.getclipboard", {"UUID": U_CLIPBOARD}, U_CLIPBOARD),
        # 2) 文本：把剪贴板内容变成纯文本（后续所有文本参数都引用它）
        _action(
            "is.workflow.actions.gettext",
            {
                "UUID": U_TEXT,
                "WFTextActionText": _token_string(
                    PLACEHOLDER, [(0, _output(U_CLIPBOARD, "Clipboard"))]
                ),
            },
            U_TEXT,
        ),
        # 3) 日期：yyyyMMdd-HHmm（文件名用，排序友好）
        _action(
            "is.workflow.actions.format.date",
            {
                "UUID": U_DATE,
                "WFDateFormatStyle": "Custom",
                "WFDateFormat": "yyyyMMdd-HHmm",
                "WFDate": _attachment(_magic("CurrentDate")),
            },
            U_DATE,
        ),
        # 4) 随机数：避免同一分钟内两次投递撞名
        _action(
            "is.workflow.actions.number.random",
            {
                "UUID": U_RANDOM,
                "WFRandomNumberMinimum": 1000,
                "WFRandomNumberMaximum": 9999,
            },
            U_RANDOM,
        ),
        # 5) 文件名：投递-20261220-1712-4821.txt
        #    「投递-」3 字符 → 第 1 个占位符下标 3；「-」再占 1 位 → 第 2 个下标 5
        _action(
            "is.workflow.actions.gettext",
            {
                "UUID": U_NAME,
                "WFTextActionText": _token_string(
                    f"投递-{PLACEHOLDER}-{PLACEHOLDER}.txt",
                    [
                        (3, _output(U_DATE, "Formatted Date")),
                        (5, _output(U_RANDOM, "Random Number")),
                    ],
                ),
            },
            U_NAME,
        ),
        # 6) 存成文件：写到「快捷指令」文件夹（iCloud Drive/快捷指令/）
        _action(
            "is.workflow.actions.documentpicker.save",
            {
                "UUID": U_SAVE,
                "WFInput": _attachment(_output(U_TEXT, "Text")),
                "WFAskWhereToSave": False,
                "WFSaveFileOverwrite": True,
                "WFFileDestinationPath": _token_string(
                    f"/{PLACEHOLDER}", [(1, _output(U_NAME, "Text"))]
                ),
            },
            U_SAVE,
        ),
        # 7) 分享 → 用户选「百度网盘」→ 选目标文件夹（网页链接/ 或 00-收件箱/）
        _action(
            "is.workflow.actions.share",
            {
                "UUID": U_SHARE,
                "WFInput": _attachment(_output(U_SAVE, "Saved File")),
            },
            U_SHARE,
        ),
    ]

    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2700.0.4",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": 61440,
            "WFWorkflowIconStartColor": 4282601983,
        },
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": [],
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": [],
        "WFWorkflowHasOutputFallback": False,
        "WFQuickActionSurfaces": [],
        "WFWorkflowName": "存知识库",
    }


def _resolve_token_string(value: dict) -> str:
    """把带变量的文本参数还原成可读模板（用于自检）。

    「投递-{Formatted Date}-{Random Number}.txt」这种形态，
    顺便验证：占位符个数 == attachmentsByRange 条目数、下标按 UTF-16 码元对得上。
    """
    inner = value["Value"]
    text: str = inner["string"]
    atts = inner.get("attachmentsByRange", {})
    # UTF-16 码元下标 → 真正的字符下标
    units = text.encode("utf-16-le")
    out: list[str] = []
    for off in sorted(range(0, len(units), 2)):
        i = off // 2
        key = f"{{{i}, 1}}"
        if key in atts:
            ref = atts[key]
            if ref.get("Type") == "ActionOutput":
                out.append("{" + str(ref.get("OutputName", "?")) + "}")
            else:
                out.append("{" + str(ref.get("Type", "?")) + "}")
        else:
            out.append(text[i])
    return "".join(out)


def verify(data: dict) -> list[str]:
    """自检：结构、引用、占位符是否自洽。返回问题列表（空 = 全对）。"""
    problems: list[str] = []
    actions = data["WFWorkflowActions"]
    uuids = {a["WFWorkflowActionParameters"]["UUID"]: a for a in actions}

    for a in actions:
        ident = a["WFWorkflowActionIdentifier"]
        params = a["WFWorkflowActionParameters"]
        for key, val in params.items():
            if not isinstance(val, dict):
                continue
            if val.get("WFSerializationType") == "WFTextTokenString":
                inner = val["Value"]
                text = inner["string"]
                atts = inner.get("attachmentsByRange", {})
                n_ph = text.count(PLACEHOLDER)
                if n_ph != len(atts):
                    problems.append(
                        f"{ident}: 占位符 {n_ph} 个但附件 {len(atts)} 个，对不上")
                units = len(text.encode("utf-16-le")) // 2
                for key2 in atts:
                    start = int(key2.strip("{}").split(",")[0])
                    if start >= units:
                        problems.append(f"{ident}: 附件下标 {start} 超出文本长度 {units}")
                    ref = atts[key2]
                    if ref.get("Type") == "ActionOutput":
                        if ref.get("OutputUUID") not in uuids:
                            problems.append(
                                f"{ident}: 引用了不存在的动作 UUID {ref.get('OutputUUID')}")
                    elif ref.get("Type") not in ("CurrentDate", "Clipboard", "ExtensionInput"):
                        problems.append(f"{ident}: 未知引用类型 {ref.get('Type')}")
            elif val.get("WFSerializationType") == "WFTextTokenAttachment":
                ref = val["Value"]
                if ref.get("Type") == "ActionOutput" and ref.get("OutputUUID") not in uuids:
                    problems.append(f"{ident}.{key}: 引用了不存在的动作 UUID")

    return problems


def _html_guide(b64: str) -> str:
    """一页式导入指南（自包含单文件，手机 Safari 直接打开）。"""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>存知识库 · 快捷指令导入指南</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 15px/1.7 -apple-system, "PingFang SC", system-ui, sans-serif;
  margin: 0; padding: 22px 18px 60px; background: #f6f7f9; color: #1b1c1e; }}
main {{ max-width: 620px; margin: 0 auto; }}
h1 {{ font-size: 20px; margin: 0 0 6px; }}
h2 {{ font-size: 16px; margin: 26px 0 8px; padding-left: 9px; border-left: 3px solid #2f7cf6; }}
p, li {{ font-size: 14px; }}
.card {{ background: #fff; border-radius: 12px; padding: 14px 16px; margin: 10px 0;
  box-shadow: 0 1px 3px rgba(0,0,0,.07); }}
a.btn {{ display: inline-block; background: #2f7cf6; color: #fff; text-decoration: none;
  padding: 11px 16px; border-radius: 10px; font-size: 15px; font-weight: 500; }}
a.btn.ghost {{ background: #eef2f8; color: #2f7cf6; }}
code {{ background: #eef1f6; padding: 1px 5px; border-radius: 5px; font-size: 13px; }}
ol {{ padding-left: 20px; }} li {{ margin: 5px 0; }}
.warn {{ background: #fff6e5; border-left: 3px solid #f0a020; padding: 10px 13px;
  border-radius: 8px; font-size: 13.5px; }}
@media (prefers-color-scheme: dark) {{
  body {{ background: #141518; color: #eceef1; }}
  .card {{ background: #1e2024; box-shadow: none; }}
  code {{ background: #2a2d33; }}
  .warn {{ background: #2b2416; }}
}}
</style>
<main>
<h1>快捷指令「存知识库」· 导入指南</h1>
<p>作用：把 iPhone 剪贴板里的<b>公众号链接</b>或<b>文字</b>写成一个 <code>.txt</code>，
再分享到<b>百度网盘</b>的 <code>网页链接/</code> 或 <code>00-收件箱/</code> 目录；
电脑开机后收网自动抓正文入库。</p>

<div class="warn">
<b>为什么不能直接双击安装</b>：iOS 15 起，苹果要求快捷指令文件<b>必须带苹果签名</b>，
未签名的 <code>.shortcut</code> 会被系统拒绝（提示「不支持导入未签名的快捷指令」）。
签名要么用 Mac 的 <code>shortcuts sign</code>，要么用下面的第三方签名服务（30 秒）。
<br>不想折腾签名？直接看最后一节的<b>「7 步照抄」</b>——在快捷指令 App 里手工搭出来的
快捷指令<b>自带签名</b>，不存在这个问题。
</div>

<h2>一、下载文件</h2>
<div class="card">
<a class="btn" id="dl" download="存知识库.shortcut">下载 存知识库.shortcut</a>
<p style="margin:10px 0 0">下载后出现在「文件」App（我的 iPhone → 下载项）。</p>
</div>

<h2>二、签名（iOS 15+ 必需）</h2>
<div class="card">
<ol>
<li>Safari 打开 <a href="https://sign.shortcuty.app" target="_blank">sign.shortcuty.app</a></li>
<li>点上传，选择刚下载的 <code>存知识库.shortcut</code></li>
<li>签名完成后会自动弹出「快捷指令」预览 → 点<b>「添加快捷指令」</b></li>
</ol>
<p style="margin:8px 0 0;font-size:13px;color:#666">该服务把你的文件传到第三方服务器做签名，
本文件不含任何密钥或隐私内容。</p>
</div>

<h2>三、放到桌面</h2>
<div class="card">
<ol>
<li>打开「快捷指令」App → 找到「存知识库」</li>
<li>长按 → <b>添加到主屏幕</b>（桌面出现图标，点一下就运行）</li>
<li>微信文章 →「···」→<b>复制链接</b> → 回桌面点「存知识库」图标</li>
<li>弹出分享面板 → 选<b>百度网盘</b> → 选目录：<b>链接存「网页链接」，文字存「00-收件箱」</b></li>
</ol>
</div>

<h2>四、备选：7 步照抄（在 App 里手工搭）</h2>
<div class="card">
<ol>
<li><b>获取剪贴板</b>（无参数）</li>
<li><b>文本</b> → 文本栏里插入「剪贴板」变量（点文本框右侧的 <code>＋</code> 选「剪贴板」）</li>
<li><b>格式化日期</b> → 格式选「自定义」→ <code>yyyyMMdd-HHmm</code></li>
<li><b>随机数</b> → 最小 1000 / 最大 9999</li>
<li><b>文本</b> → 填 <code>投递-</code> + 格式化日期 + <code>-</code> + 随机数 + <code>.txt</code></li>
<li><b>存储文件</b> → 文件=第 2 步的文本；关闭「询问保存位置」；子路径 <code>/</code> + 第 5 步的文件名</li>
<li><b>分享</b> → 内容=上一步存好的文件</li>
</ol>
<p style="margin:8px 0 0;font-size:13px;color:#666">在 App 里搭出来的不用签名，导入/运行零障碍。</p>
</div>

<h2>五、备选：完全不用快捷指令</h2>
<div class="card">
<p>微信文章 →「···」→ <b>收藏</b>（1 键）；电脑开机后跑一次收藏导出 + 一键收网，
链接与正文一起入库。这是零配置路径，代价是不即时（开机后统一处理）。</p>
</div>

<script>
const b64 = "{b64}";
const bin = atob(b64);
const arr = new Uint8Array(bin.length);
for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
const blob = new Blob([arr], {{ type: "application/octet-stream" }});
const url = URL.createObjectURL(blob);
const a = document.getElementById("dl");
a.href = url;
a.addEventListener("click", () => setTimeout(() => URL.revokeObjectURL(url), 60000));
</script>
</main>
</html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 iOS 快捷指令「存知识库」")
    ap.add_argument("--out-dir", default="output/shortcut", help="输出目录")
    ap.add_argument("--verify", action="store_true", help="只做结构自检并打印动作链")
    args = ap.parse_args()

    data = build_shortcut()
    problems = verify(data)

    print("动作链（还原后的模板）：")
    for a in data["WFWorkflowActions"]:
        ident = a["WFWorkflowActionIdentifier"].split(".")[-1]
        params = a["WFWorkflowActionParameters"]
        bits = []
        for key, val in params.items():
            if isinstance(val, dict) and val.get("WFSerializationType") == "WFTextTokenString":
                bits.append(f"{key}={_resolve_token_string(val)!r}")
            elif key != "UUID":
                bits.append(f"{key}={val}")
        print(f"  {ident:<12} {' | '.join(bits)}")

    if problems:
        print("自检问题：")
        for p in problems:
            print("  ✗", p)
    else:
        print("自检：全部通过（引用、占位符、下标都对得上）")

    if args.verify:
        return 1 if problems else 0

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    binary = out / "存知识库.shortcut"
    with binary.open("wb") as f:
        plistlib.dump(data, f, fmt=plistlib.FMT_BINARY, sort_keys=False)

    xml = out / "存知识库.plist"
    with xml.open("wb") as f:
        plistlib.dump(data, f, fmt=plistlib.FMT_XML, sort_keys=False)

    import base64
    b64 = base64.b64encode(binary.read_bytes()).decode("ascii")
    guide = out / "导入指南.html"
    guide.write_text(_html_guide(b64), encoding="utf-8")

    print(f"已生成：{binary}（{binary.stat().st_size} 字节，binary plist）")
    print(f"已生成：{xml}（{xml.stat().st_size} 字节，XML plist）")
    print(f"已生成：{guide}（{guide.stat().st_size} 字节，单页导入指南）")
    print(f"动作数：{len(data['WFWorkflowActions'])}")
    print("⚠️ iOS 15+ 需要**签名**才能导入外部文件：macOS 上 `shortcuts sign -i 存知识库.shortcut "
          "-o 签名版.shortcut -m anyone`，或用第三方签名服务（手机 Safari 打开 "
          "sign.shortcuty.app 选文件即可）。在 App 里手工搭出来的快捷指令自带签名，无需此步。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
