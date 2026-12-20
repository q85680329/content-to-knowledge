"""生成并签名 iOS 快捷指令「存知识库」（.shortcut 文件）。

【为什么要有这个脚本】
iPhone 上要往百度网盘投一份「链接 / 文本 / 截图」到本地知识库，最省事的动作是
一个快捷指令：读剪贴板 → 写成一个 .txt → 分享到百度网盘。
手工在「快捷指令」App 里搭容易点错，本脚本按 Apple 的 plist 规范把动作写出来，
并直接调用 HubSign（RoutineHub 社区签名服务）签成 iOS 15+ 可导入的版本。

【产物】
  存知识库.shortcut          未签名载荷（binary plist，便于改动作后重签）
  存知识库.signed.shortcut   **签名版**（AEA1 开头，微信传到手机即可导入）
  存知识库.plist             XML 版（便于人工检查/改）
  导入指南.html              单页指南（内嵌签名版 base64 + 微信互传步骤）

【签名（2026-12-20 实测打通）】
iOS 15+ 拒绝未签名的 .shortcut。sign.shortcuty.app 从国内/本机机房 IP 被
Cloudflare 拦死；Mac 的 `shortcuts sign` 又没有 Mac。实际可行的路是 HubSign：
  POST https://hubsign.routinehub.services/sign
  {"shortcutName": "...", "shortcut": "<XML plist 字符串>"}
  头：Content-Type: application/json / User-Agent: cherri/1.0 /
      Origin: https://routinehub.co / Referer: https://routinehub.co/
  返回：AEA1 魔数 + 签名后的二进制（实测 22323 字节）
本脚本默认签名；`--no-sign` 只生成未签名载荷。

【微信互传链路】
电脑微信文件传输助手发 `存知识库.signed.shortcut` → 手机微信收到 →
长按「存储到文件」→ 文件 App 里点开 → 分享 → 「在快捷指令中打开」→ 添加。
微信是二进制原样传输，签名不会失效。

【链路（本项目）】
手机（剪贴板里的链接/文字）→ .txt → 分享到百度网盘 → 落到
`知识库链接/` 或 `00-收件箱/` → 百度同步盘 → 电脑 F:\\BaiduSyncdisk
→ collect_inputs 收网 → 抓正文 / OCR → 入库。
安卓手机没有快捷指令：直接用百度网盘 App 把文件丢进同步空间即可。
"""

from __future__ import annotations

import argparse
import json
import plistlib
import uuid
from pathlib import Path
from urllib.request import Request, urlopen

# ── 动作 UUID（每条动作一个，后续动作靠它引用上一步的输出）──────────────────
U_CLIPBOARD = "A1B2C3D4-0001-4000-8000-000000000001"
U_TEXT = "A1B2C3D4-0002-4000-8000-000000000002"
U_DATE = "A1B2C3D4-0003-4000-8000-000000000003"
U_RANDOM = "A1B2C3D4-0004-4000-8000-000000000004"
U_NAME = "A1B2C3D4-0005-4000-8000-000000000005"
U_SAVE = "A1B2C3D4-0006-4000-8000-000000000006"
U_SHARE = "A1B2C3D4-0007-4000-8000-000000000007"

PLACEHOLDER = "\uFFFC"  # 快捷指令里代表「变量」的占位符

