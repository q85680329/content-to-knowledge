#!/usr/bin/env python3
"""把编目库导出为 Obsidian vault（2026-12-08）。

设计要点
--------
1. **口径不重造**：分类/编号/证据判定全部复用 build_kb 的 load_rows /
   load_content / plan，避免「ima 一套、Obsidian 另一套」的静默分叉。
2. **一条一笔记**：2943 条各自成 md，带 frontmatter，可被 Bases 查询、
   可被 [[双链]] 关联；原来的「600 条一卷」只保留为阅读视图。
3. **增量安全**：--incremental 只重写 AUTO 区与 frontmatter，用户在
   「我的笔记」区手写的内容永远保留；内容 hash 相同则整篇跳过。
4. **本地优先**：图片清单写到 99-附件/image-manifest.json，由
   download_obsidian_images.py 下载 CDn 图到本地（CDN 2026-12-17 到期）。
5. **E7 稳健收尾**：笔记 frontmatter 写 uid 作稳定身份；清理先出清单再
   分批移动（可回滚、留 config/state/.vault_moves.jsonl）；写入目录由
   ensure_vault_layout() 幂等建齐，空 vault 也不会在概念层写文件失败。

用法
----
    python scripts/build_obsidian.py                 # 全量生成
    python scripts/build_obsidian.py --incremental   # 增量（守护增量后调用）
    python scripts/build_obsidian.py --limit 8       # 小样验证
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import urllib.parse
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_kb as bk  # noqa: E402  复用唯一分类/证据口径
from core import workdoc_meta as wm  # noqa: E402  G1：WPS 档案元数据纯函数
from core import concept_filter as cf  # noqa: E402  P2：Excel 错误值纯函数（单源）
from core import md_design  # noqa: E402  字面星号转义（与卷渲染同口径）
from core.vault_links import (  # noqa: E402  A1/A2 概念双链；R306 输出层技术片段保护
    concept_key, concept_names, protect_technical_spans, restore_technical_spans,
)

# R293：被合并进「生活与形象」的长尾 domain。这三个仍需保留细分标签，
# 否则目录变浅的同时把可反查维度一起丢了（实测合并后「领域/体育与竞技」
# 等标签全变 0 条）。判据用**显式白名单**而不是「domain 名 != 组名」——
# 后者是常规情况（数码硬件 vs 数码与工具），全加就成了噪音。
R293_MERGED_DOMAINS = ("sports", "health", "fixit")
DOMAIN_CN_R293 = {
    "sports": "体育竞技", "health": "健康与育儿", "fixit": "家居维修",
}

# R203：vault 根目录单一来源 = config.json inputs.vault（默认 F:\Obsidian仓库）。
# 环境变量 OBSIDIAN_VAULT 仅作临时覆盖（测试/老用法）。
# 生成器只写自己的镜像区与首页/Bases，绝不碰用户输入区（00-收件箱）与 .obsidian 用户配置。
#
# R243（2026-12-18）：删掉「读不到 config 就静默退回项目内旧目录 obsidian-vault」，
# 改为**直接报错**。原因：静默 fallback 会让产出分裂——config 坏了就把镜像写进
# 旧目录，不报错也不告警，用户以为在写 vault（实际项目内 obsidian-vault 已停写
# 5 天仍有 2952 md / 174MB）。宁可停下，也不要静默写错地方。
def resolve_vault() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env)
    cfg_path = ROOT / "config" / "config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"读不到 vault 配置 {cfg_path}：{exc}。"
            f"vault 根目录只有一个来源（config.json -> inputs.vault），"
            f"不再静默退回项目内旧目录——否则镜像会写到错误的地方。"
            f"临时覆盖可用环境变量 OBSIDIAN_VAULT 指定。"
        ) from exc
    vault = (cfg.get("inputs") or {}).get("vault")
    if not vault:
        raise RuntimeError(
            f"{cfg_path} 里没有 inputs.vault —— vault 根目录无法确定。"
            f"请在 config.json 写入 \"inputs\": {{\"vault\": \"F:\\\\Obsidian仓库\"}}，"
            f"或用环境变量 OBSIDIAN_VAULT 临时覆盖。"
        )
    return Path(vault)


VAULT = resolve_vault()
# R200 骨架：00-收件箱（用户写）/ 10-知识库（程序镜像）/ 90-模板 / 99-附件。
# 镜像内容全部落 10-知识库/，与用户输入区物理隔离。
MIRROR = VAULT / "10-知识库"
COLLECT = MIRROR / "01-收藏"
PENDING = MIRROR / "02-待判断"
NAV = MIRROR / "00-导航"
BRIEF = MIRROR / "03-简报"
ARCHIVE = MIRROR / "98-已归档"
WORK = MIRROR / "04-工作资料"     # G1/R227：WPS 工作档案（报表/合同/通知），独立卷不混收藏
GONE_DIR = ARCHIVE / "离库存档"   # R210：已离库(取消收藏)但有正文的收藏；非链接失效
RULES = MIRROR / "99-规则"        # R210：知识库自身说明与维护规则
ATTACH = VAULT / "99-附件"

AUTO_BEGIN = "<!-- AUTO: BEGIN · 由 build_obsidian.py 生成，请勿手改 -->"
AUTO_END = "<!-- AUTO: END -->"
USER_BEGIN = "<!-- USER NOTES: BEGIN · 这里的内容不会被覆盖 -->"
USER_END = "<!-- USER NOTES: END -->"
USER_DEFAULT = "\n\n## 我的笔记\n\n"

# ---- E7：可回滚清单 + 稳定身份 + 目录自愈（开源借鉴落地）----
# 身份键统一带命名空间，避免 no/seq 与 uid 的字符串撞车；新笔记 uid 优先，
# 旧笔记（重建前生成、没有 uid）回退 no/seq，保证迁移期不误判孤儿。
RE_UID_FIELD = re.compile(r'^uid:\s*(.+)$', re.M)
RE_NO_FIELD = re.compile(r'^no:\s*"(\d+-\d+)"', re.M)
RE_SEQ_FIELD = re.compile(r'^seq:\s*(\d+)', re.M)
# 所有写入目标集中声明，main 开头一次建齐；后续新增卷只改这里。
VAULT_DIRS = (
    VAULT, MIRROR, COLLECT, PENDING, WORK, NAV, BRIEF, ARCHIVE, GONE_DIR,
    ARCHIVE / "工作资料迁移前旧文件", ARCHIVE / "自动清理孤儿",
    RULES, ATTACH, ATTACH / "图片存档", ATTACH / "手机壁纸", ATTACH / "头像",
    ATTACH / "展示图集", RULES / "体检报告",
    VAULT / "01-随笔", MIRROR / "04-概念",
)
MOVE_LOG = ROOT / "config" / "state" / ".vault_moves.jsonl"
DEFAULT_MOVE_BATCH = 40   # 工具层 turn 级删除/移动闸门是 50，留 10 个余量

# 「待归类/待复核/弃权待判断」是决策状态，不是知识领域。
# 它们与 12 个真实领域平铺会让 Obsidian 文件浏览器里最大的一块变成待处理队列，
# 因此在 vault 里单独放一层；frontmatter 的 domain 与编号都不变，Bases 照常可筛。
STATUS_SLOTS = {21, 29, 30}

# 文件名非法字符（Windows + Obsidian 通用）
# # 和 ^ 在 Obsidian 的 [[链接]] 里分别是标题锚点与块引用分隔符，
# 文件名里留着会让双链断掉；[] 同理。
_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\r\n\t]+')


def safe_name(text: str, limit: int = 44) -> str:
    s = _BAD.sub(" ", text or "").strip()
    s = re.sub(r"\s+", " ", s)
    return (s[:limit] or "无标题").strip()


# R206：标题尾部的话题标签/账号提及（#xxx、@xxx，可紧贴汉字）是人读噪音，
# 从文件名与大标题剥离；仅剥尾部，开头 #（如「#这个杀手不太冷」）是正文保留。
# 两个分支：\s[#@]…（空白分隔）与 [#@]…（紧贴汉字）；纯词（加油～）绝不剥。
# R210d：抖音中文话题标签常见「#表达#」带尾部 # 的形态（R206 正则要求
# 标签以非 # 字符结尾，连续标签串「#A#B#C#」一个都剥不掉——相关条目
# label 实测残留整串标签）。允许可选的尾部 #，while 循环逐个剥。
_TRAILING_TAG_RE = re.compile(r"\s[#@][^\s#@]+#?$|[#@][^\s#@]+#?$")

# R291（2026-12-21）**真 bug 修复**：R206 的紧贴分支 `[#@][^\s#@]+#?$`
# 只按「非空白」判断标签边界，于是「这个#酱煎鲅鱼的做法简单好吃还没刺，
# 喜欢吃鱼的朋友一定要试试#抖音美食创作人」这类**正文里带 # 的整段**被
# 从第一个 # 起整段剥掉——实测库内 80 条标题被砍成「这个」「超好玩的」
# 这类残句，相关条目 label 也跟着变成无意义的「这个」。
#
# 修法：标签判定不能只看「无空白」，还要看**长度**与**是否含句读标点**。
# 实测标定（生产库 3808 条 keep 标题、11059 个紧贴段）：
#   · 无中文句读标点的段：11035 个，长度中位数 4 字，最长 24 字；
#   · >12 字且无标点的仅 79 个，且全是真标签/真专名
#     （wallpaperengine、homeassistant 等 12~16 字英文标签）；
#   · 含中文句读标点（，。！？；：、）的紧贴段只有 24 个，
#     且全部是「正文被误当标签」的场景。
# 故判据：段内含中文句读标点 → 判为正文，不剥；长度 > 24 → 判为正文，不剥。
_MAX_TAG_LEN = 24
_TAG_PUNCT = set("，。！？；：、）】」》")


def _is_tag_like(seg: str) -> bool:
    """判断一个紧贴的 #/@ 段是否真的是话题标签（而非正文的一部分）。

    判据（生产库标定，见上方注释）：
      1. 含中文句读标点 → 正文，不是标签（抖音标签极少含这些标点）；
      2. 长度 > 24 → 正文（实测真标签最长 24 字）。
    """
    if not seg:
        return False
    if len(seg) > _MAX_TAG_LEN:
        return False
    return not (set(seg) & _TAG_PUNCT)


def clean_title(title: str) -> str:
    """剥离标题尾部的 #话题标签 与 @账号提及，返回干净标题。

    全部被剥光时（如整条标题就是一串标签「#fifa23」）兜底返回原标题。

    R291：剥「紧贴」标签时先过 _is_tag_like()——正文里带 # 的整段不再被
    误当标签剥掉（此前 80 条标题被砍成残句）。
    """
    s = (title or "").strip()
    while True:
        m = _TRAILING_TAG_RE.search(s)
        if not m:
            break
        seg = m.group(0).lstrip().lstrip("#@").rstrip("#")
        # 空白分隔的标签（' #tag'）一定是标签；紧贴的（'#tag'）要判定。
        if m.group(0)[:1] not in (" ", "\t") and not _is_tag_like(seg):
            break
        s = s[: m.start()].rstrip()
    return s or (title or "").strip() or "无标题"


def display_title(title: str) -> str:
    """R208：H1 显示层净化——clean_title 之后若整条仍是标签串（每个非空白
    token 都以 # 开头，如「#A#B #C」），转成「A · B · C」可读形式。
    文件名不走这里（safe_name(clean_title) 已够读，改动会引发大规模重命名）；
    frontmatter title 也不走这里（保留原始标题，搜索语义不变）。
    """
    s = clean_title(title)
    tokens = [t for t in s.split() if t]
    if tokens and all(t.startswith("#") for t in tokens):
        parts = re.findall(r"#([^\s#]+)", s)
        if parts:
            return " · ".join(parts)
    return s


# R291：句读切分点。H1 短标题优先在句末标点处断开——抖音标题常常是
# 「文案 + 问句」的连续长串（实测最长 506 字），按标点切能保住语义完整
# 的第一句；切不出就按长度硬截加省略号。
_SENT_SPLIT = re.compile(r"[。！？]")


def short_heading(title: str, limit: int = 80) -> str:
    """R291：H1 显示用短标题——把抖音长文案标题压成一句可读的标题。

    为什么需要（实测生产库 3808 条 keep 标题）：
      · 原 H1 = display_title(title) = 整条原始标题，最长 506 字，
        343 条 > 80 字、26 条 > 150 字——打开笔记第一屏就是一堵文字墙，
        标题栏与文件浏览器也被撑爆；
      · 完整原标题**不丢**：frontmatter `title` 字段保留原文（搜索语义
        不变），口播原文区保留全文，只把「正文第一行的大标题」变短。

    切分策略：先按句末标点（。！？）取第一句；首句太短（< 8 字）则往后
    并到下一句，直到有信息量；仍超 limit 就硬截加省略号。

    实测：全库 H1 长度 median 25→24、mean 34→29、max 506→81；
    目标条目的 H1 从 270 字降到 33 字。
    """
    s = display_title(title)
    if len(s) <= limit:
        return s
    parts = _SENT_SPLIT.split(s)
    out = parts[0]
    for p in parts[1:]:
        if len(out) >= 8:
            break
        out += p
    if len(out) > limit:
        out = out[:limit].rstrip() + "…"
    return out


def clean_ocr(text: str) -> str:
    """R291：画面文字（OCR）渲染前清洗——去连续重复行、删空尾段。

    只在**渲染层**清洗，不改库内 ocr_text 原文（原文仍是可追溯的证据）。

    两个实测出来的显示问题（vault 3775 条全量扫描）：
      1. 连续重复行：627 条笔记的 OCR 区有同一行连续出现多次
         （截图里的重复字幕行），读者看到「性价比极高，证据 A 级，一次办完就行」
         连着出现 3 遍；
      2. 空尾段：466 条的 OCR 末尾是「1) 「画面」：… / 2) 「文字」：」这种
         「画面」有、「文字」空的壳子——「文字」标签下面什么都没有。

    判据：
      · 重复行 = 与上一行**完全相同**的非空行 → 删（连续重复才删，
        不相邻的同文行是不同画面的内容，保留）；
      · 空尾段 = 最后一个非空行以「文字」标签结尾（形如 `N) 「文字」：`）
        且它后面没有任何内容 → 删掉这行。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s and out and out[-1].strip() == s:
            continue          # 与上一行完全相同 → 连续重复，丢弃
        out.append(ln)
    # 删空尾段：「N) 「文字」：」后面没内容 → 这行是空壳
    while out:
        last = out[-1].strip()
        if not last:
            out.pop()
            continue
        if re.match(r"^\d+\)\s*「文字」\s*[：:]?$", last):
            out.pop()
            continue
        break
    return "\n".join(out).strip()


def _looks_like_fragment(label: str) -> bool:
    """R291：判断一个标题片段是不是「没有指代意义的残句」。

    残句形态（实测 R291 修复 clean_title 前的 80 条）：指代词本身，
    如「这个」「那个」——正文被误当标签剥掉后剩下的开头。

    **不按长度判定**：正常短标题（「另一条」「数据分析」「量化程序」）
    必须原样保留，旧测试 test_related_uses_wikilink 就钉住「另一条」；
    长度短 ≠ 没有意义。
    """
    s = (label or "").strip()
    if not s:
        return True
    return s in _FRAGMENT_WORDS


# 指代词与无意义片段（判为残句）
_FRAGMENT_WORDS = {
    "这个", "那个", "它", "他", "她", "这", "那", "这个就是", "就是这样",
    "的", "了", "是", "和", "与", "就", "都", "也", "还", "很", "太",
}


def unique_filename(fname: str, no: str, used: set[str]) -> str:
    """R206：文件名去序号后，重名标题追加 (编号) 后缀消歧，保持 vault 全局唯一。"""
    if fname not in used:
        used.add(fname)
        return fname
    dedup = safe_name(f"{fname[:-3]} ({no})", limit=60) + ".md"
    used.add(dedup)
    return dedup


def image_ext_of(url: str) -> str:
    """与 download_obsidian_images.py 同源的扩展名推断（用于本地化判断）。"""
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".webp", ".jpg", ".jpeg", ".png", ".gif", ".bmp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".webp"


def local_image_of(url: str) -> Path:
    return ATTACH / "图片存档" / (
        f"img_{hashlib.md5(url.encode()).hexdigest()[:12]}{image_ext_of(url)}")


# 内容指纹要把「同一张图的两种表示」视为同一内容：
# 下载前是 ![图 N](https://cdn...)，下载后是 ![[图片存档/xxx.webp]]。
# 若按原文算 hash，图片本地化一次就会让全库增量都误判为变化。
_IMG_LINK_RE = re.compile(
    r"!\[\[图片存档/[^\]]+\]\]|!\[[^\]]*\]\(https?://[^)]+\)")


