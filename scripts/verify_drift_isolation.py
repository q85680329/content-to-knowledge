"""验证「单条内容漂移不再中断整批」——两层验证，不依赖 pytest。

第 1 层：build_review 层，确认不抛错、分类正确。
第 2 层：直接调用 CLI 的 main()，走完整 sync → promote → 写盘，确认落盘结果。

运行：
  ./douyin-favorites-to-knowledge/.venv/Scripts/python.exe scripts/verify_drift_isolation.py
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(r"D:/douyin-knowledge")
sys.path.insert(0, str(ROOT / "douyin-favorites-to-knowledge" / "src"))
sys.stdout.reconfigure(encoding="utf-8")

from douyin_favorites_knowledge.cli import main  # noqa: E402
from douyin_favorites_knowledge.config import load_config  # noqa: E402
from douyin_favorites_knowledge.workflow import build_review, normalize_item  # noqa: E402

BASE = {"author": "测试作者", "description": "描述文本", "tags": ["测试"], "source": "collection"}


def make(aweme_id: str, title: str) -> dict:
    return {**BASE, "aweme_id": aweme_id, "title": title}


def write_config(tmp: Path) -> Path:
    (tmp / "kb").mkdir(parents=True, exist_ok=True)
    (tmp / "state").mkdir(parents=True, exist_ok=True)
    path = tmp / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "mode": "light",
                "knowledge_dir": str(tmp / "kb"),
                "ledger_path": str(tmp / "state" / "ledger.sqlite3"),
                "drift_policy": "manual",
                "transcription": {"enabled": False, "provider": "none"},
                "analysis": {"enabled": False, "provider": "none"},
                "notification": {"enabled": False, "provider": "none"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def sync(config_path: Path, items: list[dict]) -> tuple[int, dict]:
    buffer = io.StringIO()
    with patch(
        "douyin_favorites_knowledge.cli.collect_browser_favorites", return_value=items
    ), redirect_stdout(buffer):
        code = main(["--config", str(config_path), "sync"])
    text = buffer.getvalue().strip()
    return code, (json.loads(text) if code == 0 and text else {})


def check(name: str, passed: bool, detail: str = "") -> bool:
    print(f"{'PASS' if passed else 'FAIL'}  {name}{('  <- ' + detail) if detail and not passed else ''}")
    return passed


def layer_one(tmp: Path) -> bool:
    print("【第 1 层】build_review：分类与不中断")
    config = load_config(write_config(tmp))
    stable, changed = make("7000000000000000001", "稳定条目"), make("7000000000000000002", "原始标题")
    with sqlite3.connect(config.ledger_path) as conn:
        conn.execute(
            "create table promotions (aweme_id text primary key, content_sha256 text not null,"
            " note_name text not null, review_sha256 text not null, promoted_at text not null)"
        )
        for item in (stable, changed):
            normalized = normalize_item(dict(item))
            conn.execute(
                "insert into promotions values (?,?,?,?,?)",
                (f"{item['source']}:{item['aweme_id']}", normalized["content_sha256"],
                 f"collection-{item['aweme_id']}.md", "test", "2026-12-03T00:00:00+00:00"),
            )
        conn.commit()

    incoming = [stable, make("7000000000000000002", "作者后来改的标题"), make("7000000000000000003", "全新条目")]
    try:
        result = build_review(config, incoming, "verify:test")
    except Exception as exc:  # noqa: BLE001
        return check("不抛错", False, f"{type(exc).__name__}: {exc}")

    summary = result["summary"]
    ok = [
        check("不抛错", True),
        check("新增候选 = 1", len(result["items"]) == 1),
        check("漂移 = 1", summary.get("content_drift_count") == 1),
        check("漂移带 aweme_id", any(d.get("aweme_id") == "7000000000000000002" for d in result.get("drifts", []))),
    ]
    return all(ok)


def layer_two(tmp: Path) -> bool:
    print("\n【第 2 层】CLI main()：完整 sync 与落盘")
    config_path = write_config(tmp)
    kb = tmp / "kb"

    code, payload = sync(config_path, [make("7000000000000000001", "条目一"), make("7000000000000000002", "条目二")])
    seeded = (kb / "collection-7000000000000000001.md").exists()
    notes_before = {p.name: p.read_text(encoding="utf-8") for p in kb.glob("*.md")}

    incoming = [
        make("7000000000000000001", "条目一"),                     # 不变
        make("7000000000000000002", "作者后来改的标题"),            # 内容漂移
        make("7000000000000000003", "新收藏"),                     # 新增
    ]
    code2, payload2 = sync(config_path, incoming)

    ok = [
        check("首轮入库 2 条", code == 0 and seeded),
        check("次轮退出码 0（旧行为是 1）", code2 == 0, f"code={code2}"),
        check("次轮 status=committed", payload2.get("status") == "committed", str(payload2.get("status"))),
        check("次轮新增 1 条", payload2.get("promoted_count") == 1, str(payload2.get("promoted_count"))),
        check("次轮漂移 1 条", payload2.get("content_drift_count") == 1, str(payload2.get("content_drift_count"))),
        check("新条目已落盘", (kb / "collection-7000000000000000003.md").exists()),
        check(
            "漂移条目旧笔记未被改写",
            notes_before.get("collection-7000000000000000002.md")
            == (kb / "collection-7000000000000000002.md").read_text(encoding="utf-8"),
        ),
    ]
    print("\n   次轮返回:", json.dumps(payload2, ensure_ascii=False)[:220])
    return all(ok)


def main_verify() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="drift-check-"))
    try:
        first = layer_one(tmp)
        second = layer_two(tmp / "cli")
        print()
        print("结论:", "通过 —— 单条漂移不再阻断整批" if first and second else "未通过")
        return 0 if first and second else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main_verify())
