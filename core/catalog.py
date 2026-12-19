"""从知识库 Markdown 重建统一编目。

这里刻意做成「可全量重建」：编目删了不丢数据，因为 .md 才是真相源。
这样多平台接入时不必维护第二份账本，也不会出现两份记录互相矛盾。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterator

from . import gone, store

PLATFORM_BY_SOURCE = {
    "collection": "douyin",
    "like": "douyin",
    "import": "generic",
    # 【2026-12-14】B站两种来源：字幕直取 / 无字幕转录。两者都是 bilibili 平台，
    # 库内的 ``bilibili-whisper`` 是溯源信息（正文来自转录），不能退化成 subtitle。
    "bilibili-subtitle": "bilibili",
    "bilibili-whisper": "bilibili",
}

FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return str(json.loads(value))
        except ValueError:
            return value[1:-1]
    return value


def parse_frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER.match(text)
    if not match:
        return {}
    result: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        result[key.strip()] = _unquote(value)
    return result


def _tags_of(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(tag) for tag in parsed] if isinstance(parsed, list) else []


def _int_or_zero(raw: Any) -> int:
    """把 frontmatter 里的整数字段转成 int；缺失/非法一律 0。

    R270：create_time 用它。0 = 未知（存量条目），不与「1970 年」混淆。
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def transcript_length(text: str) -> int:
    """统计「### 转录」小节的正文字数；没有该小节就是 0。"""
    marker = "### 转录"
    start = text.find(marker)
    if start < 0:
        return 0
    body = text[start + len(marker):]
    for stop in ("\n### ", "\n## "):
        index = body.find(stop)
        if index >= 0:
            body = body[:index]
    return len(body.strip())


