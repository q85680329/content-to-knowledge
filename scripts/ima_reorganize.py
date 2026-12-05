"""ima 知识库结构重组（批次 A）。

为什么要用脚本而不是手工点：
1. ima **没有删除接口**，夹建错就是永久占位，操作必须留痕可核对；
2. 操作有 30+ 步（改名、建夹、移动），手工漏一步就留下半成品结构；
3. 脚本可复跑——每步先查现状，已达成的跳过，中途断了接着跑。

幂等与留痕：状态写 config/state/ima_reorg.json，每次成功即落盘。

目标结构（2026-12-05 20:15 实测 ima 支持多级目录后重做）：
    我的知识库/
    ├ 抖音/                      ← 一级：平台
    │   ├ 01 AI 与效率/            ← 二级：分类
    │   ├ 02 音乐与乐器/ …
    │   └ 10 综述与简报/
    ├ 待复核/                    ← 根级隔离区（跨平台）
    ├ 90 归档/                   ← 被替换的旧卷
    ├ 99 测试/                   ← PoC / 探针产物
    └ 用户手工区（工作 / 行业观察与竞品研究 / 渠道与经销商 / 8x-WPS云盘 /
                AI 工具与效率）—— 一律不动

用法：
    python scripts/ima_reorganize.py --dry-run   # 只看要做什么
    python scripts/ima_reorganize.py --apply     # 真执行
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import ima_openapi as io  # noqa: E402
from core.ima_target import kb_id  # noqa: E402  Q90：kb_id 单一来源

KB_ID = kb_id()
STATE_FILE = ROOT / "config" / "state" / "ima_reorg.json"

# ---------------------------------------------------------------- 步骤表
#
# 复用旧夹的原因：ima 不能删夹，也不能移动夹（move 对文件夹返回 220001）。
# 所以根级那几个「zz-」探针夹是宝贵的空位——改名复用比新建更干净，
# 否则根目录会永久多出几个同名重复夹。

# (旧名, 新名, 期望父路径)——期望父路径空串表示根级
RENAMES = [
    ("zz-结构测试-父", "抖音", ""),
    ("zz-探针-子", "01 AI 与效率", "抖音"),
    ("zz-探针-孙-改名", "工具与工作流", "抖音/01 AI 与效率"),
    ("zz-结构测试-父(空)", "待复核", ""),
    ("29-抖音-待复核", "90 归档", ""),
    ("zz-空壳测试(不可删)", "99 测试", ""),
]

# 批次 A 先建了「01…10」这套编号，批次 B 又按 slot 号建了「11…19」，
# 两套编号不一致 → 平台夹下出现 9 个空的重复夹。ima 不能删夹，只能消化。
#
# 消化办法：空夹改名成对应分类的**归档区**（`11 AI 与效率 · 归档`）。
# 归档夹不必在分类夹之下——move_knowledge 的 dst_folder_id 可以是任意夹，
# 旧卷 move 进去照样能用，语义也清楚（「AI 与效率 的旧卷在这里」）。
# 「10 综述与简报」保持原名，正好是批次 E/F 的综述与简报落点。
#
# 编号体系以 slot 号为准（11…20）：条目稳定号是 `{slot:02d}-{seq}`（如 11-3357），
# 夹名与领域号对齐，目录和正文才对得上（Q59）。
RENAMES_SLOT = [
    ("01 AI 与效率", "11 AI 与效率 · 归档"),
    ("02 音乐与乐器", "12 音乐与乐器 · 归档"),
    ("03 数码与工具", "13 数码与工具 · 归档"),
    ("04 购物与种草", "17 购物与种草 · 归档"),
    ("05 设计与影像", "14 设计与影像 · 归档"),
    ("06 生活与形象", "15 生活与形象 · 归档"),
    ("07 户外与出行", "16 户外与出行 · 归档"),
    ("08 影视与读书", "18 影视与读书 · 归档"),
    ("09 体育与竞技", "19 体育与竞技 · 归档"),
]

# (父路径, 夹名)——在指定父路径下建；父路径下的同名夹已存在就跳过。
#
# 编号以 **slot 号**为准（11…19），与条目稳定号 `{slot:02d}-{seq}` 同源：
# 目录、卷标题、条目号三者对齐才不会出现「目录写 11、正文写 01」这种对不上。
# 「10 综述与简报」（批次 A 建的空夹）保留原名，作为批次 E/F 的落点；
# 「20 其他」由 build_kb 在真有溢出条目时自动建，不预先占位。
CREATES = [
    ("抖音", "11 AI 与效率"),
    ("抖音", "12 音乐与乐器"),
    ("抖音", "13 数码与工具"),
    ("抖音", "14 设计与影像"),
    ("抖音", "15 生活与形象"),
    ("抖音", "16 户外与出行"),
    ("抖音", "17 购物与种草"),
    ("抖音", "18 影视与读书"),
    ("抖音", "19 体育与竞技"),
]

# 杂物的归位：(源夹路径, 条目标题前缀, 目标夹路径)
# 源夹路径空串表示根目录。目标夹必须已存在。
# 按「标题前缀」匹配而不是记死 media_id——media_id 稳定，但标题更易读也更易核。
MOVES = [
    # 快消 / 饮料 / 行业分析 → 行业观察与竞品研究
    ("", "元气森林", "行业观察与竞品研究"),
    # 这篇开头是引号不是「元气森林」，得单独一条，否则前缀匹配漏掉
    ("", "“做减法”", "行业观察与竞品研究"),
    ("", "饮料大盘下滑", "行业观察与竞品研究"),
    ("", "在售品项做到历年最少", "行业观察与竞品研究"),
    ("", "一瓶饮料还没定型", "行业观察与竞品研究"),
    ("", "一罐配料表只有香蕉", "行业观察与竞品研究"),
    ("", "现在的饮料", "行业观察与竞品研究"),
    ("", "把自然的颜色做成果冻", "行业观察与竞品研究"),
    ("", "硬控9000万年轻人", "行业观察与竞品研究"),
    ("", "娃哈哈最危险的信号", "行业观察与竞品研究"),
    ("", "咱家果源正在起势", "行业观察与竞品研究"),
    # 技术 / 工具类微信文章 → AI 工具与效率（用户手工夹）
    ("", "想做会聊天、有表情", "AI 工具与效率"),
    ("", "用了三天，我把 Windows", "AI 工具与效率"),
    ("", "小米开源项目", "AI 工具与效率"),
    ("", "UIUX年轻化", "AI 工具与效率"),
    # 工作产物
    ("", "大连办事处李洪冰最新", "工作"),
    # 抖音收藏页链接 → 抖音平台夹
    ("", "在抖音记录美好生活", "抖音"),
    # 与抖音收藏相关的会话记录 → 99 测试（是过程产物，不是知识）
    ("", "以下是我抖音收藏", "99 测试"),
    # REPLACE PoC 残留（原在探针夹里，改名后随「抖音」夹带过来）→ 99 测试
    ("抖音", "zz-测试-REPLACE-PoC", "99 测试"),
]


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"steps": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def tree_index(kb_id: str, *, skip_prefixes: tuple[str, ...] = ("工作", "AI 工具与效率"),
               max_depth: int = 3) -> tuple[dict[str, str], dict[str, list[dict]]]:
    """扫一次全库，返回 (路径→folder_id, folder_id→条目列表)。

    skip_prefixes：用户手工区不递归下去。「工作」下有 170+ 个夹，
    全扫一遍要 6 分钟，而重组脚本根本不需要它们的内容——只要它们的 id。
    max_depth：同理，防止深层树把扫描拖成几十分钟。
    """
    paths: dict[str, str] = {}
    contents: dict[str, list[dict]] = {}
    visited: set[str] = set()

    def walk(parent_id: str, prefix: str, depth: int) -> None:
        items = io.list_knowledge(kb_id, folder_id=parent_id, limit=50)
        contents[parent_id] = items
        if depth >= max_depth:
            return
        for it in items:
            if it.get("media_type") != io.FOLDER_TYPE:
                continue
            name = str(it.get("title") or "")
            fid = str(it.get("media_id") or "")
            if not name or not fid or fid in visited:
                continue
            visited.add(fid)
            path = f"{prefix}{name}"
            paths[path] = fid
            if name in skip_prefixes:
                # 跳过区也要记下它自己的条目（否则复核时显示 0 条），
                # 只是不再往下递归。
                contents[fid] = io.list_knowledge(kb_id, folder_id=fid, limit=50)
                continue
            walk(fid, f"{path}/", depth + 1)

    walk("", "", 0)
    return paths, contents


def find_by_path(paths: dict[str, str], path: str) -> str:
    """按路径或夹名找 folder_id。

    先按完整路径找，再按 basename 找（唯一匹配才采用）。
    basename 匹配是必要的：步骤表里写的是「zz-探针-子」这种简称，
    而实际路径是「抖音/zz-探针-子」。
    """
    if path in paths:
        return paths[path]
    norm = "/".join(part.strip() for part in path.split("/"))
    if norm in paths:
        return paths[norm]
    base = norm.rsplit("/", 1)[-1]
    cands = [fid for p, fid in paths.items() if p.rsplit("/", 1)[-1] == base]
    return cands[0] if len(cands) == 1 else ""


def parent_of(paths: dict[str, str], folder_id: str) -> str:
    """反查某夹的父路径。"""
    for p, fid in paths.items():
        if fid == folder_id:
            return p.rsplit("/", 1)[0] if "/" in p else ""
    return ""


def rename_in_index(paths: dict[str, str], folder_id: str, new_name: str) -> None:
    """改名后同步本地路径索引——避免每改一次名就重扫全库（要 6 分钟）。

    必须连子孙的前缀一起改：父夹改名后，「抖音/01 AI 与效率」这种
    路径才不会停留在旧的父名上，否则后续步骤按新路径找不到夹。
    """
    old_path = ""
    for p, fid in paths.items():
        if fid == folder_id:
            old_path = p
            break
    if not old_path:
        return
    parent = old_path.rsplit("/", 1)[0] if "/" in old_path else ""
    new_path = f"{parent}/{new_name}" if parent else new_name
    for p in list(paths):
        if p == old_path or p.startswith(old_path + "/"):
            paths[new_path + p[len(old_path):]] = paths[p]
            del paths[p]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真执行；缺省只演练")
    ap.add_argument("--kb", default=KB_ID)
    args = ap.parse_args()
    kb = args.kb

    state = load_state()
    steps = state.setdefault("steps", {})

    print(f"扫描知识库 {kb} …")
    paths, contents = tree_index(kb)
    print(f"当前 {len(paths)} 个夹\n")

    # ---------------------------------------------------------- 1. 改名
    def do_renames(table, title, expect_parent_of=None):
        print(title)
        for old, new in table:
            expect_parent = expect_parent_of(old) if expect_parent_of else ""
            key = f"rename:{old}->{new}"
            src = find_by_path(paths, old)
            if not src:
                dst = find_by_path(paths, new)
                if dst:
                    steps[key] = {"done": True, "note": "已是新名"}
                    print(f"  = {old} → {new}（已是新名，跳过）")
                    continue
                print(f"  ! 找不到「{old}」，跳过")
                steps[key] = {"done": False, "error": "源不存在"}
                continue
            # 改名不能移动位置，父路径只能校验
            actual_parent = parent_of(paths, src)
            if expect_parent and actual_parent != expect_parent:
                print(f"  ! 「{old}」当前在「{actual_parent or '根'}」下，"
                      f"期望「{expect_parent}」——夹不能移动，只能改名，请人工核对")
                steps[key] = {"done": False, "error": f"父路径不符：实际 {actual_parent}"}
                continue
            if not args.apply:
                print(f"  - {old} → {new}（父：{actual_parent or '根'}）")
                rename_in_index(paths, src, new)   # 演练也更新索引，让后续步骤能查到新名
                continue
            try:
                io.rename_knowledge(kb, src, new)
            except io.ImaError as exc:
                print(f"  ✗ {old} → {new} 失败：{exc}")
                steps[key] = {"done": False, "error": str(exc)}
                continue
            steps[key] = {"done": True, "at": time_stamp()}
            save_state(state)
            rename_in_index(paths, src, new)
            print(f"  ✓ {old} → {new}")

    do_renames(
        [(o, n) for o, n, _ in RENAMES],
        "【1】复用旧夹改名",
        expect_parent_of=lambda old: next(
            (p for o, n, p in RENAMES if o == old), ""
        ),
    )

    # ------------------------------------------------- 1b. 消化重复编号空夹
    do_renames(
        RENAMES_SLOT,
        "\n【1b】消化重复编号的空夹（批次 A 的 01…09 → 各分类归档区）",
        expect_parent_of=lambda old: "抖音",
    )

    # ---------------------------------------------------------- 2. 建分类夹
    print("\n【2】在「抖音」下建分类夹")
    for parent, name in CREATES:
        key = f"create:{parent}/{name}"
        parent_id = find_by_path(paths, parent)
        if not parent_id:
            print(f"  ! 父夹「{parent}」不存在")
            steps[key] = {"done": False, "error": "父夹不存在"}
            continue
        child_path = f"{parent}/{name}"
        if find_by_path(paths, child_path):
            print(f"  = {child_path}（已存在，跳过）")
            steps[key] = {"done": True, "note": "已存在"}
            continue
        if not args.apply:
            print(f"  - 建 {child_path}")
            continue
        try:
            fid = io.create_folder(kb, name, parent_id)
        except io.ImaError as exc:
            print(f"  ✗ 建 {child_path} 失败：{exc}")
            steps[key] = {"done": False, "error": str(exc)}
            continue
        steps[key] = {"done": True, "folder_id": fid, "at": time_stamp()}
        save_state(state)
        print(f"  ✓ {child_path}")
        paths[child_path] = fid

    # ---------------------------------------------------------- 3. 杂物归位
    print("\n【3】杂物归位")
    for src_path, prefix, dest in MOVES:
        key = f"move:{src_path}/{prefix}->{dest}"
        dest_id = find_by_path(paths, dest)
        if not dest_id:
            print(f"  ! 目标夹「{dest}」不存在")
            steps[key] = {"done": False, "error": "目标夹不存在"}
            continue
        src_id = find_by_path(paths, src_path) if src_path else ""
        if src_path and not src_id:
            print(f"  ! 源夹「{src_path}」不存在")
            steps[key] = {"done": False, "error": "源夹不存在"}
            continue
        src_items = contents.get(src_id, [])
        # 一个前缀可能命中多条（「元气森林」就有 8 篇），逐条搬
        hits = [
            it for it in src_items
            if str(it.get("title") or "").startswith(prefix)
            and it.get("media_type") != io.FOLDER_TYPE
        ]
        if not hits:
            print(f"  = {prefix}（{src_path or '根'} 下已无此条，跳过）")
            steps[key] = {"done": True, "note": "源已不在"}
            continue
        if not args.apply:
            print(f"  - {prefix}… ×{len(hits)}（{src_path or '根'}）→ {dest}")
            continue
        done_ids: list[str] = []
        for hit in hits:
            try:
                res = io.move_knowledge(kb, str(hit.get("media_id")), dest_id)
            except io.ImaError as exc:
                print(f"  ✗ {prefix} 移动失败：{exc}")
                steps[f"{key}:{hit.get('media_id')}"] = {"done": False, "error": str(exc)}
                continue
            ret = (res.get("move_results") or {}).get(str(hit.get("media_id"))) or {}
            if ret and ret.get("ret_code") not in (0, None):
                print(f"  ✗ {prefix} 移动被拒：{ret}")
                steps[f"{key}:{hit.get('media_id')}"] = {"done": False, "error": str(ret)}
                continue
            done_ids.append(str(hit.get("media_id")))
            print(f"  ✓ {str(hit.get('title'))[:36]} → {dest}")
        moved = set(done_ids)
        contents[src_id] = [
            it for it in contents.get(src_id, []) if str(it.get("media_id")) not in moved
        ]
        steps[key] = {"done": True, "moved": len(done_ids), "at": time_stamp()}
        save_state(state)

    # ---------------------------------------------------------- 4. 复核
    print("\n【4】复核最终结构")
    paths, contents = tree_index(kb)
    for path in sorted(paths):
        if path.startswith("工作/") or path.startswith("AI 工具与效率/"):
            continue          # 用户手工区逐条报没意义
        items = contents.get(paths[path], [])
        n_item = len([it for it in items if it.get("media_type") != io.FOLDER_TYPE])
        n_sub = len([it for it in items if it.get("media_type") == io.FOLDER_TYPE])
        extra = f"  +{n_sub} 子夹" if n_sub else ""
        print(f"  {path}   ({n_item} 条{extra})")

    work = find_by_path(paths, "工作")
    if work:
        witems = contents.get(work, [])
        wsub = len([it for it in witems if it.get("media_type") == io.FOLDER_TYPE])
        print(f"  工作（用户手工区，未改动）   ({wsub} 个子夹)")

    left = [it for it in contents.get("", []) if it.get("media_type") != io.FOLDER_TYPE]
    print(f"\n根目录直属条目剩余 {len(left)} 条：")
    for it in left:
        print(f"  - {str(it.get('title'))[:50]}")
    print(f"\n根目录夹共 {len([p for p in paths if '/' not in p])} 个")

    save_state(state)
    if not args.apply:
        print("\n（演练模式，未改动 ima。确认后加 --apply）")
    return 0


def time_stamp() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


if __name__ == "__main__":
    raise SystemExit(main())
