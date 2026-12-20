#!/usr/bin/env python
"""R273：手机端 → ima 笔记本 → 本地知识库（云端收件箱拉取器）。

为什么需要它
------------
用户的现实约束：**电脑白天关机**，但想「手机随时随地把内容存进知识库」。
本地粘贴盒（scripts/paste_inbox.py）要求电脑开着才生效，撑不起这个场景。

本脚本补上「云端暂存 → 开机自动入库」这一段：手机把内容存进 **ima 笔记本**
（ima 手机 App / 微信小程序「ima知识库」都能存），电脑开机后本脚本用
**ima OpenAPI**把笔记本里的笔记拉回本地收件箱，再由既有入库链
（scripts/ingest_sources.py 的 obsidian 分支）落库。

实测结论（2026-12-20，不是推测）
---------------------------------
1. **ima 知识库（wiki）在本项目里是「输出端」**：55 个卷投到知识库，
   且 OpenAPI **读不到**知识库侧条目正文（`export_note` 对
   `wechatarticle_*` 的 media_id 返回 404 / "noteId is empty"）。
   → 所以知识库侧不能当收件箱。
2. **ima 笔记本（note）是完整可读写的**，且用**本地凭据**即可
   （`~/.config/ima/` 下的 client_id/api_key），不依赖 WorkBuddy：
   - `POST /openapi/note/v1/import_doc` 写（回环实测：写入 → 导出 → 下载 → 命中标记）
   - `POST /openapi/note/v1/list_note` 读列表（含 title/summary/时间戳）
   - `POST /openapi/note/v1/export_note` 换正文下载 URL → urllib 取回正文
3. **ima 没有删除接口**（台账 §6.x 已记载）：云端笔记删不掉，只能改名。
   → 本脚本**只读远端**，绝不删改云端内容；已处理过的靠本地哈希台账跳过。

安全边界
--------
1. **只读远端**：不调 rename/import/delete 类接口，只 list_note + export_note。
2. **默认 dry-run**：不加 `--apply` 只打印将要落地的内容，不写文件。
3. **不直接写库**：只写收件箱 .md 文件，**入库交给既有 ingest 链**——
   不自己插 SQLite，避开「绕开四态/摘要/忠实度检查」这类风险。
4. **不碰四态**：落地文件不带 decision 相关字段，四态由既有流水线判定。
5. **幂等**：文件名含正文内容 sha256（前 8 位）；已存在的文件直接跳过，
   同一份内容重复拉不会重复入库（ingest 侧 seed=obsidian:<id> 亦幂等）。
6. **正文过短不入库**：低于 MIN_CHARS 的笔记视为抓取失败/占位，跳过并计数。

用法
----
    python scripts/pull_ima_inbox.py                 # dry-run，只看会拉什么
    python scripts/pull_ima_inbox.py --apply         # 真落地到收件箱
    python scripts/pull_ima_inbox.py --limit 20      # 只看最近 20 条
    python scripts/pull_ima_inbox.py --since 24      # 只看近 24 小时新增
    python scripts/pull_ima_inbox.py --state-dir DIR  # 换本地台账目录（测试用）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import ima_openapi as ima  # noqa: E402

# 落地目录：与 config.json inputs.roots[1]（F:\Obsidian仓库）的
# dir_names.obsidian[0] 一致 —— 即既有 ingest 的 obsidian 收件箱。
INBOX_DIR = Path(r"F:\Obsidian仓库\00-收件箱")
# 本地处理台账：记录已拉取的 note_id + 正文哈希，用于幂等跳过。
STATE_DIR = ROOT / "config" / "state"
STATE_FILE = STATE_DIR / "ima-inbox-pulled.json"

# 正文过短 = 抓取失败或占位，不入库（与 paste_inbox 的 min-chars 同口径）
MIN_CHARS = 30

# 跳过规则：标题以这些前缀开头的笔记**不拉取**。
# 起因（R273 实测踩到）：ima **没有删除接口**，测试笔记删不掉只能改名，
# 而守护每轮自动拉取 → 改名后的测试笔记照样会被拉进生产库。
# 前缀是唯一可靠的识别标记（正文会被服务端压平，标题不会）。
SKIP_TITLE_PREFIXES = ("_R273测试笔记_可删", "_测试", "_test")

# 「源内容不可用」的提示语：命中说明抓到的不是正文，而是平台的错误页。
# 实测（2026-12-20）：导入一个已违规的公众号链接 → 抓到 52 字的
# 「此内容因违规无法查看 / 由用户投诉并经平台审核…」。
# 这类内容入库毫无价值（还会让摘要模型对着错误页编内容），必须跳过。
UNAVAILABLE_MARKERS = (
    "此内容因违规无法查看",
    "该内容已被发布者删除",
    "此内容因违规无法查看，无法查看",
    "该账号已屏蔽",
    "参数错误",
    "环境异常",
    "内容无法查看",
)

# ima 导出的 HTML 里，真正的标题在 <h id="#activity-name">。
# 知识库侧 list_knowledge 的 title 可能是**原始 URL**（实测：导入链接时
# title 就是 URL 本身），入库后标题会很怪 → 从正文抽真实标题。
_TITLE_TAG_RE = re.compile(
    r'<h[^>]*id=["\']#activity-name["\'][^>]*>(.*?)</h>', re.S)
_TITLE_ANY_RE = re.compile(r"<h[^>]*>(.*?)</h>", re.S)


def extract_title(text: str, fallback: str = "") -> str:
    """从导出正文里抽真实标题（优先 #activity-name，其次任意 <h>）。"""
    for pat in (_TITLE_TAG_RE, _TITLE_ANY_RE):
        m = pat.search(text or "")
        if m:
            t = re.sub(r"<[^>]+>", "", m.group(1)).strip()
            t = re.sub(r"\s+", " ", t)
            if t:
                return t
    return fallback

