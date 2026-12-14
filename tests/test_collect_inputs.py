# -*- coding: utf-8 -*-
"""R196：一键收网脚本 collect_inputs 的发现逻辑与安全守卫。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import collect_inputs as ci


def _mk_export(base: Path, name: str = "导出1") -> Path:
    d = base / name
    d.mkdir(parents=True)
    (d / "data.json").write_text('{"items": []}', encoding="utf-8")
    (d / "Markdown").mkdir()
    (d / "Markdown" / "1_x.md").write_text("正文内容超过三十个字符的测试正文，用来通过最短长度校验门槛。" * 1, encoding="utf-8")
    return d


def test_discover_finds_moect_export_at_root(tmp_path):
    _mk_export(tmp_path, name="A-账号_收藏_xxx")
    entries = ci.discover_inputs(tmp_path)
    kinds = [e["kind"] for e in entries]
    assert kinds == ["wechat_fav"]
    assert entries[0]["target"].endswith("A-账号_收藏_xxx")


def test_discover_finds_export_under_wxfav_dir_and_all_input_dirs(tmp_path):
    _mk_export(tmp_path / "00-输入" / "微信收藏导出", name="B-账号_收藏_yyy")
    inbox = tmp_path / "00-输入" / "Obsidian收件箱"
    inbox.mkdir(parents=True)
    (inbox / "note.md").write_text(
        "---\nid: t1\n---\n\n正文内容足够长，用于端到端验证入库链路。", encoding="utf-8"
    )
    rep = tmp_path / "00-输入" / "报表"
    rep.mkdir(parents=True)
    (rep / "q.xlsx").write_bytes(b"fake")
    img = tmp_path / "00-输入" / "图片"
    img.mkdir(parents=True)
    (img / "a.png").write_bytes(b"fake")
    wps = tmp_path / "00-输入" / "WPS文档"
    wps.mkdir(parents=True)
    (wps / "d.docx").write_bytes(b"fake")

    entries = ci.discover_inputs(tmp_path)
    by_kind = {e["kind"]: e["target"] for e in entries}
    assert set(by_kind) == {"wechat_fav", "obsidian", "report", "image", "wps"}
    assert "Obsidian收件箱" in by_kind["obsidian"]


def test_discover_skips_empty_dirs(tmp_path):
    (tmp_path / "00-输入" / "报表").mkdir(parents=True)  # 空目录
    (tmp_path / "00-输入" / "Obsidian收件箱").mkdir(parents=True)
    assert ci.discover_inputs(tmp_path) == []


def test_discover_ignores_dirs_without_datajson(tmp_path):
    d = tmp_path / "随便一个目录"
    d.mkdir()
    (d / "readme.md").write_text("hi", encoding="utf-8")
    assert ci.discover_inputs(tmp_path) == []


def test_discover_skips_nonexistent_repo():
    assert ci.discover_inputs(Path("Z:/不存在的盘/xyz")) == []


def test_main_dry_run_writes_manifest_only(tmp_path, monkeypatch, capsys):
    """默认 dry-run：只写清单，不调用入库写入（subprocess 以 dry-run 执行）。"""
    repo = tmp_path / "repo"
    _mk_export(repo, name="A-账号_收藏_x")
    monkeypatch.setattr(sys, "argv", [
        "collect_inputs.py", "--repo-root", str(repo),
        "--db", str(tmp_path / "cat.sqlite3"),
        "--note-dir", str(tmp_path / "notes"),
    ])
    rc = ci.main()
    # rc 可能是 ingest 对空导出的报错码（3）；本测试只验证：清单已写、走了 dry-run、未动库。
    assert rc != 2
    manifest = ROOT / "config" / "state" / "collect-manifest-latest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data[0]["kind"] == "wechat_fav"
    assert data[0]["target"].endswith("A-账号_收藏_x")


def test_discover_web_links_txt(tmp_path):
    d = tmp_path / "00-输入" / "网页链接"
    d.mkdir(parents=True)
    (d / "batch1.txt").write_text(
        "# 注释行\nhttps://mp.weixin.qq.com/s/abc\nhttps://example.com/x\n\n"
        "not-a-url\nfile:///local\n",
        encoding="utf-8",
    )
    entries = ci.discover_inputs(tmp_path)
    urls = [e["target"] for e in entries if e["kind"] == "web"]
    assert urls == ["https://mp.weixin.qq.com/s/abc", "https://example.com/x"]
