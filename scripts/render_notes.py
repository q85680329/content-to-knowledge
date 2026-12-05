#!/usr/bin/env python
"""Render one standalone markdown note per collected item.

Design goals
------------
1. Every note stands alone: open it cold and you know what it is, who made it,
   where it came from, and what it says.
2. Frontmatter is machine-queryable (Dataview / grep), body is human-readable.
3. Missing data is stated, never invented. A note without a transcript says so
   and tells you how to fill it in.

Where the content comes from
----------------------------
- title / description / tags / bucket      -> scripts/rows.json
- collected_at / transcript (if any)       -> existing douyin-kb note frontmatter
- external transcript (preferred override) -> douyin-notes/transcripts/<id>.{txt,json}
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROWS = ROOT / "scripts" / "rows.json"
KB_DIR = ROOT / "douyin-kb"
OUT_DIR = ROOT / "douyin-notes"
TX_DIR = OUT_DIR / "transcripts"

STOPWORDS = set("的了是在我你他她它和就都而及与着或一个这个那个我们你们他们可以没有不是就是還是还是什么怎么为什么这样那样自己因为所以但是如果然后现在已经非常很多一些这些那些".split())
ILLEGAL = re.compile(r'[\\/:*?"<>|\n\r\t]')

TYPE_RULES = [
    ("image_post", re.compile(r"图文|图片|相册|图集")),
    ("article", re.compile(r"文章|长文|专栏")),
]


def parse_tags(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(t) for t in raw]
    if not raw:
        return []
    for loader in (json.loads, ast.literal_eval):
        try:
            value = loader(raw)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(value, (list, tuple)):
            return [str(t) for t in value]
    return []


def clean_title(title: str) -> str:
    """Hashtags live in the tags section, not in the display title."""
    text = re.sub(r"#[^\s#]+", " ", title or "")
    text = re.sub(r"\s+", " ", text).strip(" -~～。，,")
    return text or (title or "").strip() or "（无标题）"


def strip_tags(text: str) -> str:
    return re.sub(r"#[^\s#]+", " ", text or "").strip()


def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;\n])", text or "")
    return [p.strip(" 。！？!?；;\n") for p in parts if len(p.strip()) >= 6]


def bigrams(text: str) -> list[str]:
    tokens = []
    for i in range(len(text) - 1):
        pair = text[i : i + 2]
        if all("\u4e00" <= ch <= "\u9fff" for ch in pair):
            tokens.append(pair)
    return tokens


def rank_sentences(text: str, limit: int = 4) -> list[str]:
    """Extractive ranking with character-bigram TF (no tokenizer dependency)."""
    cands = sentences(text)
    if len(cands) <= limit:
        return cands
    tf = Counter(bigrams(text))
    total = sum(tf.values()) or 1
    scored = []
    for idx, sentence in enumerate(cands):
        grams = bigrams(sentence)
        if not grams:
            continue
        score = sum(tf[g] / total for g in grams) / (len(grams) ** 0.5)
        scored.append((score, idx, sentence))
    top = sorted(scored, reverse=True)[:limit]
    return [s for _, _, s in sorted(top, key=lambda x: x[1])]


def read_kb_meta(aweme_id: str) -> dict:
    path = KB_DIR / f"collection-{aweme_id}.md"
    if not path.exists():
        return {}
    head = path.read_text(encoding="utf-8")[:1200]
    meta = {}
    for key in ("observed_at", "transcript_status", "transcript_source"):
        match = re.search(rf'{key}:\s*"([^"]*)"', head)
        if match:
            meta[key] = match.group(1)
    body = path.read_text(encoding="utf-8")
    marker = "### 转录"
    if marker in body:
        chunk = body.split(marker, 1)[1]
        chunk = chunk.split("\n## ", 1)[0].strip()
        if chunk and "未" not in chunk[:10]:
            meta["transcript"] = chunk
    return meta


def load_external_transcript(aweme_id: str) -> dict | None:
    json_path = TX_DIR / f"{aweme_id}.json"
    if json_path.exists():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        return {
            "text": (data.get("text") or "").strip(),
            "source": data.get("source") or "third_party",
            "lang": data.get("lang") or "zh",
        }
    txt_path = TX_DIR / f"{aweme_id}.txt"
    if txt_path.exists():
        return {"text": txt_path.read_text(encoding="utf-8").strip(), "source": "manual", "lang": "zh"}
    return None


def infer_type(row: dict, tags: list[str]) -> tuple[str, str]:
    blob = " ".join([row.get("title") or "", row.get("desc") or "", " ".join(tags)])
    for name, pattern in TYPE_RULES:
        if pattern.search(blob):
            return name, "heuristic"
    return "video", "default"


def one_liner(title: str, desc: str, transcript: str) -> tuple[str, str]:
    if transcript:
        ranked = rank_sentences(transcript, 1)
        if ranked:
            return ranked[0][:120], "transcript"
    body = strip_tags(desc)
    for sentence in sentences(body):
        if len(sentence) >= 10:
            return sentence[:120], "desc"
    cleaned = clean_title(title)
    return cleaned[:120], "title"


def build_bullets(desc: str, transcript: str) -> tuple[list[str], str]:
    if transcript:
        return rank_sentences(transcript, 4), "transcript"
    body = strip_tags(desc)
    clauses = [c.strip() for c in re.split(r"[。！？!?；;]", body) if len(c.strip()) >= 10]
    if clauses:
        return clauses[:4], "desc"
    return [], "none"


def slug(text: str, limit: int = 24) -> str:
    value = clean_title(text).replace(" ", "-").replace("～", "").replace("~", "")
    value = ILLEGAL.sub("", value).replace("#", "")
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value[:limit].strip("-") or "note"


def render(row: dict, related: dict[str, list[tuple[str, str]]]) -> tuple[str, str]:
    aweme_id = Path(row["file"]).stem.replace("collection-", "")
    tags = parse_tags(row.get("tags"))
    meta = read_kb_meta(aweme_id)
    external = load_external_transcript(aweme_id)

    transcript, tx_source, tx_status = "", "none", "missing"
    if external and external["text"]:
        transcript, tx_source, tx_status = external["text"], external["source"], "ok"
    elif meta.get("transcript"):
        transcript = meta["transcript"]
        tx_source = meta.get("transcript_source") or "asr"
        tx_status = "ok"
    elif meta.get("transcript_status") in {"failed", "unavailable"}:
        tx_status = meta["transcript_status"]

    title = (row.get("title") or "").strip()
    desc = (row.get("desc") or "").strip()
    display = clean_title(title)
    kind, kind_source = infer_type(row, tags)
    collected = meta.get("observed_at") or ""
    try:
        human_time = (
            datetime.fromisoformat(collected).astimezone().strftime("%Y-%m-%d %H:%M")
            if collected
            else "未知"
        )
    except ValueError:
        human_time = collected or "未知"

    headline, basis = one_liner(title, desc, transcript)
    bullets, bullet_basis = build_bullets(desc, transcript)
    if bullet_basis != "none":
        basis = bullet_basis
    kind_label = {"video": "视频", "image_post": "图文", "article": "文章"}.get(kind, kind)
    kind_source_label = {"default": "默认推断", "heuristic": "标题推断"}.get(kind_source, kind_source)

    stem = f"{aweme_id}-{slug(title)}"
    url = f"https://www.douyin.com/video/{aweme_id}"
    hash_payload = json.dumps(
        {"t": title, "d": desc, "x": transcript, "g": tags}, ensure_ascii=False, sort_keys=True
    )

    front = [
        "---",
        "schema_version: 2",
        f'id: "{aweme_id}"',
        f"type: {kind}",
        f"type_source: {kind_source}",
        f'title: "{title.replace(chr(34), chr(39))}"',
        f'author: "{(row.get("author") or "未知").replace(chr(34), chr(39))}"',
        "source_platform: douyin",
        f'source_url: "{url}"',
        f'collected_at: "{collected}"' if collected else "collected_at: null",
        f'bucket: "{row.get("bucket") or "未归类"}"',
        "tags: [" + ", ".join(f'"{t}"' for t in tags[:12]) + "]",
        f"transcript_status: {tx_status}",
        f"transcript_source: {tx_source}",
        f"transcript_chars: {len(transcript)}",
        f"summary_basis: {basis}",
        "summary_model: extractive-v1",
        f'summary_updated_at: "{datetime.now(timezone.utc).isoformat(timespec="seconds")}"',
        f'content_hash: "sha256:{hashlib.sha256(hash_payload.encode()).hexdigest()[:16]}"',
        "---",
        "",
    ]

    body = [f"# {display}", "", f"> {headline}", "", "## 内容总结", ""]
    if bullets:
        source_note = {
            "transcript": "基于转录文本抽取",
            "desc": "基于收藏描述整理（尚无转录）",
        }.get(bullet_basis, "")
        if source_note:
            body.append(f"*{source_note}*")
            body.append("")
        body.extend(f"- {b}" for b in bullets)
        body.append("")
    else:
        body.append("> 本条仅有标题，没有描述与转录，无法生成实质性总结。")
        body.append("")

    body.extend(["## 转录文本", ""])
    if transcript:
        body.append(f"*来源：{tx_source}，共 {len(transcript)} 字*")
        body.append("")
        body.extend(f"{p.strip()}" for p in transcript.split("\n") if p.strip())
    else:
        reason = {
            "failed": "上次转写失败",
            "unavailable": "该条目无法获取音频",
        }.get(tx_status, "尚未发起转写")
        body.append(f"> 未获取（{reason}）。补齐方式二选一：")
        body.append(">")
        body.append(f"> - 把转录存成 `douyin-notes/transcripts/{aweme_id}.txt` 后重跑 `scripts/render_notes.py --ids {aweme_id}`")
        body.append("> - 或导入 `{text, source, lang}` 结构的同名 `.json`")
    body.append("")

    body.extend(["## 收藏描述", ""])
    body.append(desc if desc and strip_tags(desc) else "> （收藏时没有填写描述）")
    body.append("")

    body.extend(["## 标签", ""])
    body.append(" ".join(f"`#{t}`" for t in tags) if tags else "> （无标签，检索时只能命中标题）")
    body.append("")

    body.extend(
        [
            "## 元信息",
            "",
            "| 项 | 值 |",
            "| --- | --- |",
            f"| 作者 | {row.get('author') or '未知'} |",
            f"| 类型 | {kind_label}（{kind_source_label}） |",
            f"| 采集时间 | {human_time} |",
            f"| 分类 | {row.get('bucket') or '未归类'} |",
            f"| 转录 | {len(transcript)} 字 / {tx_status} |",
            f"| 原始地址 | [抖音]({url}) |",
            "",
        ]
    )

    author = row.get("author") or "未知"
    peers = [
        (stem, label)
        for peer_id, stem, label in related.get("by_author", {}).get(author, [])
        if peer_id != aweme_id
    ][:4]
    tag_peers: list[tuple[str, str]] = []
    seen_stems = {stem for stem, _ in peers}
    for tag in tags[:2]:
        for peer_id, stem, label in related.get("by_tag", {}).get(tag, []):
            if peer_id == aweme_id or stem in seen_stems:
                continue
            tag_peers.append((stem, label))
            seen_stems.add(stem)
    tag_peers = tag_peers[:4]
    if peers or tag_peers:
        body.extend(["## 相关", ""])
        if peers:
            body.append(f"**同作者（{author}）**：" + "、".join(f"[[{s}|{t}]]" for s, t in peers))
            body.append("")
        if tag_peers:
            body.append("**同标签**：" + "、".join(f"[[{s}|{t}]]" for s, t in tag_peers[:4]))
            body.append("")

    return f"{stem}.md", "\n".join(front + body).rstrip() + "\n"


def build_related(rows: list[dict]) -> dict:
    by_author: dict[str, list[tuple[str, str, str]]] = {}
    by_tag: dict[str, list[tuple[str, str, str]]] = {}
    for row in rows:
        aweme_id = Path(row["file"]).stem.replace("collection-", "")
        stem = f"{aweme_id}-{slug(row.get('title') or '')}"
        label = clean_title(row.get("title") or "")[:30]
        by_author.setdefault(row.get("author") or "未知", []).append((aweme_id, stem, label))
        for tag in parse_tags(row.get("tags")):
            by_tag.setdefault(tag, []).append((aweme_id, stem, label))
    return {"by_author": by_author, "by_tag": by_tag}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(OUT_DIR))
    parser.add_argument("--ids", nargs="*", help="只渲染指定 aweme_id")
    parser.add_argument("--limit", type=int, default=0, help="只渲染前 N 条（按 rows 顺序）")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = json.load(open(ROWS, encoding="utf-8"))
    related = build_related(rows)

    targets = rows
    if args.ids:
        wanted = set(args.ids)
        targets = [r for r in rows if Path(r["file"]).stem.replace("collection-", "") in wanted]
    elif args.limit:
        targets = rows[: args.limit]

    written, with_tx, empty = 0, 0, 0
    for row in targets:
        name, content = render(row, related)
        (out_dir / name).write_bytes(content.encode("utf-8"))
        written += 1
        if "transcript_status: ok" in content:
            with_tx += 1
        if "无法生成实质性总结" in content:
            empty += 1

    print(
        json.dumps(
            {"written": written, "with_transcript": with_tx, "title_only": empty, "out": str(out_dir)},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
