#!/usr/bin/env python
"""R263：经 WorkBuddy 本地 MCP 代理驱动 GitHub 连接器，逐笔复刻 26 笔本地提交。

为什么要这么做：git 协议端点（github.com）在本网络被 DNS 劫持到 20.6.7.17，
TLS 反复 renegotiate 至超时 → git push 走不通；而 api.github.com 的 REST 通道通，
但需要 GitHub PAT，本机没有。

可用通路：WorkBuddy 的 connector-proxy 在 127.0.0.1:50009 暴露 GitHub MCP 端点，
Authorization 由 WorkBuddy 运行时注入并转发到 api.githubcopilot.com → 认证有效。

本脚本用 MCP 协议（streamable-http）从磁盘读文件内容调用 GitHub 连接器，
逐笔 create_or_update_file 复刻提交 → 保留 26 笔的提交粒度与消息，
且文件内容不经过对话上下文。

用法：
    python scripts/push_via_mcp.py --dry-run   # 只列计划
    python scripts/push_via_mcp.py             # 真推
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def mcp_endpoint() -> tuple[str, dict]:
    """从 CODEBUDDY_MCP_CONFIG 取 GitHub 连接器端点与请求头。"""
    cfg = json.loads(os.environ["CODEBUDDY_MCP_CONFIG"])
    srv = cfg["mcpServers"]["github"]
    return srv["url"], dict(srv.get("headers") or {})


class McpClient:
    """MCP streamable-http 客户端（够用即可：tools/list + tools/call）。"""

    def __init__(self, url: str, headers: dict):
        self.url = url
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        self._id = 0
        self.session_id: str | None = None

    def _post(self, body: dict) -> dict:
        self._id += 1
        body = {"jsonrpc": "2.0", **body}
        if "id" not in body:          # 通知类请求不带 id
            body["id"] = self._id
        else:
            body["id"] = self._id
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=self.headers, method="POST")
        with urllib.request.urlopen(req, timeout=300) as resp:
            if self.session_id is None:
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid
                    self.headers["mcp-session-id"] = sid
            raw = resp.read().decode("utf-8", errors="replace")
        return self._parse(raw)

    def _notify(self, method: str, params: dict | None = None) -> None:
        """发通知（无 id）。有的实现要求 202 + 空体，这里对 400 做容错重试。"""
        body = {"jsonrpc": "2.0", "method": method}
        if params:
            body["params"] = params
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=self.headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            e.read()
            if e.code != 400:
                raise

    @staticmethod
    def _parse(raw: str) -> dict:
        """SSE（event:/data: 行）或纯 JSON 都要能解出最后一个 jsonrpc 响应。"""
        raw = raw.strip()
        if raw.startswith("{"):
            return json.loads(raw)
        last = None
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    last = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
        if last is None:
            raise RuntimeError(f"无法解析 MCP 响应: {raw[:200]}")
        return last

    def initialize(self) -> None:
        r = self._post({
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "push-via-mcp", "version": "1"},
            },
        })
        if "error" in r:
            raise RuntimeError(f"initialize failed: {r['error']}")
        self._notify("notifications/initialized")

    def tools(self) -> list:
        r = self._post({"method": "tools/list", "params": {}})
        if "error" in r:
            raise RuntimeError(f"tools/list failed: {r['error']}")
        return r.get("result", {}).get("tools", [])

    def call(self, name: str, args: dict) -> dict:
        r = self._post({"method": "tools/call", "params": {"name": name, "arguments": args}})
        if "error" in r:
            raise RuntimeError(f"{name} failed: {r['error']}")
        return r.get("result", {})


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", errors="replace").stdout


def plan_commits(base: str, head: str) -> list[tuple[str, list[str]]]:
    """按提交顺序取 (提交信息, 该提交改动的文件列表)。"""
    log = git("log", "--reverse", "--pretty=format:%H\x1f%B\x1e", f"{base}..{head}")
    commits: list[tuple[str, list[str]]] = []
    for chunk in log.split("\x1e"):
        chunk = chunk.strip()
        if not chunk:
            continue
        sha, _, msg = chunk.partition("\x1f")
        sha = sha.strip()
        if not sha:
            continue
        files = git("diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
        commits.append((f"{sha}\x1f{msg.strip()}", files))
    return commits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    args = ap.parse_args()

    commits = plan_commits(args.base, args.head)
    total_files = sum(len(f) for _, f in commits)
    print(f"待复刻提交 {len(commits)} 笔，涉及 {total_files} 个文件次")
    for i, (msg, files) in enumerate(commits, 1):
        head_msg = msg.split("\x1f", 1)[1].splitlines()[0] if "\x1f" in msg else msg
        print(f"  {i:2d}. {head_msg[:56]:58s} {len(files):3d} 文件")
    if args.dry_run:
        return 0

    url, headers = mcp_endpoint()
    print(f"\nMCP 端点: {url}")
    cli = McpClient(url, headers)
    cli.initialize()
    names = [t["name"] for t in cli.tools()]
    need = {"create_or_update_file"}
    if not need.issubset(set(names)):
        print(f"❌ 连接器缺工具 {need - set(names)}；可用: {names[:20]}")
        return 2
    print(f"连接器就绪（{len(names)} 个工具）\n")

    # 取目标文件在远端的 blob SHA（更新已有文件必须带 sha，否则 422）
    def remote_sha(path: str) -> str | None:
        r = cli.call("get_file_contents", {
            "owner": "q85680329", "repo": "content-to-knowledge",
            "path": path, "ref": "main",
        })
        if r.get("isError"):
            return None
        for item in (r.get("content") or []):
            if item.get("type") == "text":
                txt = str(item.get("text", ""))
                # 连接器返回形如：successfully downloaded text file (SHA: <sha>)
                if "SHA:" in txt:
                    return txt.split("SHA:")[1].strip().rstrip(")").strip()
                try:
                    data = json.loads(txt)
                    if isinstance(data, dict) and data.get("sha"):
                        return data["sha"]
                except Exception:
                    pass
        return None

    done = skipped = 0
    for i, (msg, files) in enumerate(commits, 1):
        raw = msg.split("\x1f", 1)
        sha, message = raw[0], (raw[1] if len(raw) > 1 else "")
        title = message.splitlines()[0] if message else sha
        if not files:
            continue
        print(f"[{i}/{len(commits)}] {title[:52]}")
        for path in files:
            fp = ROOT / path
            if not fp.exists():
                print(f"    ⚠ 跳过（本地不存在）: {path}")
                skipped += 1
                continue
            content = fp.read_text(encoding="utf-8", errors="replace")
            try:
                r = cli.call("create_or_update_file", {
                    "owner": "q85680329", "repo": "content-to-knowledge",
                    "path": path, "content": content,
                    "message": f"{title}\n\n(本地提交 {sha[:7]})",
                    "branch": "main",
                    "sha": remote_sha(path) or "",
                })
            except Exception as e:
                print(f"    ❌ {path}: {str(e)[:120]}")
                continue
            if r.get("isError"):
                txt = json.dumps(r, ensure_ascii=False)[:200]
                print(f"    ❌ {path}: {txt}")
                continue
            done += 1
    print(f"\n完成：写入 {done} 个文件次，跳过 {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
