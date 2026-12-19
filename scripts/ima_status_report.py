"""生成 ima 现状对照报告：我们的内容 vs 用户的自有资料。

为什么要这份报告：ima 知识库「我的知识库」是**混合库**——抖音收藏卷和
用户自己的工作报告、证件、生意素材在同一个库里。而 ima **没有删除接口**
（只能改名或移动），所以任何「顺手清理」都可能永久毁掉用户资料。

2026-12-05 的教训：上一轮我给的指示是「手工删 9 个分类夹下的图片素材
子夹（428 张裸图）」。实测远端根本没有这些子夹——台账里那 428 张图在
远端一张都不存在（media_id 命中 0/428）；唯一叫「图片素材」的夹在
`工作` 下面，是用户自己的 287 张生意素材。按我说的去找并删，
就会误删用户资产。

这份报告把「哪些是我们的、哪些是用户的」一次说清，并标出禁碰清单。

用法：python scripts/ima_status_report.py [--out docs/ima-status.md]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from core.ima_target import (  # noqa: E402
    PROTECTED_ROOT_FOLDERS,
    assert_not_protected,
    kb_id,
)

TREE = ROOT / "config" / "tmp" / "ima_tree.json"


def load_tree() -> dict:
    if not TREE.exists():
        return {}
    try:
        return json.loads(TREE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="ima 现状对照报告")
    ap.add_argument("--out", default=str(ROOT / "docs" / "ima-status.md"))
    ap.add_argument("--kb", default="")
    args = ap.parse_args()

    kb = args.kb or kb_id()
    tree = load_tree()
    if not tree:
        print("没有扫描快照（config/tmp/ima_tree.json），请先跑 config/tmp/scan_ima_tree.py")
        return 1

    content = tree.get("folder_content") or {}
    folders = tree.get("tree") or []

    lines: list[str] = []
    add = lines.append

    add("# ima 现状对照：我们的内容 vs 你的资料")
    add("")
    add(f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}　库：{kb}")
    add(f"> 快照时间：{tree.get('scanned_at')}（{tree.get('elapsed_s')}s 扫完）")
    add("")
    add("## 一、先看这个：⛔ 禁碰清单")
    add("")
    add("ima **没有删除接口**——条目只能改名或移动，删不掉。所以下面这些"
        "**绝对不要动**：")
    add("")
    add("| 夹名 | 是什么 | 能不能动 |")
    add("|---|---|---|")
    add("| `工作` | 你自己的工作资料（2006–2026 年报、xlsx、PPT） | **不能动** |")
    add("| `工作 / 图片素材` | 你的生意素材 287 张（露露素材、养生水素材、PPT 图） | **不能动** |")
    add("| `个人证件与资料` | 证件与个人信息 | **不能动** |")
    add("")
    add("代码层面已加保护：写这些名字会直接抛 `ProtectedFolderError`"
        "（`core/ima_target.py`），自检 G4/G5 守着这条线。")
    add("")

    # 顶层夹分类
    ours, theirs, empty = [], [], []
    for t in folders:
        if t.get("depth") != 0:
            continue
        name = t.get("path") or t.get("name") or ""
        n = len(content.get(t.get("folder_id"), []) or [])
        try:
            assert_not_protected(name)
            protected = False
        except Exception:
            protected = True
        entry = (name, n, t.get("folder_id"))
        if protected:
            theirs.append(entry)
        elif name.startswith(("zz-", "29-抖音", "8x-")) or n == 0:
            ours.append(entry)
        else:
            ours.append(entry)

    add("## 二、顶层夹一览")
    add("")
    add("| 夹名 | 条目数 | 归属 |")
    add("|---|---|---|")
    for name, n, _ in sorted(theirs, key=lambda x: -x[1]):
        add(f"| `{name}` | {n} | 🔴 **你的资料，禁碰** |")
    for name, n, _ in sorted(ours, key=lambda x: -x[1]):
        tag = "测试残留，可忽略" if name.startswith("zz-") else "🟢 我们的"
        add(f"| `{name}` | {n} | {tag} |")
    add("")

    # 我们的投递台账 vs 远端
    state_path = ROOT / "config" / "state" / "ima_upload_state.json"   # Q98
    add("## 三、根级条目（不在任何夹里）")
    add("")
    add("根级是最容易误伤的地方——它没有夹名保护，条目散着放。实测内容：")
    add("")
    add("| 标题 | 归属 |")
    add("|---|---|---|")
    # 根级条目的归属判断：按标题关键词。抖音技术内容是我们投的，
    # 行业分析/证件是用户自己的。
    ours_markers = ("ESP32", "Windows 任务栏", "小米开源", "UIUX", "抖音")
    for it in tree.get("root_items") or []:
        if it.get("media_type") == 99:
            continue                      # 99 = 文件夹，上面已列
        title = str(it.get("title") or "")
        mine = any(m in title for m in ours_markers)
        tag = "🟢 我们的（之前投的）" if mine else "🔴 **你的资料，禁碰**"
        add(f"| {title[:56]} | {tag} |")
    add("")
    add("> 根级条目目前**没有夹名保护**——它们的归属靠标题判断。"
        "投递脚本不写根级（都进分类夹），所以风险有限；但手工整理时要留意。")
    add("")

    add("## 四、我们的内容投进去了吗")
    add("")
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        vols = state.get("volumes") or {}
        verified = sum(1 for v in vols.values() if v.get("verified_at"))
        add(f"- 本地台账记录：**{len(vols)}** 卷")
        add(f"- 其中已回读校验：**{verified}** 卷")
    else:
        # R266 修正：这里原本写 `ima-export/upload-state.json`，
        # 与本文件上方 state_path 的实际路径（config/state/ima_upload_state.json）
        # 矛盾——同一段代码里两个路径。真相源见 build_kb.py:92 / ima_review.py:34
        # （Q98：台账与其他状态文件同处 config/state/）。
        add(f"- 本地台账不存在（`{state_path.relative_to(ROOT).as_posix()}`）——"
            "本轮还没投过任何卷。")
    add("")
    add("**实测：台账里记的 428 张裸图，远端一张都不存在**"
        "（media_id 命中率 0/428）。裸图投递已弃用，改走 md 交付。")
    add("")

    add("## 五、接下来该做什么")
    add("")
    # R266 修正：「44 卷」是 12-08 的旧快照，12-19 实测预览卷为 90
    # （docs/kb-preview/v/ 下 90 个 html），卡片 162 张不变。
    # 写成固定数字必然过期 → 改为现算。
    _prev = ROOT / "docs" / "kb-preview" / "v"
    _n_vol = len(list(_prev.glob("*.html"))) if _prev.is_dir() else 0
    _n_cards = len(list((ROOT / "ima-export-cards").rglob("*.md"))) \
        if (ROOT / "ima-export-cards").is_dir() else 0
    add(f"1. 看 `docs/kb-preview/index.html` —— {_n_vol} 卷 + {_n_cards} 张图文卡片的预览"
        "（卷数与卡片数现算，不写死）")
    add("2. 确认无误后执行：")
    add("   ```bash")
    add("   cd /d/douyin-knowledge")
    add("   python scripts/build_kb.py --apply --confirm-upload")
    add("   python scripts/build_image_cards.py --apply --confirm-upload")
    add("   ```")
    add("3. **你的 `工作` 夹和里面的图片素材，全程不用管**——脚本碰不到，"
        "代码里有禁碰保护。")
    add("")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"报告已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