def load_buckets(rows_path: Path) -> dict[str, str]:
    if not rows_path.exists():
        return {}
    try:
        rows = json.loads(rows_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mapping: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        name = Path(str(row.get("file") or "")).name
        if name:
            mapping[name] = str(row.get("bucket") or "")
    return mapping


def _native_id(meta: dict[str, str]) -> str:
    """笔记主键：抖音是 aweme_id，B站是 bvid。新增平台照此追加，别在调用方 if。"""
    return meta.get("aweme_id", "") or meta.get("bvid", "")


def iter_note_uids(note_dir: Path, platform: str) -> Iterator[str]:
    """只取 uid，不回读正文 —— 给「失效判定」用的轻量扫描。

    B站笔记（``bilibili-kb/``）是库内记录的**派生产物**，库才是真相源
    （转录/摘要都是先写库、再由 import 落 md）。若把它当 upsert 源，会用
    md 里的 ``source: bilibili-subtitle`` 盖掉库内的 ``bilibili-whisper``，
    丢掉「正文是转录来的」这条溯源信息。所以这里只回答一个问题：
    **这些 uid 现在还在不在**。
    """
    for path in sorted(note_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        native_id = _native_id(parse_frontmatter(text))
        if native_id:
            yield f"{platform}:{native_id}"


def iter_notes(knowledge_dir: Path) -> Iterator[dict[str, Any]]:
    buckets = load_buckets(knowledge_dir.parent / "scripts" / "rows.json")
    for path in sorted(knowledge_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta = parse_frontmatter(text)
        native_id = _native_id(meta)
        if not native_id:
            continue
        source = meta.get("source", "collection")
        platform = PLATFORM_BY_SOURCE.get(source, "generic")
        yield {
            "uid": f"{platform}:{native_id}",
            "platform": platform,
            "native_id": native_id,
            "title": meta.get("title", ""),
            "author": meta.get("author", ""),
            "observed_at": meta.get("observed_at", ""),
            "source_url": meta.get("source_url", ""),
            "bucket": buckets.get(path.name, ""),
            "transcript_status": meta.get("transcript_status", "not_requested"),
            "transcript_len": transcript_length(text),
            "note_path": str(path),
            "source": source,
            "tags": _tags_of(meta.get("tags", "")),
            "media_kind": meta.get("media_kind", ""),
            "image_urls": meta.get("image_urls", ""),
            "ocr_text": meta.get("ocr_text", ""),
            # R270：内容发布时间（Unix 秒）。frontmatter 里没有就是 0（未知）——
            # 存量笔记在 12-19 之前采集，当时没记这个字段。
            "create_time": _int_or_zero(meta.get("create_time", "")),
        }


# 【P0 2026-12-14】失效判定的平台白名单。
#
# 事故（2026-12-13 15:01 实测）：B站笔记落在 ``bilibili-kb/``，而本函数只扫
# ``knowledge_dir``（= douyin-kb）。seen 里只有抖音 uid → 库内 411 条 B站条目
# 全被判「已从知识库消失」，其中 349 条当场被打 gone_at（337 条有字幕正文、
# 全是 core/keep），建卷时按 gone_at 排除 → B站内容从所有卷里静默消失
# （``grep '^### ' ima-export/*.md | grep -c BV`` 实测 0）。
# 剩下 62 条新转录的会在下一次重建同样被杀。
#
# 原则：**失效判定只能针对本次真正全量扫描过的平台**。没扫过的平台看不到
# 笔记 ≠ 用户取消了收藏。宁可漏标（下次扫描到再标），不可误杀（内容出卷）。
SCANNED_PLATFORMS_DEFAULT: tuple[str, ...] = ("douyin", "generic")


def rebuild(
    db_path: Path,
    knowledge_dir: Path,
    *,
    scanned_platforms: tuple[str, ...] = SCANNED_PLATFORMS_DEFAULT,
    extra_note_roots: tuple[tuple[Path, str], ...] = (),
) -> dict[str, Any]:
    """全量重建编目。幂等：重复执行结果一致。

    ``scanned_platforms`` = 本次扫描的目录**覆盖**的平台集合。只有这些平台的
    条目会参与「消失 → 打 gone_at」判定；其余平台的库内记录原样保留。

    ``extra_note_roots`` = ``(目录, 平台)`` 列表，**只贡献 uid、不回写库**
    （B站这类「库是真相源、md 是派生产物」的平台走这里）。它的意义是让
    失效判定看得见这些平台，而不是靠 ``scanned_platforms`` 的默认值蒙着眼睛
    保护——后者一旦有人把 bilibili 加进白名单却没有真扫描，就会把整批误杀。
    """
    seen: set[str] = set()
    count = 0
    extra_seen = 0
    with store.connect(db_path) as conn:
        for item in iter_notes(knowledge_dir):
            seen.add(item["uid"])
            store.upsert_item(conn, item)
            count += 1
        for note_dir, platform in extra_note_roots:
            for uid in iter_note_uids(note_dir, platform):
                if uid not in seen:
                    extra_seen += 1
                seen.add(uid)
        # 【Q68 2026-12-05】已从知识库消失的条目（作者删帖或人工清理）：
        # 原来**直接 delete** —— 连同摘要、转录、主题归属全部消失，不可恢复。
        # 但这个项目的前提是「收藏是资产」：用户取消收藏 ≠ 想要内容被销毁。
        # 改成打 gone_at 标记（保留记录），建卷时排除。
        # ⚠ 原注释写的「用户加回收藏会自动恢复」截至 2026-12-14 **并不成立**：
        # ``gone.unmark_gone`` 零调用点。恢复动作待接到 sync/采集侧（见下）。
        stale = [
            row["uid"]
            for row in conn.execute("select uid, platform from items")
            if row["uid"] not in seen
            and (row["platform"] or "") in scanned_platforms
        ]
        if stale:
            for uid in stale:            # 逐条打标记（mark_gone 内部会 commit）
                gone.mark_gone(conn, uid)
        # 【2026-12-14 为什么**不**在重建里恢复】
        # ``gone_at`` 有两个来源：① 本函数「md 不在目录里」（知识库视角）；
        # ② 收藏同步确认「已不在当前收藏」（来源视角）。抖音笔记的 md 是**档案**：
        # 取消收藏不会删 md，所以「md 还在」不能证明条目仍被收藏。实测 249 条
        # 12-10 标记的失效收藏，md 全部还在——若按 md 恢复，等于把用户已经
        # 取消收藏的内容重新塞回卷里。
        # 恢复只能在「看到权威收藏列表」的地方做（sync/采集侧），或显式命令，
        # 不能靠 md 存在与否推断。
        restored: list[str] = []
    return {"indexed": count, "removed": len(stale), "restored": len(restored),
            "extra_seen": extra_seen}