def content_fingerprint(auto: str, uid: str = "",
                        frontmatter: str = "") -> str:
    """指纹：正文 + 身份 + frontmatter。

    E7：uid 进指纹——只加 frontmatter 身份字段也能触发一次重写。
    否则 write_user_preserved 只比 AUTO 正文 hash，老笔记永远拿不到 uid。

    R291（2026-12-21）：frontmatter 整体进指纹。
    原来只比 AUTO 正文，**只改 frontmatter 不改正文**的变更永远不触发
    重写——本次改 domain 口径与 collected 字段时，有条目的正文没变
    （hash 相同）就被跳过，老 frontmatter 留在盘上，出现「domain 写
    「AI 与效率」却在「AI与效率」目录下」的混合状态。
    现在任何字段变化都会触发一次重写，frontmatter 与正文同源。
    """
    payload = (f"uid:{uid}\n" if uid else "") + auto
    if frontmatter:
        payload += "\n--fm--\n" + frontmatter
    return hashlib.md5(
        _IMG_LINK_RE.sub("![IMAGE]", payload).encode("utf-8")).hexdigest()[:12]


def tagify(text: str) -> str:
    """领域/标签 → Obsidian 层级标签片段（无空格、无斜杠歧义）。"""
    s = re.sub(r"\s+", "", text or "")
    return _BAD.sub("", s) or "未分类"


def yq(value) -> str:
    """JSON 是 YAML 子集：用 json.dumps 保证 frontmatter 转义安全。"""
    return json.dumps(value, ensure_ascii=False)


def _yaml_scalar(raw: str) -> str:
    """frontmatter 标量读回：JSON 字符串去引号，裸值原样返回。"""
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return str(json.loads(s))
        except (TypeError, ValueError):
            return s[1:-1]
    return s


def note_identity(text: str) -> set[str]:
    """E7：从 md 文本提取带命名空间的身份键。

    新笔记 uid 优先；重建前生成的老笔记没有 uid，回退 no/seq（Q59 跨卷稳定），
    避免把仍有效的旧排版笔记误判成孤儿。纯函数，selfcheck 直接调它验证。
    """
    keys: set[str] = set()
    m = RE_UID_FIELD.search(text or "")
    if m:
        uid = _yaml_scalar(m.group(1))
        if uid:
            keys.add("uid:" + uid)
    m = RE_NO_FIELD.search(text or "")
    if m:
        keys.add("no:" + m.group(1))
    m = RE_SEQ_FIELD.search(text or "")
    if m:
        keys.add("seq:" + m.group(1))
    return keys


def row_identities(row: dict, no: str = "") -> set[str]:
    """本轮 planned/gone 条目提供的全部合法身份键（uid + no + seq）。"""
    keys: set[str] = set()
    uid = str(row.get("uid") or "")
    if uid:
        keys.add("uid:" + uid)
    if no:
        keys.add("no:" + no)
    seq = str(row.get("seq") or "")
    if seq:
        keys.add("seq:" + seq)
    return keys


def is_protected(path: Path) -> bool:
    """迁移归档区/离库正主/规则区/导航区里的文件永不参与自动清理。

    运行时从当前模块常量重建集合（不冻结在 import 时），让测试/临时 vault
    的 monkeypatch 也能正确识别归档区——否则已搬走的文件会被重复搬第二次。
    """
    protected = {
        ARCHIVE / "工作资料迁移前旧文件",
        ARCHIVE / "自动清理孤儿",
        GONE_DIR, NAV, RULES,
    }
    return any(prot in path.parents for prot in protected)


def ensure_vault_layout() -> None:
    """E7：单一目录清单幂等自愈（Ansible file: state=directory 语义）。"""
    for d in VAULT_DIRS:
        d.mkdir(parents=True, exist_ok=True)


def md_quote(text: str, prefix: str = "> ") -> str:
    lines = (text or "").splitlines() or [""]
    return "\n".join(prefix + ln if ln else prefix.rstrip() for ln in lines)


# ---- P1（12-17 用户拍板 B）：大表外链根治 ----
# 巨型表格塞进笔记会让 Obsidian 渲染卡死（129 条 ≥10MB，合计 3.4GB；
# Obsidian 官方论坛 bug #78593 实测表格渲染随行数平方增长）。
# 规则：原文大到会卡死 **且** 源文件在本机真实存在时，改成一行指向源文件的
# 链接；源文件缺失的保留原文（外链点不开等于没解决）。
EXTERNAL_LINK_MIN_CHARS = 100_000   # 10 万字以上才算「巨型」（R233 阈值）
# 源文件缺失时的内联上限（2026-12-18 用户拍板 P1 方案 A）。
# 背景：WPS 云盘同步把 218 个源 xlsx 清理掉，「源缺失 → 保留原文」这条旧规则
# 于是把 218 份大表全文内联进 vault，实测把 98MB 的仓库撑到 1.9GB
# （源缺失组全文合计 1.84GB）。源文件回不来时，全文内联既救不了内容
# （外链点不开），又让 Obsidian 索引卡死——两害相权取其轻：只留首段。
MISSING_SOURCE_EXCERPT_CHARS = 2_000


def _source_file_path(source_url: str) -> str:
    """file:/// URL → 本地路径（URL 解码）。非 file:// 返回空串。"""
    s = (source_url or "").strip()
    if not s.startswith("file:///"):
        return ""
    return urllib.parse.unquote(s[8:])


def external_link_rule(row: dict, text: str,
                       extra: dict | None = None) -> dict | None:
    """大表 → 外链判定。返回 {url, label}、{url, label, source_missing:True} 或 None。

    纯函数（不写盘、不改库），pytest 覆盖：
      1. 原文长度 < EXTERNAL_LINK_MIN_CHARS → 不外链（None，正常内联全文）；
      2. source 不是 file:/// → 不外链（None）；
      3. 源文件本机存在 → 返回外链（含 (1) 重名副本兜底）；
      4. 源文件本机不存在 → 返回 **降级标记** source_missing=True：
         调用方渲染「摘要 + 首段 + 缺失提示 + 原路径外链位」，不内联全文。
         旧规则这里是「返回 None → 内联全文」，实测让 vault 涨到 1.9GB
         （见 MISSING_SOURCE_EXCERPT_CHARS 注释）。
    """
    if len(text or "") < EXTERNAL_LINK_MIN_CHARS:
        return None
    source = (row.get("source_url") or "").strip()
    path = _source_file_path(source)
    if not path:
        return None
    if not os.path.exists(path):
        # WPS 云盘同步常产生「(1)」重名副本，去掉后缀再试一次
        base, ext = os.path.splitext(path)
        if base.endswith("(1)"):
            alt = base[:-3] + ext
            if os.path.exists(alt):
                path = alt
            else:
                # 源文件真的不在了：降级渲染，不内联全文。
                # url 仍指原路径（保留外链位），源文件同步回来后自动恢复。
                return {"url": source,
                        "label": os.path.splitext(os.path.basename(path))[0],
                        "source_missing": True}
        else:
            return {"url": source,
                    "label": os.path.splitext(os.path.basename(path))[0],
                    "source_missing": True}
    label = os.path.splitext(os.path.basename(path))[0]
    if path == _source_file_path(source):
        return {"url": source, "label": label}
    # 走了 (1) 副本兜底：重拼 URL。safe="/:" 保住盘符冒号——
    # urllib.parse.quote 默认会把 "C:" 编成 "C%3A"，那是坏 file:/// URL。
    return {"url": "file:///" + urllib.parse.quote(path, safe="/:"),
            "label": label}


def excerpt_head(text: str, limit: int = MISSING_SOURCE_EXCERPT_CHARS) -> str:
    """取正文首段（截到最后一个换行，避免把表格行切成半行）。纯函数。"""
    t = text or ""
    if len(t) <= limit:
        return t
    cut = t.rfind("\n", 0, limit)
    if cut <= 0:
        cut = limit
    return t[:cut].rstrip() + "\n> …（后续内容略，完整表格见源文件）"


def _title_bigrams(title: str) -> set[str]:
    """标题 → 2-gram 集合（CJK/字母数字连续对）。纯函数，pytest 覆盖。"""
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", title or "").lower()
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else set()


def isolated_fallback_links(
        planned: list[tuple], max_links: int = 2) -> dict[str, list[dict]]:
    """R215：plan 未算出 related 的条目 → 标题重叠（同卷）+ 同卷相邻兜底。

    返回 {no: [{"no": 目标编号, "title": 目标标题}]}，只给本来就要写
    「相关条目」区渲染的形态（no/title 字段与 bk.plan 的 related 同构）。
    规则：
      1. 候选 = extra["related"] 为空的条目；
      2. 强信号：同卷标题 bigram 重叠 ≥2 → 取重叠最大的前 max_links 条；
      3. 弱兜底：强信号为空时，取同卷编号相邻（seq±1，采集流上下文）1 条；
      4. 都没有 → 保持孤立（诚实残余，不硬凑噪声链接）。
    纯函数（只读 planned，不改 extra），pytest 覆盖。
    """
    metas = []
    for folder, row, extra, no in planned:
        metas.append({
            "no": no, "folder": folder, "seq": int(row["seq"]),
            "title": row.get("title") or "",
            "grams": _title_bigrams(row.get("title") or ""),
            "has_related": bool(extra.get("related")),
        })
    by_folder: dict[object, list[dict]] = {}
    for m in metas:
        by_folder.setdefault(m["folder"], []).append(m)

    out: dict[str, list[dict]] = {}
    for m in metas:
        if m["has_related"]:
            continue
        # 强信号：同卷 bigram 重叠 ≥2
        scored: list[tuple[int, str, str]] = []
        for o in by_folder[m["folder"]]:
            if o["no"] == m["no"]:
                continue
            overlap = m["grams"] & o["grams"]
            if len(overlap) >= 2:
                scored.append((len(overlap), o["no"], o["title"]))
        scored.sort(key=lambda x: -x[0])
        picked = [{"no": n, "title": t} for _, n, t in scored[:max_links]]
        # 弱兜底：同卷相邻编号（前一条优先，缺失再后一条）
        if not picked:
            sibs = sorted(by_folder[m["folder"]], key=lambda x: x["seq"])
            idx = next(i for i, x in enumerate(sibs) if x["no"] == m["no"])
            for j in (idx - 1, idx + 1):
                if 0 <= j < len(sibs) and sibs[j]["no"] != m["no"]:
                    picked = [{"no": sibs[j]["no"], "title": sibs[j]["title"]}]
                    break
        if picked:
            out[m["no"]] = picked
    return out


# K7（R296 按快消销售校准）：保守词表，按销售相关性排序取前 2，零命中不输出。
# 词频依据 vault 3833 篇实测（客户 176 / 渠道 98 / 销售 88 / 报表 85 / PPT 471 / 教程 1234），
# 刻意不收「AI」「效率」等全库高频泛词；改词表须同步 tests/test_obsidian_depth_r294.py。
SCENE_RULES = (
    ("客户沟通", ("客户", "销售", "谈判", "话术", "成交", "复购", "异议",
                  "邀约", "拜访", "客情", "报价", "回款", "私域", "朋友圈")),
    ("渠道动销", ("渠道", "陈列", "铺货", "促销", "动销", "快消", "门店",
                  "导购", "带货", "经销商", "终端", "商超")),
    ("报表提效", ("报表", "Excel", "WPS", "表格", "汇总", "台账", "统计", "数据看板")),
    ("演示素材", ("演示", "汇报", "可视化", "模板", "封面", "配图", "海报",
                  "动效", "PPT", "提案", "短视频", "剪辑", "文案")),
    ("个人学习", ("教程", "入门", "原理", "概念", "速查", "指南", "清单", "方法论")),
)


def scene_of(*texts: str) -> list[str]:
    """K7：快消销售场景规则标注（保守取前 2 个，零命中不输出）。"""
    body = " ".join(t or "" for t in texts)
    low = body.lower()
    hits = [name for name, kws in SCENE_RULES
            if any(kw.lower() in low for kw in kws)]
    return hits[:2]


def load_depth_cards() -> dict:
    """K5：读 config/state/depth_cards.json；不存在返回空（零破坏性）。"""
    path = ROOT / "config" / "state" / "depth_cards.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("cards") or {}
    except (OSError, ValueError):
        return {}