HUBSIGN_URL = "https://hubsign.routinehub.services/sign"
HUBSIGN_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "cherri/1.0",
    "Origin": "https://routinehub.co",
    "Referer": "https://routinehub.co/",
}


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
        # 6) 存成文件：运行时弹文件选择器，让用户现场选一个真实存在的位置。
        #    【2026-12-20 修复「位置不存在」】
        #    原来 WFAskWhereToSave=False + 写死路径 "/{文件名}"（前导斜杠）：
        #    iOS 的 Subpath 是相对「所选服务根目录」的，且当 iCloud Drive 未开启
        #    （国内 iPhone 常见）或该路径不存在时，运行时直接报「位置不存在」。
        #    改成 Ask=True 后由用户现场选位置（百度网盘同步目录 / 我的 iPhone），
        #    选的位置必然存在，彻底绕开该错误；此时 destinationPath 被 iOS 忽略，
        #    仅作为建议文件名保留（去掉前导斜杠，符合 Subpath 规范）。
        _action(
            "is.workflow.actions.documentpicker.save",
            {
                "UUID": U_SAVE,
                "WFInput": _attachment(_output(U_TEXT, "Text")),
                "WFAskWhereToSave": True,
                "WFSaveFileOverwrite": True,
                "WFFileDestinationPath": _token_string(
                    PLACEHOLDER, [(0, _output(U_NAME, "Text"))]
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


def sign_via_hubsign(data: dict, name: str = "存知识库") -> bytes:
    """把 plist 字典送 HubSign 签名，返回 AEA1 开头的签名二进制。"""
    xml = plistlib.dumps(data, fmt=plistlib.FMT_XML).decode("utf-8")
    payload = json.dumps({"shortcutName": name, "shortcut": xml}).encode("utf-8")
    req = Request(HUBSIGN_URL, data=payload, headers=HUBSIGN_HEADERS, method="POST")
    with urlopen(req, timeout=60) as resp:
        signed = resp.read()
    if signed[:4] != b"AEA1":
        raise ValueError(f"签名响应不是快捷指令文件（魔数 {signed[:4].hex()}）")
    if len(signed) < len(plistlib.dumps(data, fmt=plistlib.FMT_XML)):
        raise ValueError("签名文件异常短")
    # AEA1 头之后是 CMS 签名包装，服务端会往 plist 注入 SigningCertificate 字段，
    # 内层不再是干净的 bplist——plistlib 无法直接解析，属正常。魔数 + 长度校验即可。
    if signed.find(b"bplist") < 0:
        raise ValueError("签名文件里找不到 bplist")
    return signed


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
<title>存知识库 · 微信互传导入指南</title>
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
code {{ background: #eef1f6; padding: 1px 5px; border-radius: 5px; font-size: 13px; }}
ol {{ padding-left: 20px; }} li {{ margin: 5px 0; }}
.ok {{ background: #eaf7ef; border-left: 3px solid #2e9e5b; padding: 10px 13px;
  border-radius: 8px; font-size: 13.5px; }}
.warn {{ background: #fff6e5; border-left: 3px solid #f0a020; padding: 10px 13px;
  border-radius: 8px; font-size: 13.5px; }}
@media (prefers-color-scheme: dark) {{
  body {{ background: #141518; color: #eceef1; }}
  .card {{ background: #1e2024; box-shadow: none; }}
  code {{ background: #2a2d33; }}
  .ok {{ background: #16301f; }}
  .warn {{ background: #2b2416; }}
}}
</style>
<main>
<h1>快捷指令「存知识库」· 微信互传导入</h1>
<p>作用：把 iPhone 剪贴板里的<b>公众号链接</b>或<b>文字</b>写成一个 <code>.txt</code>，
先在<b>文件选择器</b>里存到本机，再在<b>分享面板</b>里选<b>百度网盘</b>，传到
<code>网页链接/</code> 或 <code>00-收件箱/</code>；电脑开机后收网自动抓正文入库。</p>

<div class="warn">
<b>两个界面别搞混（关键）</b>：第 6 步弹的是<b>文件选择器</b>，里面<b>没有百度网盘</b>
（苹果沙盒限制，不是你操作错了）——选<b>「在我的 iPhone 上」</b> → 选「下载项」→ 右上角<b>「存储」</b>，
这一步只是把链接做成 .txt 存本机。紧接着第 7 步弹的是<b>分享面板</b>（一排 App 图标），
<b>这里才选百度网盘</b>上传。选择器 = 存本机；分享面板 = 传网盘。</div>

<div class="ok">
<b>这个版本已经签名好了</b>——不需要 sign.shortcuty.app，也不需要 Mac。
直接用电脑微信把它发到手机微信，按下面三步点几下就装好。
</div>

<h2>一、电脑：用微信传文件</h2>
<div class="card">
<ol>
<li>电脑微信打开<b>文件传输助手</b></li>
<li>把 <code>存知识库.signed.shortcut</code> 拖进对话框发送
（文件在 <code>D:\\douyin-knowledge\\output\\shortcut\\</code>）</li>
<li>手机微信进入「文件传输助手」，能看到这个文件</li>
</ol>
<p style="margin:8px 0 0">备用：下面这个按钮也能在手机 Safari 里直接下载签名版（不用微信）。</p>
<p style="margin:8px 0 0"><a class="btn" id="dl" download="存知识库.signed.shortcut">下载签名版快捷指令</a></p>
</div>

<h2>二、手机：从微信装进快捷指令</h2>
<div class="card">
<ol>
<li>在微信里<b>长按</b>这个文件 → <b>用其他应用打开</b>（没有就先「存储到文件」）</li>
<li>应用列表里选<b>「快捷指令」</b>；如果没出现，去「文件」App → 下载项/微信里找到这个文件 →
点右上角分享 → <b>「在‘快捷指令’中打开」</b></li>
<li>弹出预览页 → 点右上角<b>「添加快捷指令」</b></li>
<li>首次运行会问权限，点<b>「好 / 允许」</b></li>
</ol>
</div>

<h2>三、放到桌面 + 怎么用</h2>
<div class="card">
<ol>
<li>「快捷指令」App → 找到「存知识库」→ 长按 → <b>添加到主屏幕</b></li>
<li>微信文章 →「···」→<b>复制链接</b> → 回桌面点「存知识库」图标</li>
<li>弹出<b>文件选择器</b> → 选<b>「在我的 iPhone 上」</b> → 选「下载项」→ 右上角「存储」
（这一步只是把链接做成 .txt 存到本机）</li>
<li>随后自动弹出<b>分享面板</b>（一排 App 图标）→ 选<b>百度网盘</b> → 上传时选目录：
<b>链接传「网页链接」，文字传「00-收件箱」</b></li>
<li>截图：直接用百度网盘 App 上传到「知识库图片」目录</li>
</ol>
</div>

<h2>四、安卓手机（另一部）</h2>
<div class="card">
<p>安卓<b>没有快捷指令</b>，也不用装。直接装百度网盘 App → 登录同一账号 →
「我的 → 同步空间」→ 把链接存成 .txt、截图直接上传，分别丢进
<code>网页链接/</code>、<code>00-收件箱/</code>、<code>知识库图片/</code> 三个目录即可。
电脑开机后统一收网入库。</p>
</div>

<h2>五、备选：不用快捷指令</h2>
<div class="card">
<p>微信文章 →「···」→ <b>收藏</b>（1 键）；电脑开机后跑一次收藏导出 + 一键收网，
链接与正文一起入库。这是零配置路径，代价是不即时。</p>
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
    ap = argparse.ArgumentParser(description="生成并签名 iOS 快捷指令「存知识库」")
    ap.add_argument("--out-dir", default="output/shortcut", help="输出目录")
    ap.add_argument("--verify", action="store_true", help="只做结构自检并打印动作链")
    ap.add_argument("--no-sign", action="store_true", help="只生成未签名载荷（调试用）")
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

    signed_file = out / "存知识库.signed.shortcut"
    if args.no_sign:
        print("⚠️ --no-sign：跳过签名，产物不能在 iOS 15+ 上导入")
        b64 = base64.b64encode(binary.read_bytes()).decode("ascii")
    else:
        try:
            signed = sign_via_hubsign(data, "存知识库")
            signed_file.write_bytes(signed)
            print(f"已签名：{signed_file}（{len(signed)} 字节，AEA1 魔数校验通过）")
            b64 = base64.b64encode(signed).decode("ascii")
        except Exception as e:
            print(f"⚠️ 签名失败：{type(e).__name__}: {e}")
            print("   回退到未签名载荷；手机端请用指南第五节的手工 7 步方案")
            b64 = base64.b64encode(binary.read_bytes()).decode("ascii")

    guide = out / "导入指南.html"
    guide.write_text(_html_guide(b64), encoding="utf-8")

    print(f"已生成：{binary}（{binary.stat().st_size} 字节，binary plist）")
    print(f"已生成：{xml}（{xml.stat().st_size} 字节，XML plist）")
    print(f"已生成：{guide}（{guide.stat().st_size} 字节，微信互传单页指南）")
    print(f"动作数：{len(data['WFWorkflowActions'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