# ima 接口路径（实测存在的那些；写死在这里避免每次都猜）
LIST_NOTE = "/openapi/note/v1/list_note"
EXPORT_NOTE = "/openapi/note/v1/export_note"

# 正文里的图片 URL：ima 导出的是 HTML 片段，转 md 时保留链接即可
_IMG_RE = re.compile(r'<img[^>]*src="([^"]+)"[^>]*>')


# ---------------------------------------------------------------- 纯函数层


def normalize_body(text: str) -> str:
    """把 ima 导出的 HTML 片段转成可入库的纯文本/markdown。

    ima 的 export_note 下载回来的是 **HTML 片段**（实测含 `<h id=...>`、
    `<img src=...>`），而 ingest 的 obsidian 分支走的是 markdown/纯文本。
    这里做最小转换：
      - 去掉 script/style；
      - `<p>` / `<br>` → 换行；
      - `<img src=X>` → `![](X)`（图片保留，本地化另有环节处理）；
      - 剩余标签去标签只留文本；
      - 还原 HTML 实体（&amp; &lt; &gt; &quot; &#39; &nbsp;）。
    """
    if not text:
        return ""
    s = text
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</p\s*>", "\n\n", s)
    s = re.sub(r"(?i)</(h[1-6]|li|div|section)\s*>", "\n", s)
    s = _IMG_RE.sub(r"![](\1)", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    for a, b in (("&nbsp;", " "), ("&quot;", '"'), ("&#39;", "'"),
                 ("&apos;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
        s = s.replace(a, b)
    # 折叠多余空行
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def content_hash(text: str) -> str:
    """正文内容哈希（用于文件名与幂等判断）。"""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def build_note_body(title: str, text: str, note_id: str,
                    source: str = "") -> str:
    """拼出带 frontmatter 的收件箱 .md 内容。

    frontmatter 约定见 core/source_adapters.doc_from_obsidian_file：
      id     → seed=obsidian:<id>（幂等的关键）
      title  → 标题
      source → 原始链接（没有就退回 file uri，由适配器处理）
    """
    ident = f"ima-{note_id}"
    lines = [
        "---",
        f"id: {ident}",
        f"title: {yaml_escape(title or 'ima 笔记')}",
    ]
    if source:
        lines.append(f"source: {yaml_escape(source)}")
    lines += [
        "author: ima",
        "bucket: ima收件箱",
        "---",
        "",
        text.strip(),
        "",
    ]
    return "\n".join(lines)


def yaml_escape(s: str) -> str:
    """frontmatter 标量转义：含特殊字符时加引号。"""
    s = (s or "").replace("\n", " ").strip()
    if not s:
        return '""'
    if any(ch in s for ch in ':#{}[],&*?|<>=!%@`"\'') or s != s.strip():
        return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return s


def parse_frontmatter(text: str) -> dict[str, str]:
    """极简 frontmatter 解析（只取顶层 key: value）。"""
    out: dict[str, str] = {}
    if not text.startswith("---"):
        return out
    body = text[3:]
    end = body.find("\n---")
    if end < 0:
        return out
    for line in body[:end].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def read_state(state_file: Path) -> dict:
    if not state_file.is_file():
        return {}
    try:
        return json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_state(state_file: Path, state: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def note_is_new(note: dict, state: dict, since_ms: int) -> bool:
    """判定某条笔记是否需要拉取。

    条件（任一成立即算「新」）：
      - id 不在本地台账里（从未拉过）；
      - 已拉过但 modify_time 变了（云端被改过 → 重拉）；
      - 且不早于 since_ms（--since 过滤，0 = 不过滤）。

    ⚠️ **两种来源的 id 字段名不同**：
      - 笔记本侧（note）：`note_id`
      - 知识库侧（wiki）：`media_id`
    故这里先按 note_id 取，取不到再取 media_id。
    """
    nid = str(note.get("note_id") or note.get("media_id") or "")
    if not nid:
        return False
    try:
        mt = int(note.get("modify_time") or note.get("create_time") or 0)
    except (TypeError, ValueError):
        mt = 0
    if since_ms and mt and mt < since_ms:
        return False
    prev = state.get(nid)
    if not prev:
        return True
    return str(prev.get("modify_time") or "") != str(note.get("modify_time") or "")


def src_label_hint(args) -> str:
    """来源标签（错误信息用）。"""
    return "知识库（MCP 通道）" if getattr(args, "from_kb", False) \
        else "笔记本（OpenAPI 通道）"


# ---------------------------------------------------------------- 云端读取


def list_notes(limit: int = 50) -> list[dict]:
    """列出笔记本里的笔记（用本地凭据，不依赖 WorkBuddy）。"""
    out: list[dict] = []
    cursor = ""
    while True:
        body: dict = {"limit": min(limit, 20)}
        if cursor:
            body["cursor"] = cursor
        data = ima.call(LIST_NOTE, body)
        out.extend(data.get("note_book_list") or [])
        cursor = data.get("next_cursor") or ""
        if data.get("is_end", True) or not cursor or len(out) >= limit:
            break
    return out


def fetch_note_text(note_id: str) -> str:
    """取笔记正文：export_note 换 URL → 下载。

    ⚠️ **服务端行为（实测 2026-12-20，非缺陷）**：ima 的 export_note 与
    MCP 的 fetch_note_content 返回的都是**扁平化文本**——换行被服务端
    渲染层压掉。实测：写入「第一行。\\n第二行。\\n\\n第三段。」→ 导出为
    「第一行。第二行。第三段。」。
    - `list_note` 的 `summary` 字段**保留换行**，但**被截断到 390 字**
      （实测 1970 字长文只回 390 字）→ 不能当正文源。
    - `search_note` 存在但参数结构不明（`ListNoteBook param is error`）。
    → 故正文以 export_note 为准。换行丢失对入库**无实质影响**：
      摘要按语义生成（scripts/summarize_batch.py），不依赖原始换行。

    失败抛异常由调用方兜住（单条失败不该中断整批）。
    """
    data = ima.call(EXPORT_NOTE, {"note_id": note_id})
    url = data.get("content_url") or ""
    if not url:
        raise RuntimeError(f"export_note 未返回 content_url：{note_id}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return normalize_body(raw)


def strip_leading_title(text: str, title: str) -> str:
    """去掉正文开头与标题重复的那一段。

    实测：ima 笔记的 `title` 取正文首行，而 export 出来的正文**首行就是
    标题本身**。若不处理，入库后 frontmatter 的 title 与正文首行重复。
    仅在首行与标题**完全相等**时才剥（避免误删正文里恰好提到标题的情况）。
    """
    t = (title or "").strip()
    if not t:
        return text
    head = text.lstrip()
    if head.startswith(t):
        rest = head[len(t):].lstrip()
        # 剥掉标题后必须还剩东西，否则说明正文只有标题 → 不剥
        return rest if rest else text
    return text


# ---------------------------------------------------------------- 知识库侧（MCP 通道）


def fetch_kb_entries(limit: int = 50) -> list[dict]:
    """列知识库侧条目（MCP 通道，**需要 WorkBuddy 在跑**）。

    为什么要有这条通道：手机端最顺手的分享路径（微信「用其他应用打开」
    → ima、转发给「ima知识库」联系人）落的是**知识库侧**，而 OpenAPI
    读不到它的正文（`export_note` 对 knowledge media_id 返回
    210005 `GetNoteContent not author`）→ 守护的笔记本通道收不到。

    实测：知识库侧 `list_knowledge` 只给**元数据**（media_id / title /
    media_type），正文必须另调 `fetch_media_content` 取。
    """
    import ima_mcp_client as mcp
    from core.ima_target import kb_id
    return mcp.list_knowledge(kb_id(), limit=limit)


def fetch_kb_text(media_id: str) -> str:
    """取知识库条目的正文（MCP `fetch_media_content` → HTML 片段）。"""
    import ima_mcp_client as mcp
    return normalize_body(mcp.fetch_media(media_id))


# ---------------------------------------------------------------- 主流程


def run(args) -> int:
    state_file = (Path(args.state_dir) / "ima-inbox-pulled.json"
                  if args.state_dir else STATE_FILE)
    inbox = Path(args.inbox) if args.inbox else INBOX_DIR
    state = read_state(state_file)

    since_ms = 0
    if args.since:
        since_ms = int((time.time() - args.since * 3600) * 1000)

    try:
        if args.from_kb:
            # 知识库侧（MCP 通道）——需要 WorkBuddy 在跑
            entries = fetch_kb_entries(limit=args.limit)
            src_label = "知识库（MCP 通道）"
        else:
            # 笔记本侧（OpenAPI 通道）——守护进程可用
            entries = list_notes(limit=args.limit)
            src_label = "笔记本（OpenAPI 通道）"
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 读取 ima {src_label_hint(args)} 失败：{type(exc).__name__}: {exc}")
        return 2

    candidates = [n for n in entries if note_is_new(n, state, since_ms)]
    # 知识库侧会列出**文件夹**（media_id 以 folder_ 开头），它们不是内容条目
    folders = [n for n in candidates
               if str(n.get("media_id") or n.get("note_id") or "").startswith("folder_")]
    if folders:
        candidates = [n for n in candidates
                      if not str(n.get("media_id") or n.get("note_id") or "")
                      .startswith("folder_")]
        print(f"跳过 {len(folders)} 个知识库文件夹（非内容条目）")
    # 跳过标记过的测试笔记（ima 无删除接口，只能靠标题前缀识别）
    skipped_titles = [
        n for n in candidates
        if str(n.get("title") or "").strip().startswith(SKIP_TITLE_PREFIXES)
    ]
    if skipped_titles:
        candidates = [n for n in candidates
                      if not str(n.get("title") or "").strip().startswith(
                          SKIP_TITLE_PREFIXES)]
        print(f"跳过 {len(skipped_titles)} 条标记过的测试笔记")
    print(f"{src_label}共 {len(entries)} 条，待处理 {len(candidates)} 条")
    if not candidates:
        print("无需拉取。")
        return 0

    n_ok = n_skip = n_fail = 0
    new_state = dict(state)
    for note in candidates:
        if args.from_kb:
            nid = str(note.get("media_id") or "")
            title = (note.get("title") or "").strip() or f"ima知识库-{nid[:12]}"
        else:
            nid = str(note.get("note_id") or "")
            title = (note.get("title") or "").strip() or f"ima笔记-{nid}"
        try:
            if args.from_kb:
                text = fetch_kb_text(nid)
            else:
                text = fetch_note_text(nid)
        except Exception as exc:  # noqa: BLE001
            n_fail += 1
            print(f"  ✗ 取正文失败 {nid[:40]}：{type(exc).__name__}: {str(exc)[:80]}")
            continue
        # 「源内容不可用」的提示页 → 不是正文，跳过（实测：违规链接抓到的
        # 是「此内容因违规无法查看」错误页，52 字）
        bad = next((m for m in UNAVAILABLE_MARKERS if m in text), None)
        if bad:
            n_skip += 1
            print(f"  - 跳过（源内容不可用：{bad[:14]}）：{title[:36]}")
            continue
        # 知识库侧的 title 可能是原始 URL → 从正文抽真实标题
        if args.from_kb:
            title = extract_title(text, title)
        text = strip_leading_title(text, title)
        if len(text) < MIN_CHARS:
            n_skip += 1
            print(f"  - 跳过（正文 {len(text)} 字 < {MIN_CHARS}）：{title[:40]}")
            continue
        h = content_hash(text)
        fname = f"ima-{nid[:40]}-{h[:8]}.md"
        target = inbox / fname
        md = build_note_body(title, text, nid)
        if target.exists():
            print(f"  = 已存在，跳过：{fname}")
            n_skip += 1
        elif not args.apply:
            print(f"  → [dry-run] 将写 {fname}（{len(text)} 字）")
            n_ok += 1
        else:
            inbox.mkdir(parents=True, exist_ok=True)
            target.write_text(md, encoding="utf-8")
            print(f"  ✓ 已写入 {fname}（{len(text)} 字）")
            n_ok += 1
        new_state[nid] = {
            "modify_time": str(note.get("modify_time") or ""),
            "hash": h,
            "file": fname,
            "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    if args.apply:
        write_state(state_file, new_state)
        print(f"\n本地台账已更新：{state_file}")
    print(f"合计：处理 {n_ok} / 跳过 {n_skip} / 失败 {n_fail}")
    if not args.apply:
        print("\n（dry-run，未写任何文件；加 --apply 生效）")
    return 0 if n_fail == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="从 ima 笔记本拉取手机端存入的内容到本地收件箱")
    ap.add_argument("--apply", action="store_true",
                    help="真正写入收件箱（默认只 dry-run 预览）")
    ap.add_argument("--limit", type=int, default=50,
                    help="最多检查多少条笔记（默认 50）")
    ap.add_argument("--since", type=int, default=0,
                    help="只看近 N 小时新增/修改的笔记（0=不过滤）")
    ap.add_argument("--inbox", help="落地目录（默认 F:\\Obsidian仓库\\00-收件箱）")
    ap.add_argument("--state-dir", help="本地台账目录（默认 config/state）")
    ap.add_argument("--from-kb", action="store_true",
                    help="改读**知识库侧**条目（MCP 通道，需 WorkBuddy 在跑）"
                         "；默认读笔记本侧（OpenAPI 通道，守护进程可用）")
    args = ap.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