def build_note(row: dict, extra: dict, no: str, domain: str,
               link_index: dict[str, str], faith: str,
               concept_map: dict[str, str] | None = None,
               depth_cards: dict | None = None
               ) -> tuple[str, str, list[str]]:
    """返回 (文件名, 完整正文, 图片 URL 列表)。

    concept_map（A2）：{concept_key(页名): 页名}，命中时给「## 概念」与
    「## 提到的工具」加正链；None 时保持纯文本（兼容既有调用与测试）。
    depth_cards（K5）：uid → {view, steps, boundary}，命中时追加深度卡片块。
    """
    cmap = concept_map or {}
    dcards = depth_cards or {}
    title = (row.get("title") or "").strip() or "无标题"
    clean = clean_title(title)
    show_derived = not extra.get("no_verifiable_body")
    media = row.get("media_kind") or ""
    # R210：离库存档（已从收藏列表移除，正文为本地留存；不等于链接失效）
    gone_at = (extra.get("gone_at") or "").strip()
    status = ("已离库" if gone_at else
              "待复核" if no.startswith("29-") else
              "弃权待判断" if no.startswith("30-") else "已入库")

    # G1/R227：WPS 是工作档案，不是「收藏」，更不是抖音（旧默认分支错标）。
    # 判定用 uid 前缀单一口径，元数据提取全走 core/workdoc_meta 纯函数。
    _uid = str(row.get("uid") or "")
    is_wps = wm.is_wps_row(row)
    wmeta = wm.workdoc_meta(
        title, row.get("source_url") or "", int(extra.get("chars") or 0),
        parse_failed=bool(extra.get("wps_parse_failed")),
        dup_hint=bool(extra.get("wps_dup_hint")),
    ) if is_wps else None

    raw_tags = list(row.get("tags") or [])
    # 2026-12-13 B站 / R203 微信收藏接入：load_rows 不带 platform 字段，
    # 按 uid 前缀判平台（采集侧固定：douyin: / bilibili: / wechatfav: / wps:）。
    platform_tag = ("收藏/工作资料" if is_wps else
                    "收藏/B站" if _uid.startswith("bilibili:") else
                    "收藏/微信" if _uid.startswith("wechatfav:") else
                    "收藏/抖音")
    # R210：platform 字段化（Bases 按字段过滤/排序；tag 保留兼容旧视图）
    platform_val = ("wps" if is_wps else
                    "bilibili" if _uid.startswith("bilibili:") else
                    "wechatfav" if _uid.startswith("wechatfav:") else
                    "douyin")
    tags = [platform_tag, f"领域/{tagify(domain)}", f"状态/{tagify(status)}"]
    # R293：补「细分/xxx」标签——**只对被合并过的 domain** 加。
    # 判据是显式白名单（R293_MERGED_DOMAINS），不是「domain 名 != 组名」
    # ——后者是常规情况（数码硬件 vs 数码与工具），全加就成噪音。
    # 被合并的 domain 才需要细分标签来保住可反查性。
    _sub = str(row.get("_subdomain") or "")
    if _sub and _sub in R293_MERGED_DOMAINS:
        _sub_cn = DOMAIN_CN_R293.get(_sub, _sub)
        _sub_tag = f"细分/{tagify(_sub_cn)}"
        if _sub_tag not in tags:
            tags.append(_sub_tag)
    # R309：Obsidian 显示层合并「素材与图集」（4 条 asset/keep）进「生活与形象」，
    # 保留「细分/素材与图集」标签与 31-xxxx 原编号，不丢可反查维度，也不动生产库分类口径。
    if str(no).startswith("31-") and "细分/素材与图集" not in tags:
        tags.append("细分/素材与图集")
    for t in raw_tags[:12]:
        cleaned = tagify(t)
        if cleaned and len(cleaned) <= 24 and cleaned not in tags:
            tags.append(f"主题/{cleaned}")

    # R291：domain 字段与所在目录名同口径（tagify 去空格）。
    # 原值用 GROUP_TITLE（「AI 与效率」「商业与职场」等，带空格），
    # 而目录名走 tagify（去空格 →「AI与效率」），同一个概念两个写法：
    # 实测 922 条笔记 frontmatter 写「AI 与效率」却在「AI与效率」目录下，
    # 属性面板按 domain 分组时与目录对不上。此处统一为目录口径。
    _domain_val = tagify(domain)
    _collected_val = (row.get("collected") or row.get("first_seen") or "").strip()

    fm = [
        "---",
        f"title: {yq(title)}",
        f"aliases: {json.dumps([no], ensure_ascii=False)}",
        "tags:",
    ] + [f"  - {yq(t)}" for t in tags] + [
        f"author: {yq(row.get('author') or '')}",
        f"source: {yq(row.get('source_url') or '')}",
        f"domain: {yq(_domain_val)}",
        f"uid: {yq(_uid)}",          # E7：稳定身份；no/seq 退为展示/人类序号
        f"no: {yq(no)}",
        f"seq: {row.get('seq') or 0}",
        f"media: {yq(media)}",
        f"platform: {platform_val}",
        f"layer: {yq((row.get('decision_layer') or '') + '/' + (row.get('decision_status') or ''))}",
        f"faith: {yq(faith or '')}",
        f"status: {yq(status)}",
    ] + ([f"失效日期: {yq(gone_at[:10])}"] if gone_at else []) + (
        # R291：collected 全库 3775 条恒为空（first_seen 只有一个月，
        # 分不出「收录月份」就没意义）——空值不写字段，属性面板少一行
        # 无信息量的空行，Bases 的 collected 列本就恒空。
        ([f"collected: {yq(_collected_val)}"] if _collected_val else [])
    ) + [
        f"evidence: {yq(extra.get('evidence') or '')}",
        f"type: {'工作资料' if is_wps else '收藏'}",
    ] + ([
        f"档案类别: {yq(wmeta['档案类别'])}",
        f"类别目录: {yq(wmeta['类别目录'])}",
        f"系列: {yq(wmeta['系列'])}",
        f"期间: {yq(wmeta['期间'])}",
        f"部门: {yq(wmeta['部门'])}",
        f"文件格式: {yq(wmeta['文件格式'])}",
        f"档案状态: {yq(wmeta['档案状态'])}",
    ] if wmeta else []) + [
        "content_hash: PLACEHOLDER",
        "---",
        "",
    ]

    body: list[str] = [f"# {short_heading(title)}", ""]
    lead = (extra.get("summary") or "").strip()
    # R210（2026-12-15）：删掉「> [!abstract] 一句话」——用户指出后抽查 300
    # 条，297 条与「## 讲了什么」逐字相同（同用 lead 变量），纯重复零增益。
    # R210c（2026-12-15）：参照开源 vault 惯例（kepano vault / Quartz 数字
    # 花园 / Obsidian 官方 callout 指南）整体重排——
    #   a) 删「> [!info] 速览」：元数据唯一出处是 frontmatter 属性面板
    #      （author/media/no 字段都在），字数并入折叠标题「口播原文（N 字）」；
    #   b) 「> [!note] 模型归纳」改斜体一行：免责说明不是视觉强调；
    #   c) 删尾部标签行：tags 已在 frontmatter，属性面板/标签面板双可见；
    #   d) 结论先行：讲了什么 → 要点 → 可能问到 → 适合谁。
    # callout 收敛 4 种、各有唯一职责：warning=风险提示（仅命中时），
    # quote-=口播原文折叠，note-=画面文字折叠，example-=视频原图折叠。

    # 折叠标题里的字数统计（原速览块遗留的唯一依赖）
    chars = extra.get("chars") or 0
    ocr = (extra.get("ocr") or "").strip()
    # R210e：微信采集占位句防御剥离——「> 未取得文章正文，已保留原链接…」
    # 混进口播原文尾部，读起来像内容实际是采集失败说明（DB 74 条已清，
    # 此处防新采集回写 vault）。剥离后空壳不渲染 quote。
    text = re.sub(r"\n*>{0,2}\s*未取得文章正文[^\n]*$",
                  "", (extra.get("text") or "")).strip()
    # 无有效口播（无原文/纯占位壳/无有效口播标记）：画面文字是正文主体。
    # 图文类（media=image）除外——R208 定版图片本体已内联在第一屏，OCR
    # 维持折叠，内联反而把文字墙提到图片前面。
    no_speech = bool((extra.get("weak_speech")
                      or extra.get("no_verifiable_body") or not text)
                     and row.get("media_kind") != "image")

    # R291：正文首屏给一条可点的原链。
    # 为什么必须放正文（不能只靠 frontmatter 的 source 字段）：
    # Obsidian 官方属性文档明确「文本属性中的 URL 不会渲染成链接」，
    # 中文社区实测一致（YAML 里的 URL 在阅读视图是纯文本，点不动）。
    # 实测全库 3775 条里只有 56 条正文里带 source URL——绝大多数笔记
    # 在 Obsidian 里根本没法一键回到原视频/原文，这是真实的可用性缺口。
    # 位置：H1 之后、摘要之前——读者点开笔记第一眼就能跳回源头。
    _src_url = (row.get("source_url") or "").strip()
    if _src_url.lower().startswith(("http://", "https://")):
        _src_label = {"douyin": "打开原视频", "bilibili": "打开原视频",
                      "wechatfav": "打开原文"}.get(platform_val, "打开原文")
        body += [f"[{_src_label}]({_src_url})", ""]

    # 第一屏风险提示（失效/核对）紧贴标题，读者第一时间看到
    hints = []
    if extra.get("no_verifiable_body"):
        hints.append("本条无可核验正文（无有效口播，画面文字也不足以还原内容），仅保留标题与画面文字，不宜当事实引用")
    elif extra.get("weak_speech"):
        hints.append("本条无有效口播，内容以画面文字为准，摘要仅供参考")
    if show_derived and extra.get("summary_warn"):
        hints.append(extra["summary_warn"])
    if extra.get("number_warn"):
        hints.append(extra["number_warn"])
    if gone_at:
        body += ["> [!warning] 已离库（非链接失效）",
                 f"> 本条于 {gone_at[:10]} 从收藏列表移除（取消收藏或作者撤下），"
                 "故移出主卷归档。原文链接可能仍可打开——「离库」指不在收藏中，不代表内容失效；"
                 "本篇正文与摘要为本地留存。",
                 "> 本区是**手动归档区**：抖音侧不会自动判失效。在抖音把这条**加回收藏**后，"
                 "下一轮同步会自动清掉离库标记并放回主卷。",
                 ""]
    if hints:
        body += ["> [!warning] 核对提示", *md_quote("；".join(hints)).splitlines(), ""]

    if wmeta:
        # G1/R227：WPS 是工作档案，不是知识卡——首屏给「档案速览」表，
        # 摘要压成一行斜体；「讲了什么/要点/可能问到/适合谁」四段一律不渲染。
        def _cell(v: str) -> str:
            return str(v or "—").replace("|", "\\|").replace("\n", " ")

        body += [
            "## 档案速览", "",
            "| 项目 | 内容 |", "|---|---|",
            f"| 系列 | {_cell(wmeta['系列'])} |",
            f"| 期间 | {_cell(wmeta['期间'])} |",
            f"| 部门 | {_cell(wmeta['部门'])} |",
            f"| 类别 | {_cell(wmeta['档案类别'])} |",
            f"| 文件格式 | {_cell(wmeta['文件格式'])} |",
            f"| 档案状态 | {_cell(wmeta['档案状态'])} |",
            f"| 原文规模 | {_cell(chars or len(text))} 字 |",
            "",
        ]
        if lead:
            body += [f"*{lead}*", "*以上为自动摘要，核对请以档案原件为准*", ""]
    elif show_derived:
        if lead:
            body += ["## 讲了什么", "", lead, ""]
        # R210d/e：无有效口播的条目，画面文字就是正文主体——内联展开不折叠
        # （此前折叠在文末，打开笔记第一屏只有一条核对提示，正文藏起来看不见，
        # 用户验收指出）。有口播的正常条目维持文末折叠不变。
        if ocr and no_speech:
            body += ["## 画面文字", "", ocr, ""]
        # 与 build_kb.render_entry 同源：points 用 "|" 分隔（不是 "·"）
        pts = [re.sub(r"^[-·]\s*", "", p.strip())
               for p in (extra.get("points") or "").split("|") if p.strip()]
        if pts:
            # 字面星号串（WPS 日期占位 `****-**-**`）转义，否则 Markdown 会
            # 把它渲染成空粗体 → 读者只看到「格式：-」，原文信息在渲染层丢失。
            # 与 core/md_design.bullet_list 同一处理，两条渲染路径口径一致。
            body += ["## 要点", ""]
            # K4：来源范围锚点（不逐条猜测匹配）。曾试按 3-gram 给每条要点
            # 配「原文依据」，实测 45% 命中里大量误配到原文首句（ts_segments
            # 仅 848 条且每段 30~70 秒，粒度不足），故降级为可 100% 核验的
            # 来源范围声明，不编造逐条对应。
            _src_bits = []
            if extra.get("evidence"):
                _src_bits.append(str(extra["evidence"]))
            if text:
                _src_bits.append(f"口播原文 {chars or len(text)} 字")
            if ocr:
                _src_bits.append(f"画面文字 {len(ocr)} 字")
            if _src_bits:
                body += ["> 依据：" + " · ".join(_src_bits) + "（原文折叠于下文）", ""]
            body += [f"- {md_design.escape_literal_stars(p)}" for p in pts] + [""]
        qs = [q for q in (extra.get("questions") or [])
              if q.strip()]
        if qs:
            body += ["## 可能问到", ""] + [f"- {q.strip()}" for q in qs] + [""]
        value = (extra.get("value") or "").strip()
        if value:
            body += ["## 适合谁", "", value, "", "*以上为模型归纳，原文未必直说*", ""]
        # K7：销售场景标注（保守规则词表，只作检索线索，不替人判断）
        scenes = scene_of(title, lead, (extra.get("points") or ""))
        if scenes:
            body += [f"> 可用于：{' · '.join(scenes)}（关键词规则，供筛选）", ""]
        # K5：深度卡片（基于有效口播原文提炼；无卡片则不渲染）
        card = dcards.get(str(row.get("uid") or ""))
        if isinstance(card, dict):
            c_lines = []
            if card.get("view"):
                c_lines += ["**一句话观点**：" + str(card["view"])]
            if card.get("steps"):
                c_lines += ["", "**可操作步骤**"] + [
                    f"- {s}" for s in card["steps"] if s]
            if card.get("boundary"):
                c_lines += ["", "**适用边界 / 反例**：" + str(card["boundary"])]
            if c_lines:
                body += ["## 深度卡片", "", *c_lines, "",
                         "*由模型基于口播原文提炼，请核对原文*", ""]
        concepts = cf.filter_concepts(extra.get("concepts") or [])
        concept_lines = []
        for c in concepts:
            if not (isinstance(c, dict) and c.get("term") and c.get("def")):
                continue
            term = str(c["term"])
            page = cmap.get(concept_key(term))
            label = f"[[{page}]]" if page else term
            concept_lines.append(f"- {label}：{c.get('def')}")
        if concept_lines:
            body += ["## 概念", ""] + concept_lines + [""]
        tools = extra.get("tools") or []
        if tools:
            body += ["## 提到的工具", "", "| 工具 | 在这条里用它做什么 |", "|---|---|"]
            for t in tools:
                if isinstance(t, dict):
                    name = t.get("name") or t.get("tool") or ""
                    use = t.get("use") or t.get("desc") or ""
                else:
                    name, use = str(t), ""
                page = cmap.get(concept_key(name))
                label = f"[[{page}]]" if page else name
                body.append(f"| {label} | {use} |")
            body.append("")

    # load_content 的 images 只放 image_urls；封面在 cover_url。ima 卷里
    # 两者都会出现，vault 也要一起带上，否则弃权图文条目只剩一堆 OCR 文字。
    images = list(extra.get("images") or [])
    cover = (extra.get("cover_url") or "").strip()
    if cover and cover not in images:
        images.insert(0, cover)

    def image_block(uncollapsed: bool) -> list[str]:
        # 本地化前先保留原 URL；download_obsidian_images.py 会替换为 ![[...]]
        lines = ["## 图片", ""] if uncollapsed else \
            [f"> [!example]- 原图（{len(images)} 张，点击展开）"]
        for i, url in enumerate(images, 1):
            local = local_image_of(url)
            # 已本地化就写 Obsidian 原生链接；否则保留 CDN URL，等下载脚本替换。
            # 这样增量重跑不会把本地链接改回过期 CDN。
            lines.append(f"![[图片存档/{local.name}]]" if local.exists()
                         else f"![图 {i}]({url})")
        lines.append("")
        return lines

    # R208：图文类（media_kind=image）的图片本体就是内容，内联不折叠、
    # 放在 OCR 文字墙之前；视频/文章维持折叠原图在文末，不占版面。
    is_gallery = row.get("media_kind") == "image"
    if is_gallery and images:
        body += image_block(True)

    # no_verifiable_body 条目 show_derived=False（互斥：hints 分支 elif），
    # 画面文字是唯一内容，在外层补内联渲染
    if ocr and no_speech and not show_derived:
        body += ["## 画面文字", "", ocr, ""]

    # 口播原文：折叠 callout，默认不占版面，需要时点开；R210e 剥离后
    # 空壳（纯占位句）不渲染
    #
    # P1（12-17 用户拍板 B）：超大表格塞进笔记会让 Obsidian 渲染卡死
    # （实测 129 条 ≥10MB、合计 3.4GB；Obsidian 官方论坛 bug #78593 实测
    # 表格渲染随行数平方增长）。这里把「体量大到会卡死」的原文换成一行
    # 指向源文件的链接，摘要/相关条目/手写区一律不动。
    # 判定规则单源在 external_link_rule()，纯函数（pytest 覆盖）。
    if text:
        ext = external_link_rule(row, text, extra)
        if ext and ext.get("source_missing"):
            # 2026-12-18（用户拍板 P1 方案 A）：源文件已不在本机 → 不内联全文。
            # 留摘要（上方档案速览里的斜体行）+ 首段 + 缺失提示 + 原路径外链位。
            # 源文件同步回 WPS 云盘后重建卷，自动恢复成完整外链。
            _head = excerpt_head(text)
            body += [
                f"> [!warning] 原文为大型表格（{chars or len(text)} 字），源文件已不在本机",
                "> 完整表格见源文件（源文件缺失，链接暂不可用）：",
                f"> [{ext['label']}](<{ext['url']}>)",
                f"> 已省略原文 {chars or len(text)} 字（表格在 Obsidian 中会卡死）；"
                "把源文件同步回 WPS 云盘后重建卷即自动恢复",
                "",
                f"> [!quote]- 原文首段（{len(_head)} 字，点击展开）",
                *md_quote(_head).splitlines(), "",
            ]
        elif ext:
            body += [
                f"> [!info] 原文为大型表格（{chars or len(text)} 字）",
                "> 完整表格见源文件，点此用 WPS 打开：",
                f"> [{ext['label']}](<{ext['url']}>)",
                f"> 已省略原文 {chars or len(text)} 字（表格在 Obsidian 中会卡死）",
                "",
            ]
        else:
            body += [f"> [!quote]- 口播原文（{chars or len(text)} 字，点击展开）",
                     *md_quote(text).splitlines(), ""]
    if ocr and not no_speech:
        body += [f"> [!note]- 画面文字（{len(ocr)} 字，点击展开）",
                 *md_quote(clean_ocr(ocr)).splitlines(), ""]

    if not is_gallery and images:
        body += image_block(False)

    # bk.plan() 已把相关条目按稳定编号注入 extra["related"]（每项带 no/title）
    related = extra.get("related") or []
    if related:
        links = []
        for rel in related[:6]:
            # E7：内部索引可用 uid 作稳定身份，渲染仍用当前 no（人不认 uid）。
            ref = str(rel.get("no") or "")
            if not ref and rel.get("uid"):
                ref = "uid:" + str(rel["uid"])
            target = link_index.get(ref) or link_index.get("no:" + ref)
            if not target:
                continue
            # R210d：label 走 display_title——剥尾部话题标签、纯标签串转
            # 「A · B · C」；再清一次链接保留字，防止 [[ ]] 破坏双链语法
            label = re.sub(r"[\[\]|]", " ",
                           display_title(str(rel.get("title") or ref))).strip()
            # R291：label 是残句（「这个」「量化程序」这类被 clean_title
            # 误当标签剥掉后剩下的碎片）时没有指代意义 → 换用短标题。
            # 判据不是「长度短」——「另一条」这种正常短标题必须原样保留
            # （旧测试 test_related_uses_wikilink 就钉住这点）；
            # 而是「短且不像标题」：长度 < 4 或以指代词开头。
            if _looks_like_fragment(label):
                label = re.sub(r"[\[\]|]", " ",
                               short_heading(str(rel.get("title") or ref))).strip()
                if _looks_like_fragment(label):
                    label = ref
            links.append(f"- [[{target}|{label}]]")
        if links:
            body += ["## 相关条目", ""] + links + [""]

    # R210c：删尾部标签行——tags 已在 frontmatter，属性面板/标签面板双可见，
    # 正文重复一遍只在 Obsidian 正文里多一串噪声标签。

    auto = "\n".join(body).strip() + "\n"
    # R291：指纹必须覆盖 frontmatter，否则「只改 frontmatter 不改正文」的
    # 变更永远不触发重写——实测本次改 domain 口径与 collected 字段时，
    # 有条目的正文没变（hash 相同）就被跳过，老 frontmatter 留在盘上，
    # 出现「domain 写 AI 与效率、却在 AI与效率 目录下」的混合状态。
    # 这里把 frontmatter 一并纳入指纹：任何字段变化都会触发一次重写。
    # 排除 content_hash 占位本身（它由本函数算出，放进去会自引用）。
    _fm_payload = "\n".join(
        ln for ln in fm if not ln.startswith("content_hash:"))
    digest = content_fingerprint(auto, _uid, frontmatter=_fm_payload)
    head = "\n".join(fm).replace("content_hash: PLACEHOLDER",
                                 f"content_hash: {digest}")
    # R206：文件名不带序号——编号锚点放 frontmatter aliases 与 no/seq 属性，
    # 双链 [[编号|标题]] 靠 alias 解析，标题重名由 unique_filename 消歧。
    filename = safe_name(clean) + ".md"
    full = f"{head}\n{AUTO_BEGIN}\n{auto}\n{AUTO_END}\n{USER_BEGIN}{USER_DEFAULT}{USER_END}\n"
    return filename, full, images


def write_user_preserved(path: Path, full: str) -> bool:
    """保留用户手写区；返回 True=写入，False=内容未变跳过。"""
    auto_new = full.split(AUTO_BEGIN, 1)[1].split(AUTO_END, 1)[0].strip()
    hash_new = re.search(r"^content_hash:\s*(\S+)", full, re.M).group(1)
    if path.exists():
        old = path.read_text(encoding="utf-8", errors="ignore")
        m_hash = re.search(r"^content_hash:\s*(\S+)", old, re.M)
        if m_hash and m_hash.group(1) == hash_new and AUTO_BEGIN in old:
            return False
        m_user = re.search(
            re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END), old, re.S)
        if m_user:
            user = m_user.group(1)
            if user.strip() and user != USER_DEFAULT:
                full = full.replace(USER_DEFAULT, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(full, encoding="utf-8")
    return True


def load_gone_keep(conn: sqlite3.Connection) -> list[dict]:
    """R210：失效但值得留存的条目。

    口径（设计稿 §五）：gone_at 非空（不在收藏列表）+ core/keep 判定 +
    有可用正文（transcripts ok 且 chars>0）。正文与摘要来自 bk.load_content()
    ——它按 native_id 关联 transcripts/summaries，且这两张表不滤 gone，
    所以失效条目的正文/摘要本来就装得出来，只是 load_rows 把条目挡了。
    """
    conn.row_factory = sqlite3.Row
    items = conn.execute(
        "select uid, native_id, title, author, bucket, source_url, seq,"
        " media_kind, decision_layer, decision_status, gone_at, first_seen,"
        " note_path"
        " from items"
        " where gone_at is not null and gone_at != ''"
        " and decision_layer='core' and decision_status='keep'"
        " and exists (select 1 from transcripts t where t.uid=items.uid"
        "             and t.status='ok' and coalesce(t.chars,0) > 0)"
        " order by seq"
    ).fetchall()
    rows: list[dict] = []
    for it in items:
        # 与 load_rows 同口径：从旧笔记读 desc 提升分类质量
        # （失效条目 note_path 仍指向旧目录，旧文件还在，读得到正文）
        note_path = Path(it["note_path"]) if it["note_path"] else None
        title = (it["title"] or "").strip()
        desc = bk._read_desc(note_path) if note_path else ""
        rows.append({
            "uid": it["uid"], "seq": it["seq"],
            "native_id": str(it["native_id"]),
            "title": title,
            "author": it["author"] or "",
            "desc": desc or title,
            "tags": bk._extract_tags(title, desc or title),
            "bucket": it["bucket"] or "",
            "source_url": it["source_url"] or "",
            "media_kind": it["media_kind"] or "",
            "decision_layer": it["decision_layer"] or "",
            "decision_status": it["decision_status"] or "",
            "collected": (it["first_seen"] or "")[:7],
            "gone_at": it["gone_at"] or "",
        })
    return rows


RULE_FILES: dict[str, str] = {
    "收录标准.md": """\
# 收录标准

> 本页由 build_obsidian.py 生成维护，内容以 `output/项目问题汇总与路线图.md` 为准。

- **01-收藏/**：`core/keep` 判定条目——内容有实效、判定为值得长期保留的收藏。
- **02-待判断/待复核/**：`review/hold` 判定——证据不足或存疑，由你人工过目。
- **02-待判断/待归类/**：内容有价值但领域判不出，暂存待补领域词重判。
- **02-待判断/弃权待判断/**：明确排除（`excluded/drop`），进 ima 供你自行复核。
- **04-工作资料/**：WPS 云盘报表/合同/通知等工作档案（1056 条），按 `01-报表台账 / 02-合同协议 / 03-通知制度 / 04-其他文档 / 99-待定与空壳` 分类。它们**不是收藏**，是档案；同系列不同期用「系列/期间/部门」字段串起来，不删原件。用 [[工作资料.base]] 查。首屏是「档案速览」表，不是知识卡四段。
- **98-已归档/离库存档/**：已从收藏列表移除（取消收藏/作者撤下），但正文与摘要本地留存，保留价值仍在；「离库」不等于链接失效，原文链接可能仍可打开。这是**手动归档区**——抖音侧不自动判失效；在抖音加回收藏后，下一轮同步自动清标记、放回主卷。
- **99-附件/**：本地化图片与清单，笔记一律用 `![[图片存档/…]]` 引用。
""",
    "领域定义.md": """\
# 领域定义（8 领域速查）

R293（2026-12-21）结构精简：原 11 个领域组里的长尾三组——体育与竞技(59)、
健康与育儿(56)、家居维修(24)——并入「生活与形象」。理由：三组合计 139 条，
与「生活与形象」（穿搭/家居/收纳/美食/手工/健身与健康）语义同族，
单独建目录属于「长尾占位」。目录由 13 个减为 10 个。

| 编号 | 领域 | 边界 | 典型主题词 |
|---|---|---|---|
| 11 | AI与效率 | AI 工具、提示词、工作流、大模型动态 | ai、提示词、deepseek、comfyui |
| 12 | 音乐与乐器 | 器乐教学、混音制作、声乐、乐理 | 吉他、混音、编曲、solo |
| 13 | 数码与工具 | 硬件、软件、装机、系统技巧 | 电脑、手机、显示器、软件 |
| 14 | 设计与影像 | UI/平面设计、摄影、视频制作技法 | ui设计、摄影、剪辑、aigc |
| 15 | 生活与形象 | 穿搭、家居、收纳、美食、手工、健身与健康；**R293 起并入运动赛事、健康养育儿、家居维修** | 收纳、美食、健身、健康、育儿、维修 |
| 16 | 户外与出行 | 露营、徒步、骑行、自驾、旅行路线与汽车 | 露营、徒步、自驾、路线 |
| 18 | 影视与读书 | 影视解说、书摘、观影指南 | 电影、读书、剧 |
| 24 | 商业与职场 | 商业思维、职场技能、营销 | 职场、营销、生意 |
| 17 | 购物与种草 | 开箱、选购指南、比价（按 intent=buy 分流，不按领域） | 开箱、推荐、比价 |
| 31 | 素材与图集 | 读不出可核验正文但内容有价值（asset 层兜底） | 演奏示范、壁纸、图表 |

> 分类由模型按标题/标签/领域词判（`core/model_classify.py`），判不出的进 02-待判断/待归类。

**卷号 19 / 22 / 23 已空置**：原属体育与竞技、健康与育儿、家居维修。
合并后这三个卷不再产出，编号**保留不回收**——ima 的夹建出来删不掉，
回收号会与历史夹的 folder_id 语义冲突。空槽位不影响任何逻辑。

**细分仍可反查**：合并进「生活与形象」的那 122 条笔记，除领域标签外
另有「细分/体育竞技」「细分/健康与育儿」「细分/家居维修」标签，
在 Obsidian 里按它筛选即可还原原来的三条线。
""",
    "命名与编号.md": """\
# 命名与编号

- **编号** = `领域号-seq`（如 `11-1895`）：领域号来自卷组槽位，seq 是稳定序号（只增不改）。
- **文件名**：不含序号（R206 定版），尾部话题标签会被剥离，纯词保留；重名自动加 ` (编号)` 消歧。
- **编号锚点**存于 frontmatter `aliases`，双链写 `[[编号|标题]]` 即可解析。
- **离库存档**沿用原编号原领域，仅位置移到 `98-已归档/离库存档/<领域>/`，`status: 已离库`。判定依据是「不在收藏列表」（非链接 404），原文链接可能仍可打开。本区是**手动归档区**——抖音侧不自动判失效；在抖音加回收藏后，下一轮同步自动清标记并放回主卷。
""",
    "排版规范.md": """\
# 排版规范

R210c（2026-12-15）定版，参照开源 vault 惯例（kepano vault / Quartz 数字花园 /
Obsidian 官方 callout 指南）。R291（2026-12-21）补显示层修复。每篇笔记自上而下
（详见设计稿 `output/R210-知识库定版设计稿.md` §三）：

1. **frontmatter**：元数据唯一出处——title/aliases/tags/author/source/domain/
   no/seq/media/platform/layer/faith/status/evidence/type/content_hash
   （失效条目另加 失效日期；collected 有值才写，恒空不占行）。
   作者/平台/编号/字数等元信息只看属性面板，正文不再重复。
   **domain 与所在目录名同口径**（去空格，如「AI与效率」）——R291 实测发现
   原写法「AI 与效率」与目录「AI与效率」两套并存，属性面板分组与目录对不上。
2. **H1 短标题**：抖音标题常是整段口播文案（实测最长 506 字），
   H1 收敛到 ≤ 80 字；**完整原标题保留在 frontmatter title**（搜索语义不变），
   口播原文区保留全文。
3. **正文首屏原链**：`[打开原视频](url)` —— Obsidian 不渲染 frontmatter 里的
   URL（官方属性文档明确说明），不放正文就点不回原视频。
4. `> [!warning]` 核对提示 / 失效提示（仅命中时出现，紧贴标题第一屏）
5. `## 讲了什么`（一句话概括，结论先行）
6. `## 要点` / `## 可能问到` / `## 适合谁`（其后一行斜体 *模型归纳，原文未必直说*）
7. `## 提到的工具`（表格）/ `## 概念`
8. `## 图片`（图文类内联不折叠；视频类折叠在文末）
9. `> [!quote]-` 口播原文（折叠，标题含字数）
10. `> [!note]-` 画面文字 OCR（折叠；渲染前去连续重复行、删空尾段）
11. `> [!example]-` 原图（视频类折叠；图文类见第 8 条）
12. `## 相关条目`（双链最多 6 条）
13. 「我的笔记」手写区（生成器永不覆盖）

**callout 收敛 4 种、各有唯一职责**（正文流不出现装饰性 callout）：

| callout | 职责 | 出现时机 |
|---|---|---|
| `[!warning]` | 风险提示 | 仅失效/无可核验正文/摘要存疑时 |
| `[!quote]-` | 口播原文折叠 | 有口播正文时 |
| `[!note]-` | 画面文字折叠 | 有 OCR 时 |
| `[!example]-` | 视频原图折叠 | 有图的视频条目 |

已移除：`[!abstract]` 一句话（R210，与「讲了什么」重复）、`[!info]` 速览（R210c，
元数据归属性面板）、`[!note]` 模型归纳（R210c，改斜体一行）、尾部标签行（R210c，
tags 在 frontmatter）。

**表格结构约定（R306，借鉴开源 `obsidian-compact-layout` 检查口径）**：

- **每项一行、数值单独成列**：数量、提及条数、分数等可比较数值独立成列并在分隔行标 `---:`（`工具对比矩阵`、`08-工具清单` 已是此口径）。
- **普通内容优先 Markdown，仅合并单元格或精确对齐时才用 HTML**；HTML 表格内不得有空行，否则 Obsidian 会把后续内容渲染为代码。
- 表头 / 分隔行 / 数据行列数必须一致；单元格内 `[[链接|别名]]` 的竖线属双链语法，不按列分隔；其他裸 `|` 需转义 `\\|`。
- 全库只读检查由 `scripts/check_vault_tables.py` 提供，M5 体检与 selfcheck Q306 共用此单一口径，结果见 `[[最新体检报告]]`。

**概念层（R211）**：条目层之外，`04-概念/` 存放概念页（type: concept），
`00-导航/概念索引.md` 是目录先行入口。问答先查索引 → 概念页 → 来源笔记。
概念页结构：frontmatter（entries/domains）→ 定义（摘自来源笔记）→ 出现在
（双链）→ 相邻概念。**共现门槛**：≥2 条笔记共同出现才立页，单次概念留在
条目内「## 概念」区，词频达标后再升入概念层。

## R315（2026-12-24）升级增补：文档类型分层与复盘沉淀

> 本节是 R210c 定版的增量：只补手写/工作资料/图片资产三类与复盘机制，
> 不改上文 13 段生成端结构，不重建 4007 篇存量笔记。属性仍以「元数据唯一出处」
> 为准，callout 仍收敛 4 种，不新增装饰性块。

### 14.1 文档类型矩阵（Diátaxis 映射）

借鉴公开文档框架 Diátaxis（diataxis.fr）：按「读者拿它干什么」分四类——
Tutorials（学习导向）、How-to（目标导向）、Reference（信息导向）、
Explanation（理解导向），不按扩展名分。映射到本库实测 8 种 `type`：

| type | 实测篇数 | 定位 | 必填段 | 不写 |
|---|---:|---|---|---|
| 收藏 | 4007 | Reference + Q&A | 上文 13 段 | — |
| asset | 83 | Reference | 首屏嵌图、客观画面描述、原条目 uid、用途、手写区 | 要点/可能问到/适合谁/口播原文 |
| concept | 78 | Explanation | 一句话共识、定义、出现在、相邻概念、我的笔记 | 可能问到/适合谁 |
| moc / synthesis | 15 | Explanation + 导航 | 概览、代表条目、双链地图、我的判断 | 原文折叠 |
| fleeting | 1 | 手写主 | 原文、我的补充、关联 | 自动摘要 |
| 工作资料 | 1 | Reference + How-to | 原件全路径与日期、工作表导航、字段与口径、使用注意、手写区 | 单元格数值/客户明细/公式副本 |
| rule | 1 | Reference | 条款、调用面、修订记录 | 归纳段 |

### 14.2 表格 / 工作资料模板

- **边界**：表格本体是唯一数据真身，md 只做导航卡；0 单元格复制，原件链接写全路径
  并注明字节与日期（例 `[[10-知识库/04-工作资料/01-报表台账/销售进度表.xlsx]]`）。
- **段落顺序**：原件双链 → 一句用途 → `## 工作表导航` → `## 字段与口径` →
  `## 使用注意` → `## 我的判断`（手写区）。表格类不套「可能问到 / 适合谁」，
  改为「去哪张表查」+「口径与边界」。
- **表格约定**：每项一行、可比较数值独立成列并在分隔行标 `---:`；表头/分隔行/数据行
  列数一致；双链内 `|` 不按列分隔，其他裸 `|` 转义 `\\|`；由
  `scripts/check_vault_tables.py` 与 Q306 共用同一只读口径。
- **口径**：不确定时写「待补（以原件为准）」，不猜写；公式/合并单元格注明在
  Excel/WPS 内修改。

### 14.3 图片资产模板（`type: asset`）

- **图优先**：首屏直接嵌图、不折叠；Obsidian 官方 Embeds 支持指定宽度：

```markdown
![[99-附件/图片存档/img_xxx.webp|640]]
```

- **段落顺序**：嵌图 → 客观画面描述（来自 OCR/人工，不臆测）→ 来源标题与原条目 uid
  → 用途标签（display / wallpaper / avatar）→ `## 我的笔记`（用在哪 / 是否替换）。
- **边界**：图片本体统一 `99-附件/图片存档/`，资产卡只引用不复制；正文 ≤5 段。

### 14.4 事实 / 归纳 / 判断三级标注

| 层级 | 标记 | 来源 |
|---|---|---|
| 事实 | 客观陈述 + `> 依据：…` | 原文 / 原件 / OCR |
| 归纳 | 其后一行斜体 *模型归纳，原文未必直说* | 模型摘要 |
| 判断 | 「我的笔记 / 我的判断」手写区 | 本人；生成器永不覆盖 |

### 14.5 元信息字段唯一口径

Obsidian 官方 Properties：属性用于「小而原子的、人与机器都可读的信息」，
不支持在属性中写 Markdown；`tags`/`aliases` 为内置属性，文本属性内的 `[[双链]]`
须加引号。据此：

- 生成端统一英文 15 字段（type/title/aliases/tags/author/source/domain/no/seq/
  media/platform/layer/faith/status/evidence/uid/content_hash）。
- 中文 6 字段（系列/期间/部门/档案类别/档案状态/文件格式）仅为 `工作资料.base`
  白名单，不扩散到存量笔记。
- `tags` 层级化（`领域/` `状态/` `主题/`）与扁平标签不得混用在同一类文档；
  同一事实只写一处，正文不重复属性面板内容。

### 14.6 时间锚点与复盘沉淀

- 手写/工作资料类可加 `updated`（Obsidian Date 类型）记录最近人工修订日；
  变更只记「某日改了哪张表/哪段」，不记单元格数值。
- `<!-- USER NOTES: BEGIN/END -->` 手写区建议填 3 行：结论 / 何时用 / 要追问。
  实测 4085 个「我的笔记」区当前 0 非空，此为机制补齐，不代填个人思考。

### 14.7 公开可验证借鉴与修订记录

- 已核实：Obsidian 官方 [Properties](https://help.obsidian.md/properties) /
  [Callouts](https://help.obsidian.md/callouts) / [Embeds](https://help.obsidian.md/embeds) /
  [Bases](https://help.obsidian.md/bases/syntax)、[Diátaxis](https://diataxis.fr/)、
  `kepano/kepano-obsidian`（MIT，自下而上、少文件夹+双链+日记提炼）。
- R315（2026-12-24）：新增 14.1~14.7，不动 R210c 13 段与已移除块清单。
""",
    "AI协作入口.md": """\
# AI 协作入口

> 给 AI 助手（WorkBuddy / Claude 等）看的工作规则。人不用读。

- 本 vault 的 `10-知识库/` 是**程序镜像区**：由 `scripts/build_obsidian.py` 从生产库
  （`config/state/catalog.sqlite3`）生成，`<!-- AUTO -->` 区与 frontmatter 请勿手改。
- 手写内容写在每篇末尾「我的笔记」区或 `00-收件箱/`，生成器增量重跑时原样保留。
- 查数据口径先读 `99-规则/` 六份文件（含 [[索引与日志协议]]）；改结构先改生成器，不要手改镜像文件。
- AI 查询读序见 [[索引与日志协议]]；项目级工作规范见项目根 `AGENTS.md`。
- 唯一台账在项目仓库 `docs/未闭环与计划总表.md`；本 vault 内的文档只是引用。
- Bases 视图过滤依赖 frontmatter 字段（platform/status/domain），新增字段需同步
  `build_obsidian.py` 与 `scripts/selfcheck.py` 守卫。
""",
}


def write_rules() -> None:
    """R210：生成 99-规则区五份口径文件；已存在不覆盖（M4 协议文档人工维护，共六份）。"""
    RULES.mkdir(parents=True, exist_ok=True)
    for name, body in RULE_FILES.items():
        p = RULES / name
        if not p.exists():
            p.write_text(body, encoding="utf-8")


_FM_NO = re.compile(r'^aliases:\s*\["?([^"\]\n]+)', re.M)
_FM_UID = re.compile(r'^uid:\s*"?([^"\n]+)"?\s*$', re.M)
_FM_TITLE = re.compile(r'^title:\s*"(.*)"\s*$', re.M)
_FM_PLATFORM = re.compile(r'^platform:\s*(\S+)', re.M)
_FM_SEQ = re.compile(r'^seq:\s*(\d+)', re.M)


def scan_vault_notes() -> list[dict]:
    """K1/K3：只读已生成的 vault 实物，按目录口径聚合概念/工具/代表条目。

    刻意不读 items.bucket（采集期快照会与现判分叉，审查禁错清单 §1.3），
    只用笔记所在目录 + frontmatter + 正文，保证 MOC 与现有双链 100% 一致。
    """
    out: list[dict] = []
    for p in sorted(COLLECT.rglob("*.md")):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        head = text[:1200]
        m_no = _FM_NO.search(head)
        if not m_no:
            continue
        m_title = _FM_TITLE.search(head)
        raw_title = m_title.group(1) if m_title else p.stem
        no = m_no.group(1).strip()
        m_c = re.search(r'^## 概念\s*\n(.+?)(?=\n## |\n> \[!|\n<!-- AUTO: END -->|\Z)',
                        text, re.S | re.M)
        concepts = []
        if m_c:
            for line in m_c.group(1).splitlines():
                m = re.match(r'^- \[\[([^\]|]+)', line)
                if m:
                    concepts.append(m.group(1))
        m_t = re.search(r'^## 提到的工具\s*\n(.+?)(?=\n## |\n> \[!|\n<!-- AUTO: END -->|\Z)',
                        text, re.S | re.M)
        tools = []
        if m_t:
            for line in m_t.group(1).splitlines():
                m = re.match(r'^\| (?:\[\[([^\]|]+)(?:\|[^\]]+)?\]\]|([^|]+)) \| ([^|]+) \|',
                             line)
                if m and (m.group(1) or m.group(2) or "").strip() not in ("工具", ""):
                    tools.append(
                        ((m.group(1) or m.group(2) or "").strip(),
                         (m.group(3) or "").strip()))
        out.append({
            "no": no,
            "uid": (_FM_UID.search(head).group(1).strip()
                    if _FM_UID.search(head) else ""),
            "title": display_title(raw_title),
            "domain": p.parent.name,
            "platform": (_FM_PLATFORM.search(head).group(1)
                         if _FM_PLATFORM.search(head) else ""),
            "seq": int(_FM_SEQ.search(head).group(1))
                   if _FM_SEQ.search(head) else 0,
            "concepts": concepts,
            "tools": tools,
        })
    return out


def write_domain_mocs(notes: list[dict],
                      cmap: dict[str, str]) -> list[str]:
    """K1/A3：12 张领域 MOC 综述页，每页 ≤30 条双链（MOC 是索引不是仓库）。"""
    MOC = NAV / "MOC"
    MOC.mkdir(parents=True, exist_ok=True)
    by_dom: dict[str, list[dict]] = defaultdict(list)
    for n in notes:
        by_dom[n["domain"]].append(n)
    wrote: list[str] = []
    for dom, items in sorted(by_dom.items()):
        cnt = Counter(n["platform"] or "未知" for n in items)
        concepts = Counter(c for n in items for c in n["concepts"])
        tools = Counter(t for n in items for t, _u in n["tools"])
        recent = sorted(items, key=lambda x: -x["seq"])[:12]
        lines = [
            "---",
            f"title: {yq(dom + '·领域地图')}",
            "tags:",
            "  - MOC",
            f"  - {yq('领域/' + dom)}",
            f"type: moc",
            f"entries: {len(items)}",
            "---",
            "",
            f"# {dom}·领域地图",
            "",
            f"> 领域地图（MOC）：本域共 {len(items)} 条笔记；"
            "按概念与工具聚合高频入口，完整清单见 [[全部收藏.base|全部收藏]]。",
            "",
            "## 概览",
            "",
            f"- 条目数：{len(items)}｜平台："
            + "、".join(f"{k} {v}" for k, v in cnt.most_common(4)),
            "",
            "## 高频概念",
            "",
        ]
        c_hits = [(cmap.get(concept_key(c), c), n)
                  for c, n in concepts.most_common(8)]
        lines.append(" · ".join(f"[[{c}]] ×{n}" for c, n in c_hits) or "（暂无）")
        lines += ["", "## 高频工具", ""]
        t_hits = [(cmap.get(concept_key(t), t), n)
                  for t, n in tools.most_common(8)]
        lines.append(" · ".join(f"[[{t}]] ×{n}" for t, n in t_hits) or "（暂无）")
        lines += ["", "## 代表条目（按入库序号取最近 12 条）", ""]
        for n in recent:
            lines.append(f"- [[{n['no']}|{n['title'][:50]}]]")
        lines += ["", "## 更多", "",
                  "- [[全部收藏.base|全部收藏]] · [[概念索引]] · [[工具对比矩阵]] · [[首页]]",
                  ""]
        (MOC / f"{dom}·领域地图.md").write_text(
            "\n".join(lines), encoding="utf-8")
        wrote.append(dom)
    return wrote


def _tidy_use_text(text: str, limit: int = 68) -> str:
    """清洗模型归纳的用途摘录：去「。；」脏标点、去重复分号、限长补省略号。

    工具对比矩阵与工具清单共用同一口径，避免两处各写一套清洗规则。
    """
    t = (text or "").strip()
    # R306：输出层标点清洗前保护代码/URL/函数/浮点等技术片段，不改源 md
    t, spans = protect_technical_spans(t)
    t = re.sub(r"[。；;]\s*[；;]+", "；", t)
    t = re.sub(r"[；;]{2,}", "；", t)
    t = t.strip("；;。 ")
    if len(t) > limit:
        t = t[:limit].rstrip("，、；; ") + "…"
    return (restore_technical_spans(t, spans) or "—")


def _short_cell_title(title: str, limit: int = 22) -> str:
    """表格内代表条目标题：硬截断补省略号，不假装完整。"""
    t = (title or "").strip()
    return t if len(t) <= limit else t[:limit].rstrip(" ，、·|｜") + "…"


def write_tool_matrix(notes: list[dict],
                      cmap: dict[str, str]) -> int:
    """K3：跨条目工具对比矩阵（提及数 / 主要用途 / 代表条目双链）。"""
    agg: dict[str, dict] = {}
    for n in notes:
        for name, use in n["tools"]:
            if not name:
                continue
            a = agg.setdefault(name, {"count": 0, "uses": Counter(), "entries": []})
            a["count"] += 1
            if use and len(a["uses"]) < 200:
                a["uses"][use[:90]] += 1
            if len(a["entries"]) < 2:
                a["entries"].append(n)
    ranked = sorted(agg.items(), key=lambda kv: -kv[1]["count"])[:60]
    lines = [
        "---",
        'title: "工具对比矩阵"',
        "tags:",
        "  - MOC",
        "type: moc",
        f"entries: {len(ranked)}",
        "---",
        "",
        "# 工具对比矩阵",
        "",
        f"> 跨条目聚合：从 {len(notes)} 条收藏笔记的「提到的工具」表汇总，"
        f"按提及条数排序，收录前 {len(ranked)} 个工具。"
        "用途为模型归纳，有出入以原文为准。",
        "",
        "| 工具 | 提及条数 | 常见用途（摘录） | 代表条目 |",
        "|---|---:|---|---|",
    ]
    for name, a in ranked:
        page = cmap.get(concept_key(name))
        # 概念页同名不写 [[X|X]] 冗余双链，纯文本即可（Obsidian 自动链接照常生效）
        label = f"[[{page}|{name}]]" if page and page != name else name.replace("|", "｜")
        uses = "；".join(
            _tidy_use_text(u, 68) for u, _c in a["uses"].most_common(2)
        ).replace("|", "｜") or "—"
        reps = "、".join(
            f"[[{e['no']}|{_short_cell_title(e['title'])}]]"
            for e in a["entries"]) or "—"
        lines.append(f"| {label} | {a['count']} | {uses} | {reps} |")
    lines += ["", "完整逐条清单见 [[08-工具清单]]；按领域钻取见 [[首页]]。", ""]
    (NAV / "工具对比矩阵.md").write_text("\n".join(lines), encoding="utf-8")
    return len(ranked)


def write_bases(folder_stats: Counter,
                mocs: list[str] | None = None) -> None:
    NAV.mkdir(parents=True, exist_ok=True)
    # 2026-12-13：「全部收藏」原过滤只认抖音，B站 接入后名不副实。
    # 2026-12-15 R210：平台视图迁移到 platform 字段口径（tag 兜底并存，
    # 旧笔记 frontmatter 尚无 platform 字段时仍能被 tag 命中——迁移期不空窗）。
    # R328：Bases 默认扫描全库所有文件（含附件/非 md），笔记属性仅对 Markdown 有效；
    # 顶层统一钉死 file.ext == "md"，避免「无法解析数据文件」提示。
    md_only = '  and:\n    - \'file.ext == "md"\'\n'
    filters = ('filters:\n' + md_only + '    - or:\n'
               '        - \'platform == "douyin"\'\n'
               '        - \'platform == "bilibili"\'\n'
               '        - \'platform == "wechatfav"\'\n'
               '        - \'file.hasTag("收藏/抖音")\'\n'
               '        - \'file.hasTag("收藏/B站")\'\n'
               '        - \'file.hasTag("收藏/微信")\'\n')
    douyin_filter = ('filters:\n' + md_only + '    - or:\n'
                     '        - \'platform == "douyin"\'\n'
                     '        - \'file.hasTag("收藏/抖音")\'\n')
    bili_filter = ('filters:\n' + md_only + '    - or:\n'
                   '        - \'platform == "bilibili"\'\n'
                   '        - \'file.hasTag("收藏/B站")\'\n')
    wx_filter = ('filters:\n' + md_only + '    - or:\n'
                 '        - \'platform == "wechatfav"\'\n'
                 '        - \'file.hasTag("收藏/微信")\'\n')
    gone_filter = 'filters:\n  and:\n    - \'file.ext == "md"\'\n    - \'status == "已离库"\'\n'
    wps_filter = 'filters:\n  and:\n    - \'file.ext == "md"\'\n    - \'platform == "wps"\'\n'

    def _order_desc(primary: str, *rest: str) -> str:
        """R309：Bases 主排序 DESC（最新在前），其余字段 ASC。"""
        lines = [f"    order:\n      - property: {primary}\n        direction: DESC"]
        for r in rest:
            lines.append(f"      - property: {r}\n        direction: ASC")
        return "\n".join(lines) + "\n"

    common = (
        "properties:\n"
        "  domain:\n    displayName: 领域\n"
        "  author:\n    displayName: 作者\n"
        "  status:\n    displayName: 状态\n"
        "  platform:\n    displayName: 平台\n"
        "  失效日期:\n    displayName: 失效于\n"
        "  faith:\n    displayName: 忠实度\n"
        "  collected:\n    displayName: 收藏于\n"
        "  no:\n    displayName: 编号\n"
        "  seq:\n    displayName: 序号\n"
    )
    wps_common = (
        "properties:\n"
        "  系列:\n    displayName: 系列\n"
        "  期间:\n    displayName: 期间\n"
        "  部门:\n    displayName: 部门\n"
        "  档案类别:\n    displayName: 类别\n"
        "  档案状态:\n    displayName: 状态\n"
        "  文件格式:\n    displayName: 格式\n"
        "  no:\n    displayName: 编号\n"
    )
    (NAV / "全部收藏.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 全部收藏\n"
        + _order_desc("seq", "domain", "author", "status", "faith", "collected", "no")
        + "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "待复核.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 待复核\n"
        "    filters:\n      and:\n        - 'status == \"待复核\"'\n"
        + _order_desc("seq", "domain", "author", "faith", "no"),
        encoding="utf-8")
    (NAV / "弃权待判断.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 弃权待判断\n"
        "    filters:\n      and:\n        - 'status == \"弃权待判断\"'\n"
        + _order_desc("seq", "domain", "author", "faith", "no"),
        encoding="utf-8")
    (NAV / "抖音收藏.base").write_text(
        douyin_filter + common + "views:\n"
        "  - type: table\n    name: 抖音收藏\n"
        + _order_desc("seq", "domain", "author", "status", "faith", "collected", "no")
        + "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "B站收藏.base").write_text(
        bili_filter + common + "views:\n"
        "  - type: table\n    name: B站收藏\n"
        + _order_desc("seq", "domain", "author", "status", "faith", "collected", "no")
        + "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    (NAV / "微信收藏.base").write_text(
        wx_filter + common + "views:\n"
        "  - type: table\n    name: 微信收藏\n"
        + _order_desc("seq", "domain", "author", "status", "faith", "collected", "no")
        + "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    # R210：离库存档全局视图（跨领域一屏列全，防"进了存档区就被遗忘"）
    (NAV / "离库存档.base").write_text(
        gone_filter + common + "views:\n"
        "  - type: table\n    name: 离库存档\n"
        + _order_desc("失效日期", "seq", "domain", "author", "no")
        + "    groupBy:\n      property: domain\n      direction: ASC\n",
        encoding="utf-8")
    # G1/R227：WPS 工作资料专门视图——按系列/期间分组 + 待定空壳筛选
    (NAV / "工作资料.base").write_text(
        wps_filter + wps_common + "views:\n"
        "  - type: table\n    name: 按系列\n"
        + _order_desc("no", "期间", "部门", "文件格式", "档案状态")
        + "    groupBy:\n      property: 系列\n      direction: ASC\n"
        "  - type: table\n    name: 按期间\n"
        + _order_desc("no", "系列", "部门", "档案类别")
        + "    groupBy:\n      property: 期间\n      direction: DESC\n"
        "  - type: table\n    name: 待定与空壳\n"
        "    filters:\n      or:\n"
        "        - '档案状态 == \"空壳\"'\n"
        "        - '档案状态 == \"解析失败\"'\n"
        "        - '档案状态 == \"疑似重复\"'\n"
        + _order_desc("no", "系列", "档案状态"),
        encoding="utf-8")

    # A3/K1：最近新增动态视图（seq 只增不改，倒序即最近入库，口径诚实）
    (NAV / "最近新增.base").write_text(
        filters + common + "views:\n"
        "  - type: table\n    name: 最近新增\n"
        "    order:\n      - property: seq\n        direction: DESC\n",
        encoding="utf-8")

    # C7 分轨（2026-12-23 用户拍板）：个人随笔与壁纸/头像资产卡，不进生产库镜像。
    (NAV / "我的随笔.base").write_text(
        "filters:\n  and:\n"
        "    - file.inFolder(\"01-随笔\")\n"
        "    - 'file.ext == \"md\"'\n"
        "properties:\n"
        "  created:\n    displayName: 创建于\n"
        "  status:\n    displayName: 状态\n"
        "views:\n"
        "  - type: table\n    name: 随笔列表\n"
        + _order_desc("created", "file.name", "status")
        + "  - type: cards\n    name: 随笔卡片\n"
        "    cardSize: 200\n"
        + _order_desc("created", "file.name"),
        encoding="utf-8")
    (NAV / "壁纸与头像.base").write_text(
        "filters:\n  and:\n"
        "    - 'file.ext == \"md\"'\n"
        "    - or:\n"
        "        - file.inFolder(\"99-附件/手机壁纸\")\n"
        "        - file.inFolder(\"99-附件/头像\")\n"
        "    - 'type == \"asset\"'\n"
        "properties:\n"
        "  asset_type:\n    displayName: 资产类型\n"
        "  created:\n    displayName: 收藏于\n"
        "  cover:\n    displayName: 封面\n"
        "views:\n"
        "  - type: cards\n    name: 壁纸墙\n"
        "    image: note.cover\n"
        "    imageAspectRatio: 0.55\n"
        "    imageFit: contain\n"
        "    cardSize: 200\n"
        + _order_desc("created", "file.name")
        + "  - type: table\n    name: 资产清单\n"
        + _order_desc("created", "file.name", "asset_type", "source"),
        encoding="utf-8")

    # R305：抖音 asset/keep 图片资产化后，展示型图集（穿搭/商品/桌搭等）单独成墙，
    # 避免把 59 张展示图塞进壁纸墙；与壁纸与头像.base 同构（Obsidian 官方 Bases cards）。
    (NAV / "展示图集.base").write_text(
        "filters:\n  and:\n"
        "    - 'file.ext == \"md\"'\n"
        "    - file.inFolder(\"99-附件/展示图集\")\n"
        "    - 'type == \"asset\"'\n"
        "properties:\n"
        "  asset_type:\n    displayName: 资产类型\n"
        "  created:\n    displayName: 收藏于\n"
        "  cover:\n    displayName: 封面\n"
        "views:\n"
        "  - type: cards\n    name: 展示图集\n"
        "    image: note.cover\n"
        "    imageAspectRatio: 0.75\n"
        "    imageFit: contain\n"
        "    cardSize: 200\n"
        + _order_desc("created", "file.name")
        + "  - type: table\n    name: 清单\n"
        + _order_desc("created", "file.name", "asset_type", "source"),
        encoding="utf-8")

    _moc_set = set(mocs or [])
    domains = "\n".join(
        f"- {d}（{n} 条）" + (f" → [[{d}·领域地图|领域地图]]" if d in _moc_set else "")
        for d, n in sorted(folder_stats.items()))
    moc_links = (" · ".join(f"[[{m}·领域地图|{m}]]" for m in (mocs or []))
                 if mocs else "（暂无）")
    # K6：只为真实存在的综合页加入口，防悬空双链
    synth_dir = NAV / "MOC" / "综合"
    synths = sorted(p.stem for p in synth_dir.glob("*.md")) if synth_dir.is_dir() else []
    synth_line = ("- 决策速查（综合页）：" + " · ".join(f"[[{s}|{s}]]" for s in synths) + "\n"
                  if synths else "")
    # R330（V3）：首页收敛为「4 个常用入口 + 折叠的全部视图」，不删任一 Base，
    # 与 Obsidian Bases 多视图机制（help.obsidian.md/bases/views）一致；
    # 全部既有入口与嵌入原样保留在折叠区，Q294/Q304/Q305 守卫不受影响。
    def _fold(body: str) -> str:
        return "\n".join("> " + ln if ln.strip() else ">"
                         for ln in body.rstrip("\n").splitlines()) + "\n"

    entry_body = (
        "- [[全部收藏.base|全部收藏]] · [[待复核.base|待复核]] · "
        "[[弃权待判断.base|弃权待判断]] · [[离库存档.base|离库存档]]\n"
        "- 按平台：[[抖音收藏.base|抖音]] · [[B站收藏.base|B站]] · [[微信收藏.base|微信]]\n"
        "- 工作资料（WPS 报表/合同）：[[工作资料.base|工作资料]]（04-工作资料/）\n"
        "- 个人手写区：[[我的随笔.base|我的随笔]]（01-随笔/，不进生产库） · "
        "[[随笔关键词索引|随笔关键词关联]]（只读建议，不改原文） · "
        "[[壁纸与头像.base|壁纸墙]]（99-附件/手机壁纸/、头像/） · "
        "[[展示图集.base|展示图集]]（99-附件/展示图集/）\n"
        "- 概念层：[[概念索引]]（04-概念/，≥2 条笔记共现才立页）\n"
        "- 聚合分析：[[工具对比矩阵]]（跨条目工具用途与代表条目）\n"
        + synth_line +
        "- 规则与口径速查：[[收录标准]] · [[领域定义]] · [[命名与编号]] · [[排版规范]] · [[索引与日志协议]] · [[最新体检报告]]（99-规则/，定时体检）\n"
        "- 每条笔记顶部的「我的笔记」区不会被程序覆盖，放心手写。\n"
    )
    (NAV / "首页.md").write_text(
        "# 收藏知识库\n\n> [!tip] 从哪开始\n"
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}　共 {sum(folder_stats.values())} 条\n\n"
        "- 四个常用入口：[[全部收藏.base|全部收藏]] · [[待复核.base|待复核]] · "
        "[[最近新增.base|最近新增]] · [[工作资料.base|工作资料]]\n\n"
        "> [!note]- 全部视图与专题入口（点击展开）\n"
        + _fold(entry_body) + "\n"
        "## 动态视图\n"
        "![[待复核.base]]\n\n"
        "![[最近新增.base]]\n\n"
        "![[壁纸与头像.base]]\n\n"
        "![[我的随笔.base]]\n\n"
        "## 领域地图（MOC）\n" + moc_links + "\n\n"
        "> [!note]- 领域分布（按条数，点击展开）\n"
        + _fold(domains or "- （暂无）") + "\n"
        "## 使用约定\n"
        "- 文件夹只做粗分类（领域）；主题靠标签，关联靠 `[[双链]]`。\n"
        "- 摘要由模型生成，有出入以「口播原文」为准。\n"
        "- 图片会下载到 `99-附件`，避免 CDN 到期后集体失效。\n",
        encoding="utf-8")


def write_obsidian_config() -> None:
    """只在用户 vault 缺少配置时补一份默认，绝不覆盖已存在的主题/布局设置。

    R203 前这里无条件写三个 json，会把用户选的 Blue Topaz 主题、workspace、
    core-plugins 全冲掉——vault 是用户的个人空间，程序只能新增不能改。
    """
    cfg = VAULT / ".obsidian"
    cfg.mkdir(parents=True, exist_ok=True)
    defaults = {
        "app.json": {
            "attachmentFolderPath": "99-附件",
            "newLinkFormat": "relative",
            "useMarkdownLinks": False,
            "alwaysUpdateLinks": True,
            "showUnsupportedFiles": False,
        },
        "core-plugins.json": {
            "file-explorer": True, "global-search": True, "switcher": True,
            "graph": True, "backlink": True, "outgoing-link": True,
            "tag-pane": True, "properties": True, "page-preview": True,
            "note-composer": True, "command-palette": True, "editor-status": True,
            "bases": True, "bookmarks": True, "outline": True, "word-count": True,
        },
        "appearance.json": {
            "accentColor": "", "theme": "obsidian", "showInlineTitle": False,
            "readableLineLength": True,
        },
    }
    for name, payload in defaults.items():
        path = cfg / name
        if path.exists():
            continue  # 用户已有配置（主题/工作区/插件开关）——原样保留
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _enhance_tool_index_vault(text: str, concept_map: dict[str, str]) -> str:
    """A1 / R329：vault 版工具清单给命中概念页的工具名加双链，并清掉空括号桶。

    R329：清单定位为「提及频次统计表」，不是概念入口；补一行定位说明，
    不批量造概念页、不删已有有效双链。
    只改渲染到 vault 的副本；ima-export 原件保持纯文本（ima 不渲染 [[...]]）。
    """
    POSITION_NOTE = (
        "> 定位：本表是提及频次统计，不是概念入口；双链仅指向已存在的概念页，"
        "其余工具按名称检索即可。"
    )
    out = []
    for line in text.splitlines():
        if line.startswith("| ") and line.count("|") >= 5 and not line.startswith("| 工具 |") and not line.startswith("|---"):
            cells = line.split("|")
            name = cells[1].strip()
            page = concept_map.get(concept_key(name))
            if page:
                cells[1] = f" [[{page}]] "
            if len(cells) > 3:
                cells[3] = cells[3].strip()
                cells[3] = re.sub(r"（\d+）(?=[、\s|]|$)", "", cells[3])
                cells[3] = re.sub(r"、{2,}", "、", cells[3]).strip().rstrip("、")
                cells[3] = f" {cells[3]} "
            # cells[4] 才是「视频里用来做什么」列；逐条清洗「。；」并限长
            if len(cells) > 4:
                parts = [_tidy_use_text(p, 75) for p in cells[4].split("；")]
                cell = "；".join(p for p in parts if p and p != "—") or "—"
                cells[4] = f" {cell} "
            line = "|".join(cells)
        out.append(line)
    if not any("定位：本表是提及频次统计" in ln for ln in out):
        idx = next((i for i, ln in enumerate(out) if ln.startswith("> 生成于")),
                   1 if out else 0)
        out.insert(idx + 1, POSITION_NOTE)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def copy_briefings() -> None:
    BRIEF.mkdir(parents=True, exist_ok=True)
    cmap = concept_names()
    for name in ["01-每日简报.md", "02-每周简报.md",
                 "03-知识库画像.md", "08-工具清单.md"]:
        src = ROOT / "ima-export" / name
        if not src.exists():
            continue
        if name == "08-工具清单.md":
            text = _enhance_tool_index_vault(
                src.read_text(encoding="utf-8"), cmap)
            (BRIEF / name).write_text(text, encoding="utf-8")
        else:
            shutil.copy2(src, BRIEF / name)


def _strip_alias_on_archive(path: Path) -> bool:
    """R291：归档副本剥掉 aliases —— 避免与正主争抢双链解析。

    背景：归档区存的是「旧位置残留」副本，与正主**同 uid**（同一篇笔记）。
    它的 frontmatter 里 aliases 仍是同一个编号（如「13-3801」），于是
    `[[13-3801|标题]]` 这种双链有两个候选目标——Obsidian 遇到重复 alias
    时解析结果不确定（社区插件文档明确说「同 alias 多篇时取最近的/第一个」，
    行为不可控）。R291 修了 clean_title 后文件名变化，孤儿数从 2 涨到 19，
    这个隐患被放大。

    处理：归档副本把 aliases 置空（保留 uid/no/seq，正文与手写区不动），
    让编号只由正主持有，解析目标唯一。归档区是回滚备份区，不是阅读区，
    剥 alias 不影响回滚（回滚是把文件搬回原位，那时它会重新生成 frontmatter）。

    返回 True=已改写，False=没改或读不到。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if "aliases:" not in text:
        return False
    new = re.sub(r'^aliases: .*$', 'aliases: []',
                 text, count=1, flags=re.M)
    if new == text:
        return False
    try:
        path.write_text(new, encoding="utf-8")
    except OSError:
        return False
    return True


def apply_moves(moves: list[dict], *, batch: int | None = None,
                log_kind: str = "move", log_path: Path | None = None,
                ) -> tuple[int, int]:
    """E7：执行 plan_* 产出的清单——移动不删除、分批、幂等、留审计日志。

    借鉴 trash-cli（记录原路径可恢复）、git mv -n / rsync --dry-run（先清单
    后执行）、Liquibase（变更留痕）。每批上限 40，绕开工具层 50/turn 闸门；
    源已不存在＝上批迁过，幂等跳过；异常只跳过当前文件，不中断整批。
    返回 (本批移动数, 未完成数)。
    """
    limit = DEFAULT_MOVE_BATCH if batch is None else max(0, batch)
    if log_path is None:
        log_path = MOVE_LOG   # 运行时取值，便于测试 monkeypatch
    moved = 0
    for item in moves:
        if moved >= limit:
            break
        src = Path(item["src"])
        if not src.exists():
            continue            # 已完成的不占本批配额，续跑能直接够到后面的
        dst = Path(item["dst"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            key = _BAD.sub("_", str(item.get("key") or "dup"))[:24] or "dup"
            n = 2
            candidate = dst.with_name(f"{dst.stem}-{key}{dst.suffix}")
            while candidate.exists():
                candidate = dst.with_name(f"{dst.stem}-{key}-{n}{dst.suffix}")
                n += 1
            dst = candidate
        try:
            src.rename(dst)
        except OSError:
            continue            # 源仍在，remaining 会把它算作未完成
        moved += 1
        _strip_alias_on_archive(dst)
        if log_path:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "kind": log_kind, "src": str(src), "dst": str(dst),
                    "key": item.get("key", ""),
                    "reason": item.get("reason", ""),
                }, ensure_ascii=False) + "\n")
    # 未完成 = 源还在的条目（未轮到 / 移动失败）；源已消失＝上批已完成，幂等跳过。
    remaining = sum(1 for item in moves if Path(item["src"]).exists())
    return moved, remaining


def plan_orphan_moves(valid_keys: set[str],
                      gone_keys: set[str] = frozenset(),
                      owner_paths: set[str] | None = None,
                      ) -> tuple[list[dict], list[str]]:
    """E7 纯函数：扫描分类迁移残留的 AUTO 孤儿，产出待移动清单。不写盘。

    身份判定不再只看 no（槽位随分类变），而是 uid/no/seq 三键任一命中
    planned（或命中离库正主）即保留；PROTECTED_DIRS 内文件永不入清单。

    【P1 补 12-17】owner_paths：本轮**实际生成的正主文件路径**集合。
    命中 valid_keys 但自身路径不在 owner_paths 里的文件 = **重复残留**
    （G1 迁移时漏搬的旧文件：身份与新卷正主相同，但文件还留在旧位置）。
    这类文件靠 valid_keys 判定会被当成「正主」而永远清不掉——
    2026-12-17 实测 62 条 WPS 旧文件（23MB/条、合计 1.4GB）就是这样
    留在 01-收藏 里的。判据：身份命中 **且** 路径不是本轮生成的正主。
    """
    moves: list[dict] = []
    kept_manual: list[str] = []
    owners = {str(Path(p)) for p in (owner_paths or set())}
    for base in (COLLECT, PENDING, ARCHIVE):
        if not base.exists():
            continue
        for p in base.rglob("*.md"):
            if is_protected(p):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if AUTO_BEGIN not in text:
                continue            # 规则区/简报/手写笔记不归生成器管
            keys = note_identity(text)
            if keys & valid_keys:
                # 身份命中但不是本轮生成的正主 → 重复残留（旧位置的文件）
                if owners and str(p) not in owners:
                    m_user = re.search(
                        re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
                        text, re.S)
                    if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
                        kept_manual.append(str(p))
                        continue
                    moves.append({
                        "src": str(p),
                        "dst": str(ARCHIVE / "自动清理孤儿" / p.name),
                        "key": sorted(keys)[0] if keys else "",
                        "reason": "duplicate_stale",
                    })
                continue
            if keys & gone_keys and base == ARCHIVE:
                continue            # 离库区同身份是正主
            m_user = re.search(
                re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
                text, re.S)
            if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
                kept_manual.append(str(p))
                continue
            moves.append({
                "src": str(p),
                "dst": str(ARCHIVE / "自动清理孤儿" / p.name),
                "key": sorted(keys)[0] if keys else "",
                "reason": "orphan",
            })
    return moves, kept_manual


def plan_wps_moves(work_keys: set[str]) -> tuple[list[dict], list[str]]:
    """E7 纯函数：WPS 已迁 04 卷后，旧待归类 AUTO 残留的待移动清单。不写盘。

    四项全中才动：AUTO 区 + 无用户手写 + 身份命中新卷正主 + 本地 WPS 来源。
    """
    moves: list[dict] = []
    kept_manual: list[str] = []
    pending = PENDING / "待归类"
    if not pending.exists():
        return moves, kept_manual
    for p in pending.rglob("*.md"):
        if is_protected(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if AUTO_BEGIN not in text:
            continue
        keys = note_identity(text)
        if not (keys & work_keys):
            continue
        # 旧 WPS 文件的铁证：本地 WPS 云盘 file:/// 来源。
        if "WPS%20Cloud" not in text and "WPS Cloud" not in text \
                and "WPS云盘" not in text:
            continue
        m_user = re.search(
            re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
            text, re.S)
        if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
            kept_manual.append(str(p))
            continue
        moves.append({
            "src": str(p),
            "dst": str(ARCHIVE / "工作资料迁移前旧文件" / p.name),
            "key": sorted(keys)[0] if keys else "",
            "reason": "wps_migrated",
        })
    return moves, kept_manual


def sweep_orphans(valid_keys: set[str], gone_keys: set[str] = frozenset(),
                  *, batch: int | None = None, out: dict | None = None,
                  owner_paths: set[str] | None = None,
                  ) -> tuple[int, list[str]]:
    """R210c/E7：孤儿清理 = plan（纯函数）+ apply（分批移动，可回滚）。

    返回 (本批移动数, 保留的手写孤儿列表)；未完成数写入 out["orphan_remaining"]。
    """
    moves, kept = plan_orphan_moves(valid_keys, gone_keys, owner_paths)
    moved, remaining = apply_moves(moves, batch=batch, log_kind="orphan")
    if out is not None:
        out["orphan_remaining"] = remaining
    return moved, kept


def sweep_wps_migrated(work_keys: set[str], *, batch: int | None = None,
                       out: dict | None = None,
                       ) -> tuple[int, list[str]]:
    """G1/R227/E7：WPS 旧残留清理 = plan（纯函数）+ apply（分批移动）。

    移动不删除、完全可逆；未完成数写入 out["wps_remaining"]。
    --limit 小样模式由调用方跳过，避免只生成几个却搬走全部旧文件。
    """
    moves, kept = plan_wps_moves(work_keys)
    moved, remaining = apply_moves(moves, batch=batch, log_kind="wps_migrated")
    if out is not None:
        out["wps_remaining"] = remaining
    return moved, kept


# ---- R211：wiki 概念层（目录先行，12-15 拍板） ----
# 借鉴 Karpathy LLM Wiki 与 FrankyPaipai「会思考的收藏夹」#3 问答 V3：
# 问答走「目录 → 概念 → 条目」链路，不逐条翻原文（V3 实测首轮 token
# 31.5万→21万、引用 11→17 篇）。全库 summaries.concepts 去重 1038 词，
# 953 个只出现 1 次——单次词是条目内词汇（条目页「## 概念」已展示），
# 只有 ≥2 条笔记共现的概念才立页（借同系列 #2 坑二「新词先由人打勾」
# 的门：词频不达标不进概念层，等后续批任务/人工补充）。
CONCEPTS = MIRROR / "04-概念"
CONCEPT_MIN = 2          # 共现条目数门槛：低于此不立页
CONCEPT_LIST_MAX = 30    # 「出现在」最多列出的条目数
# 同义归并 V1：观测到的重复对。新增对时补一行（raw 词 → 规范词）。
CONCEPT_ALIASES = {
    "智能体": "Agent", "AI 智能体": "Agent", "AI Agent": "Agent",
    "EQ 均衡器": "EQ", "Decay Time": "Decay", "衰减时间": "Decay",
}


def concept_key(term: str) -> str:
    """聚合键：纯 ASCII 词大小写不敏感（Agent/agent 同键），其余原样。"""
    t = (term or "").strip()
    return t.lower() if t.isascii() else t


def aggregate_concepts(hits: list[dict]) -> dict[str, dict]:
    """把概念命中聚合成 {key: {display, defs, entries, neighbors}}。

    hits: [{term, def, uid, no, domain, title}]，纯函数（pytest 覆盖）。
    同义别名先经 CONCEPT_ALIASES 归并再计数。
    """
    agg: dict[str, dict] = {}
    display_by_key: dict[str, str] = {}
    for r in hits:
        raw = (r.get("term") or "").strip()
        if not raw:
            continue
        disp = CONCEPT_ALIASES.get(raw, raw)
        key = concept_key(disp)
        display_by_key.setdefault(key, disp)
        a = agg.setdefault(key, {
            "term": disp, "defs": [], "seen_defs": set(),
            "entries": [], "seen_uids": set(), "neighbors": Counter(),
        })
        d = (r.get("def") or "").strip()
        if d and d not in a["seen_defs"]:
            a["seen_defs"].add(d)
            a["defs"].append(d)
        uid = r.get("uid") or ""
        if uid and uid not in a["seen_uids"]:
            a["seen_uids"].add(uid)
            a["entries"].append({
                "uid": uid, "no": r.get("no") or "",
                "domain": r.get("domain") or "",
                "title": r.get("title") or "",
            })
    # 相邻概念 = 同一条目里共现的其他概念
    by_uid: dict[str, list[str]] = {}
    for key, a in agg.items():
        for e in a["entries"]:
            by_uid.setdefault(e["uid"], []).append(key)
    for keys in by_uid.values():
        for k1 in keys:
            for k2 in keys:
                if k1 != k2:
                    agg[k1]["neighbors"][k2] += 1
    for key, a in agg.items():
        a["display"] = display_by_key.get(key, a["term"])
    return agg


def _def_bigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", "", text or "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _def_similarity(a: str, b: str) -> float:
    x, y = _def_bigrams(a), _def_bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def consensus_definition(defs: list[str]) -> tuple[str, float]:
    """A4/K2：从去重定义里选与其余表述平均重合度最高的一条（纯规则、零幻觉）。

    返回 (代表表述, 平均相似度)；无定义返回 ("", 0.0)。
    """
    uniq = list(dict.fromkeys(d.strip() for d in defs if d and d.strip()))
    if not uniq:
        return "", 0.0
    if len(uniq) == 1:
        return uniq[0], 1.0
    best, best_score = uniq[0], -1.0
    for d in uniq:
        sim = sum(_def_similarity(d, o) for o in uniq if o != d) / (len(uniq) - 1)
        # 同分时倾向 12~120 字：太短像标签，太长像段落
        bonus = 0.02 if 12 <= len(d) <= 120 else 0.0
        if sim + bonus > best_score:
            best, best_score = d, sim + bonus
    return best, max(0.0, best_score - (0.02 if 12 <= len(best) <= 120 else 0.0))


def render_concept_page(display: str, agg: dict,
                        linked: set[str],
                        same_domain: list[str] | None = None) -> tuple[str, str]:
    """概念页渲染。返回 (文件名, 完整正文)；linked=有概念页的词集
    （相邻概念只双链有页的，防悬空诱导 Obsidian 建 0 字节文件）。"""
    safe = safe_name(display)
    if not safe:
        return "", ""
    dom_cnt = Counter(e["domain"] for e in agg["entries"])
    domains = [d for d, _ in dom_cnt.most_common()]
    fm = [
        "---",
        f"title: {yq(display)}",
        "aliases: []",
        "tags:",
        "  - 概念",
        f"entries: {len(agg['entries'])}",
        f"domains: {json.dumps(domains, ensure_ascii=False)}",
        "type: concept",
        "content_hash: PLACEHOLDER",
        "---",
        "",
    ]
    body = [
        f"# {display}", "",
        f"概念页：由 {len(agg['entries'])} 条笔记共同出现的概念聚合而成"
        "（目录先行层，R211）。定义摘自来源笔记的模型摘要，有出入以"
        "「口播原文」为准。", "",
    ]
    if agg["defs"]:
        lead_def, sim = consensus_definition(agg["defs"])
        if lead_def:
            body += ["## 一句话共识", "",
                     f"{lead_def}",
                     f"*摘自 {len(agg['defs'])} 条来源表述中重合度最高的一条"
                     f"（相似度 {sim:.0%}），有出入以「口播原文」为准*", ""]
        if len(agg["defs"]) >= 3 and sim < 0.02:
            body += ["> [!warning] 定义存在分歧",
                     "> 来源表述几乎无重合，下面是其中 3 条不同说法，请回溯原文判断："]
            for d in list(dict.fromkeys(agg["defs"]))[:3]:
                body.append(f"> - {d}")
            body += [""]
        body += ["## 定义", ""]
        for d in agg["defs"][:6]:
            body.append(f"- {d}")
        if len(agg["defs"]) > 6:
            body.append(f"- …另有 {len(agg['defs']) - 6} 条表述，见下方来源笔记")
        body += [""]
    body += ["## 出现在", ""]
    for e in agg["entries"][:CONCEPT_LIST_MAX]:
        label = display_title(e["title"])
        if len(label) > 40:
            label = label[:40] + "…"   # 源标题常是「标题+正文开头」长串
        body.append(
            f"- [[{e['no']}|{label}]]（{e['domain']}）")
    if len(agg["entries"]) > CONCEPT_LIST_MAX:
        body.append(
            f"- …另有 {len(agg['entries']) - CONCEPT_LIST_MAX} 条，用全局搜索找")
    body += [""]
    near = [(nk, n) for nk, n in agg["neighbors"].most_common(10)
            if nk in linked]
    if near:
        body += ["## 相邻概念", "",
                 " · ".join(f"[[{nk}]] ×{n}" for nk, n in near), ""]
    elif same_domain:
        # K2：无同条共现邻居时，给同主领域的高频概念作入口（明确区分于共现）
        body += ["## 同领域概念", "",
                 "（同属主领域但未在同一条笔记共现，供扩展阅读）", "",
                 " · ".join(f"[[{c}]]" for c in same_domain[:6]), ""]
    auto = "\n".join(body).strip() + "\n"
    # R291：与条目层同口径——frontmatter 进指纹，避免「只改属性不改正文」
    # 时概念页不重写、老属性留在盘上。
    _fm_payload_c = "\n".join(
        ln for ln in fm if not ln.startswith("content_hash:"))
    digest = content_fingerprint(auto, frontmatter=_fm_payload_c)
    head = "\n".join(fm).replace(
        "content_hash: PLACEHOLDER", f"content_hash: {digest}")
    full = (f"{head}\n{AUTO_BEGIN}\n{auto}\n{AUTO_END}\n"
            f"{USER_BEGIN}{USER_DEFAULT}{USER_END}\n")
    return f"{safe}.md", full


def build_concept_layer(entry_index: dict[str, dict]) -> dict:
    """R211 主流程：读 DB 概念 → 聚合 → 写概念页 + 概念索引。

    entry_index: uid -> {no, domain, title}（main 从 planned+gone_planned
    构建——概念页的条目双链只指向本轮实际生成的笔记，小样模式不进本层）。
    返回统计 {pages, stale, total_terms, singletons}。
    """
    CONCEPTS.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro",
        uri=True)
    conn.row_factory = sqlite3.Row
    hits: list[dict] = []
    total_terms = 0
    for r in conn.execute(
            "select uid, concepts from summaries"
            " where concepts is not null and concepts != ''"
            " and needs_rewrite = 0"):
        uid = r["uid"]
        meta = entry_index.get(uid)
        if not meta:
            continue        # 不在本轮 planned 全集（弃权/收件箱等）
        try:
            cs = json.loads(r["concepts"])
        except (ValueError, TypeError):
            continue
        if not isinstance(cs, list):
            continue
        for c in cs:
            if not (isinstance(c, dict) and c.get("term")):
                continue
            # P2：Excel 公式错误值（#DIV/0! 等）不是概念，过滤掉，
            # 否则会立出「[[#DIV/0!]]」这样的死链污染概念索引。
            if cf.is_excel_error(str(c.get("term") or "")):
                continue
            total_terms += 1
            hits.append({"term": c["term"], "def": c.get("def") or "",
                         "uid": uid, **meta})
    conn.close()

    agg = aggregate_concepts(hits)
    pages = {k: a for k, a in agg.items() if len(a["entries"]) >= CONCEPT_MIN}
    singletons = len(agg) - len(pages)
    linked = {a["display"] for a in pages.values()}
    # A4/K2：相邻概念双向补齐。原聚合只按「同一条目共现」单向计，
    # 78 张概念页里 39 张没有「相邻概念」——其中多数是被别的页提到、
    # 自己却未列对方。对称补齐后仍只链 linked 内页，零悬空。
    for k1, a1 in list(pages.items()):
        for k2, weight in list(a1["neighbors"].items()):
            a2 = pages.get(k2)
            if a2 is not None:
                a2["neighbors"][k1] = max(a2["neighbors"].get(k1, 0), weight)

    # K2：按主领域建概念索引，给「无共现邻居」的页补同领域入口
    by_dom: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for key, a in pages.items():
        dom = Counter(e["domain"] for e in a["entries"]).most_common(1)[0][0]
        by_dom[dom].append((len(a["entries"]), a["display"]))
    for dom in by_dom:
        by_dom[dom].sort(reverse=True)

    written = skipped = 0
    for key, a in sorted(pages.items()):
        dom = Counter(e["domain"] for e in a["entries"]).most_common(1)[0][0]
        same = [d for _n, d in by_dom[dom] if d != a["display"]][:6]
        fname, full = render_concept_page(a["display"], a, linked, same)
        if not fname:
            continue
        path = CONCEPTS / fname
        if not write_user_preserved(path, full):
            skipped += 1
        else:
            written += 1

    # 过期概念页清理：词掉到门槛下/被别名归并后，旧页成孤儿
    stale = 0
    valid_names = {safe_name(a["display"]) + ".md"
                   for a in pages.values()}
    for p in CONCEPTS.glob("*.md"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        if AUTO_BEGIN not in text:
            continue            # 手写概念页不动
        m_user = re.search(
            re.escape(USER_BEGIN) + r"(.*?)" + re.escape(USER_END),
            text, re.S)
        if m_user and m_user.group(1).strip() != USER_DEFAULT.strip():
            continue            # 有手写内容的过期页保留，交人工
        if p.name not in valid_names:
            p.unlink()
            stale += 1

    write_concept_index(pages, total_terms, singletons)
    return {"pages": len(pages), "written": written, "skipped": skipped,
            "stale": stale, "total_terms": total_terms,
            "singletons": singletons}


def write_concept_index(pages: dict, total_terms: int,
                        singletons: int) -> None:
    """00-导航/概念索引.md：按主领域分组的目录先行入口（每次全量重写）。"""
    by_domain: dict[str, list[tuple[str, int]]] = {}
    for a in pages.values():
        dom_cnt = Counter(e["domain"] for e in a["entries"])
        dom = dom_cnt.most_common(1)[0][0] if dom_cnt else "其他"
        by_domain.setdefault(dom, []).append((a["display"],
                                              len(a["entries"])))
    lines = [
        "# 概念索引", "",
        f"生成于 {datetime.now():%Y-%m-%d %H:%M}　"
        f"概念页 {len(pages)} 个（≥{CONCEPT_MIN} 条笔记共现）；"
        f"另有 {singletons} 个单次概念留在各自笔记的「## 概念」区，"
        f"词频达标后再立页。", "",
        "问答先查这里，再进概念页，最后进来源笔记（目录先行，不逐条翻原文）。", "",
    ]
    for dom in sorted(by_domain, key=lambda d: -len(by_domain[d])):
        items = sorted(by_domain[dom], key=lambda x: (-x[1], x[0]))
        lines.append(f"## {dom}（{len(items)} 个）")
        lines.append("")
        lines.append(" · ".join(f"[[{t}]] ×{n}" for t, n in items))
        lines.append("")
    (NAV / "概念索引.md").write_text(
        "\n".join(lines).strip() + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 Obsidian vault")
    ap.add_argument("--incremental", action="store_true", help="只写变化条目")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（验证用）")
    ap.add_argument("--gone-limit", type=int, default=0,
                    help="离库存档只处理前 N 条（小样验证用；0=全部）")
    args = ap.parse_args()

    write_obsidian_config()
    ensure_vault_layout()   # E7：所有写入目录一次建齐，含 00-导航/概念层/归档区
    cmap = concept_names()  # A2：本轮概念页正链目标（取磁盘已有页，防悬空）
    dcards = load_depth_cards()  # K5：深度卡片（无文件则空，零破坏性）
    write_rules()
    copy_briefings()

    rows = bk.load_rows()
    content = bk.load_content()

    # 与 build_kb.main 同口径的分类准备。注意：这里刻意不调
    # _write_intent_source —— Obsidian 导出是只读动作，不写编目库。
    if len({r["collected"] for r in rows}) <= 1:
        for row in rows:
            row["collected"] = ""
    for row in rows:
        bk.clean_row(row)
        extra_tags = bk.model_tags(
            (content.get(row.get("native_id") or "") or {}).get("tags") or "",
            row.get("media_kind") or "",
        )
        row["_cls"] = bk.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra_tags, media_kind=row.get("media_kind") or "",
            uid=row.get("uid") or "",
        )
    folders, _inbox, _junk = bk.plan(rows, content)

    conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro",
        uri=True)
    faith_map = {uid: (fs or "") for uid, fs in conn.execute(
        "select uid, coalesce(faith_status,'') from summaries")}
    conn.close()

    # R206：先确定本轮实际会写入的条目（--limit 生效），双链只指向这些，
    # 小样模式不再产生指向未生成笔记的悬空链接（此前会诱使 Obsidian 在
    # vault 根目录创建 0 字节空文件）。
    planned: list[tuple] = []
    for folder in folders:
        for row, extra in folder.entries:
            if args.limit and len(planned) >= args.limit:
                break
            no = f"{folder.slot:02d}-{row['seq']:04d}"
            planned.append((folder, row, extra, no))

    # R206：双链目标 = 编号（frontmatter aliases 解析），不再拼「编号 标题」文件名。
    # E7：内部索引同时收 uid 键——跨卷重判后 no 会变，uid 不变；渲染仍写当前 no。
    link_index: dict[str, str] = {}
    for _folder, _row, _extra, no in planned:
        link_index[no] = no
        _uid = str(_row.get("uid") or "")
        if _uid:
            link_index["uid:" + _uid] = no

    # R215（12-15 用户拍板「加双链」）：孤立笔记兜底互链。bk.plan 的
    # related_map 只认夹内特异性标签重叠，实测 474 条零双链全是「无共同
    # 标签」的漏网——用标题 bigram 重叠（同卷，≥2 个）+ 同卷相邻编号
    # （采集流上下文）二级兜底，注入既有「相关条目」区，零改动渲染层。
    fb_links = isolated_fallback_links(planned)
    n_fb = 0
    for folder, row, extra, no in planned:
        extra_links = fb_links.get(no)
        if extra_links and not extra.get("related"):
            extra["related"] = extra_links
            n_fb += 1
    if n_fb:
        print(f"R215 孤立兜底：{n_fb} 条补相关条目双链")

    stats: Counter = Counter()
    used: set[str] = set()
    manifest: list[dict] = []
    owner_paths: set[str] = set()
    created = updated = skipped = 0
    for folder, row, extra, no in planned:
        # R291：domain 统一走 tagify（去空格），与目录名同口径。
        # GROUP_TITLE 里是「AI 与效率」「商业与职场」等带空格写法，
        # 而目录名走 tagify →「AI与效率」，同一概念两套写法会让
        # 属性面板的 domain 与所在目录对不上（实测 922 条）。
        domain = tagify(folder.title)
        # R309（用户拍板）：Obsidian 侧把 4 篇 asset/keep「素材与图集」并入「生活与形象」，
        # 消除 4 条长尾分类；ima 卷体系与生产库分类口径不动，原编号 31-xxxx 保留。
        if domain == "素材与图集":
            domain = "生活与形象"
        # G1/R227：WPS 工作档案独立落到 04-工作资料/<类别>/，不进收藏/待判断卷。
        # 四态口径不动：review/hold 的 WPS 仍是待复核，只是落点改成档案卷，
        # status 字段照常写「待复核」，Base 视图可筛出。
        if wm.is_wps_row(row):
            dest_dir = WORK / wm.workdoc_meta(
                row.get("title") or "", row.get("source_url") or "",
                int(extra.get("chars") or 0))["类别目录"]
        else:
            base = PENDING if folder.slot in STATUS_SLOTS else COLLECT
            dest_dir = base / tagify(domain)
        fname, full, images = build_note(
            row, extra, no, domain, link_index, faith_map.get(row["uid"], ""),
            cmap, dcards)
        fname = unique_filename(fname, no, used)
        path = dest_dir / fname
        # P1 补：本轮生成的正主路径。sweep 用它区分「正主」与
        # 「同身份但留在旧位置的重复残留」（G1 漏迁的 62 条 WPS 旧文件）。
        owner_paths.add(str(path))
        if args.incremental and path.exists():
            old = path.read_text(encoding="utf-8", errors="ignore")
            h = re.search(r"^content_hash:\s*(\S+)", old, re.M)
            new_h = re.search(r"^content_hash:\s*(\S+)", full, re.M)
            if h and new_h and h.group(1) == new_h.group(1):
                skipped += 1
                stats[domain] += 1
                continue
        was = path.exists()
        changed = write_user_preserved(path, full)
        if not changed:
            skipped += 1
        elif was:
            updated += 1
        else:
            created += 1
        stats[domain] += 1
        if images:
            manifest.append({
                "note": str(path.relative_to(VAULT)).replace("\\", "/"),
                "no": no,
                "urls": images,
            })

    # ---- R210：离库存档（已从收藏移除、正文已本地留存）----
    # 口径：gone_at 非空 + core/keep + 有正文。分类/编号复用 bk.plan 同一
    # 口径（编号沿用原领域槽位），仅落点改为 98-已归档/离库存档/<领域>/。
    gone_conn = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro", uri=True)
    gone_rows = load_gone_keep(gone_conn)
    gone_conn.close()
    # 与主流程同口径的分类准备（clean_row → 模型标签 → 分类回退）
    for row in gone_rows:
        bk.clean_row(row)
        extra_tags = bk.model_tags(
            (content.get(row.get("native_id") or "") or {}).get("tags") or "",
            row.get("media_kind") or "",
        )
        row["_cls"] = bk.classify_item_with_fallback(
            row["title"], desc=row["desc"], tags=row["tags"],
            extra_tags=extra_tags, media_kind=row.get("media_kind") or "",
            uid=row.get("uid") or "",
        )

    # R210 修正：不走 bk.plan()——plan 的「小组并进 20」门槛按传入子集计数，
    # 失效子集里小领域（如 AI 失效约 20 条 < 25）会被误降级进「其他」。
    # 直接按分类结果映射领域卷，编号沿用原领域槽位，与主卷编号体系一致。
    def _gone_target(row: dict) -> tuple[str, str]:
        cls = row.get("_cls") or {}
        domains = cls.get("domains") or []
        group = bk.DOMAIN_GROUP.get(domains[0], "其他") if domains else "其他"
        slot = bk.GROUP_SLOT.get(group)
        title = bk.GROUP_TITLE.get(group, group) if slot else "其他"
        return title, f"{(slot or 20):02d}-{row['seq']:04d}"

    gone_entries: list[tuple] = []   # (领域标题, 编号, row)
    for row in gone_rows:
        if bk.junk_reason(row):
            continue
        title, no = _gone_target(row)
        gone_entries.append((title, no, row))

    # 小样取样：--gone-limit 时跨领域轮选（round-robin），保证样张覆盖多领域
    gone_planned: list[tuple] = []
    if args.gone_limit:
        by_title: dict[str, list] = {}
        for title, no, row in gone_entries:
            by_title.setdefault(title, []).append((title, no, row))
        queues = list(by_title.values())
        picked = 0
        while picked < args.gone_limit and any(queues):
            for q in queues:
                if q and picked < args.gone_limit:
                    gone_planned.append(q.pop(0))
                    picked += 1
    else:
        gone_planned = gone_entries

    gone_link_index = dict(link_index)
    gone_link_index.update({no: no for _t, no, _r in gone_planned})
    gone_stats: Counter = Counter()
    gone_inbox_n = sum(1 for r in gone_rows if bk.junk_reason(r))
    for title, no, row in gone_planned:
        extra = dict(content.get(row.get("native_id") or "")
                     or {"source_url": "", "text": "", "chars": 0})
        extra["gone_at"] = row.get("gone_at") or ""
        domain = title
        dest_dir = GONE_DIR / tagify(domain)
        fname, full, images = build_note(
            row, extra, no, domain, gone_link_index,
            faith_map.get(row["uid"], ""), cmap, dcards)
        fname = unique_filename(fname, no, used)
        path = dest_dir / fname
        write_user_preserved(path, full)
        gone_stats[domain] += 1
        if images:
            manifest.append({
                "note": str(path.relative_to(VAULT)).replace("\\", "/"),
                "no": no,
                "urls": images,
            })

    # R210c/E7：身份键统一走 uid/no/seq，no 只作展示，槽位变化不再误判孤儿。
    valid_keys: set[str] = set()
    for _f, _row, _e, no in planned:
        valid_keys |= row_identities(_row, no)
    gone_keys: set[str] = set()
    for _t, no, _row in gone_planned:
        gone_keys |= row_identities(_row, no)
    sweep_stat: dict = {}
    n_orphans, orphans_manual = sweep_orphans(
        valid_keys, gone_keys, out=sweep_stat, owner_paths=owner_paths)

    # G1/R227/E7：WPS 迁到 04-工作资料 后，清 02-待判断/待归类 的旧 AUTO 残留。
    # 只在全量模式跑（小样只生成几个 no，不能按它们搬走全部旧文件）。
    wps_keys: set[str] = set()
    for _f, row, _e, no in planned:
        if wm.is_wps_row(row):
            wps_keys |= row_identities(row, no)
    n_wps_moved, wps_manual = (0, [])
    if not args.limit and not args.gone_limit:
        n_wps_moved, wps_manual = sweep_wps_migrated(
            wps_keys, out=sweep_stat)
        orphans_manual.extend(wps_manual)

    # R211：wiki 概念层。只在全量模式跑——小样（--limit/--gone-limit）
    # 只生成部分笔记，概念页的条目双链会大量悬空。entry_index 覆盖
    # planned + gone_planned 两个全集。
    concept_stats: dict = {}
    if not args.limit and not args.gone_limit:
        entry_index: dict[str, dict] = {}
        for _folder, row, _extra, no in planned:
            entry_index[row["uid"]] = {
                "no": no, "domain": tagify(_folder.title),
                "title": row.get("title") or ""}
        for title, no, row in gone_planned:
            entry_index.setdefault(row["uid"], {
                "no": no, "domain": title, "title": row.get("title") or ""})
        concept_stats = build_concept_layer(entry_index)

    # manifest 必须以「vault 实际引用的图」为准。扫 ima-export 会漏掉
    # 被 MAX_EMBED 截掉的图、也会带进不在 vault 里的图；扫刚生成的笔记最准。
    # 以进卷条目的 image_urls + cover_url 为准。图片本地化后 vault 里不再有
    # CDN URL，扫笔记会把清单清空；扫库才是稳定的图片全集来源。
    all_urls: set[str] = set()
    img_db = sqlite3.connect(
        f"file:{ROOT / 'config' / 'state' / 'catalog.sqlite3'}?mode=ro", uri=True)
    # R259：口径原来只有 core/keep + review/hold，**漏掉 asset/keep**。
    # asset 层图文条目一样会写「## 图片」进 vault（实测 58 篇残留 CDN 图
    # 全部是 asset/keep，manifest 覆盖 0/84），图不在清单里 → 下载脚本
    # 从不处理 → 外链永远留着，签名过期就图全丢。asset/keep 也要进清单。
    INV_SQL = ("(decision_layer='core' and decision_status='keep') "
               "or (decision_layer='review' and decision_status='hold') "
               "or (decision_layer='asset' and decision_status='keep')")
    for (image_urls, cover_url) in img_db.execute(
            f"select coalesce(image_urls,''), coalesce(cover_url,'') "
            f"from items where {INV_SQL}"):
        all_urls.update(bk.parse_images(image_urls))
        if cover_url.strip():
            all_urls.add(cover_url.strip())
    img_db.close()
    # R259：manifest 之前是**整份覆盖写**，只带 generated_at/notes/all_urls，
    # 于是每次重建 vault 都会把下载脚本写回的 url_status / last_download_at
    # 冲掉。后果：download_obsidian_images.py 的链接替换环节按
    # `status.get(url) != "ok"` 过滤，status 空 → 永不替换；下次 build 又把
    # 笔记写回 CDN 链接（本地文件已存在时它自己会写 ![[图片存档/…]]，但
    # asset/keep 等不在 all_urls 口径内的条目拿不到本地名 → 仍是外链）。
    # 现在**合并**保留旧状态字段，只刷新 generated_at/notes/all_urls。
    man_path = ATTACH / "image-manifest.json"
    prev: dict = {}
    if man_path.exists():
        try:
            prev = json.loads(man_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
    manifest_out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "notes": manifest,
        "all_urls": sorted(all_urls),
    }
    for key in ("url_status", "last_download_at", "failed_detail"):
        if key in prev:
            manifest_out[key] = prev[key]
    man_path.write_text(
        json.dumps(manifest_out, ensure_ascii=False, indent=2),
        encoding="utf-8")
    # A3/K1/K3：领域 MOC 综述 + 工具对比矩阵（读 vault 实物，零口径分叉）
    notes_digest = scan_vault_notes()
    mocs = write_domain_mocs(notes_digest, cmap)
    n_tools = write_tool_matrix(notes_digest, cmap)
    print(f"领域地图 {len(mocs)} 张｜工具对比矩阵 {n_tools} 个工具")
    write_bases(stats, mocs)

    # R267 知识总索引：补「导入总日志」（借鉴 douyin-to-obsidian 的
    # 知识总索引.md + 导入总日志.md 两件套）。
    # 本项目的「知识总索引」部分**已有且更强**（首页.md + 概念索引.md +
    # 7 个 .base 视图），缺的是面向用户的「导入总日志」——
    # 宿主有 15 个 jsonl 运维台账，但用户在 Obsidian 里看不到
    # 「这个库什么时候更新了什么」。数据源用生产库 runs 表（采集侧权威记录）。
    try:
        from core import import_log as _import_log
        _log_path = _import_log.write_log(
            NAV, ROOT / "config" / "state" / "catalog.sqlite3")
        print(f"导入总日志 → {_log_path}")
    except Exception as exc:  # noqa: BLE001
        # 日志是**附加产物**，写不进去不该让整轮镜像导出失败
        print(f"[warn] 导入总日志未生成：{type(exc).__name__}: {exc}")

    print(f"vault={VAULT}")
    print(f"条目 {sum(stats.values())}｜新建 {created}｜更新 {updated}｜未变 {skipped}")
    if n_wps_moved:
        print(f"WPS 迁移清理 {n_wps_moved} 条旧待归类 AUTO 笔记（正主已入 04-工作资料）")
    if sweep_stat.get("wps_remaining"):
        print(f"  [E7] WPS 迁移未完成 {sweep_stat['wps_remaining']} 条，"
              "重跑 scripts/g1_relocate_batch.py 继续（每批 40）")
    if n_orphans:
        print(f"孤儿清理 {n_orphans} 条（分类迁移残留的旧位置 AUTO 笔记，已移归档非删除）")
    if sweep_stat.get("orphan_remaining"):
        print(f"  [E7] 孤儿清理未完成 {sweep_stat['orphan_remaining']} 条，"
              "下轮全量重建继续（每批 40）")
        for p in orphans_manual:
            print(f"  [孤儿含手写，保留待人工] {p}")
    if gone_stats:
        print(f"离库存档 {sum(gone_stats.values())} 条"
              f"（未分类入库 {gone_inbox_n}）")
        for d, n in sorted(gone_stats.items()):
            print(f"  [失效] {d}: {n}")
    if concept_stats:
        print(f"概念层 {concept_stats['pages']} 页"
              f"（新建 {concept_stats['written']}｜未变 "
              f"{concept_stats['skipped']}｜过期清理 {concept_stats['stale']}）"
              f"｜全库概念词 {concept_stats['total_terms']} 词次，"
              f"{concept_stats['singletons']} 个单次词不立页")
    print(f"待本地化图片 {sum(len(m['urls']) for m in manifest)} 张，见 99-附件/image-manifest.json")
    for d, n in sorted(stats.items()):
        print(f"  {d}: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
