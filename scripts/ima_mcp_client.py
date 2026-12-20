#!/usr/bin/env python
"""R274：ima MCP 客户端（读**知识库侧**条目正文）。

为什么需要它
------------
R273 实测出两条通道的能力边界：

| 侧 | 读正文的方式 | 守护进程可用？ |
|---|---|---|
| **笔记本**（note） | OpenAPI `export_note` → 下载 URL | ✅ 用本地凭据（`~/.config/ima/`），不依赖 WorkBuddy |
| **知识库**（wiki） | OpenAPI **读不到**（`export_note` 返回 210005 `not author`）；只有 MCP 的 `fetch_media_content` 能读 | ❌ MCP 需 WorkBuddy 注入的会话 token |

而手机端**最顺手的分享路径**（微信「用其他应用打开」→ ima、转发给
「ima知识库」联系人）落的是**知识库侧** → 守护拉不到。

→ 所以补一个 MCP 通道：**WorkBuddy 在跑时**（本会话、计划任务触发的
nightly 都在 WorkBuddy 上下文里？否——计划任务不继承），可读知识库侧。

⚠️ **能力边界必须说清**：
- MCP 端点 `http://127.0.0.1:18046/...` 由 **WorkBuddy 桌面应用**提供；
- 鉴权头来自 WorkBuddy 注入的 `CODEBUDDY_MCP_CONFIG` 环境变量
  （Bearer token + 会话 ID），**只存在于 WorkBuddy 进程与其子进程**；
- 计划任务启动的守护进程**不继承**它 → 守护只能用笔记本通道。
→ 因此本模块是「**手动/WorkBuddy 上下文内**」的补充通道，
  不是守护的替代。守护负责笔记本侧（开机自动），本模块负责知识库侧
  （需要 WorkBuddy 在跑）。

凭据来源
--------
1. 环境变量 `CODEBUDDY_MCP_CONFIG`（JSON，含 mcpServers 与 headers）；
2. 兜底：`~/.workbuddy/projects/*.jsonl` 不读（那是会话日志，含 token 但
   不该被脚本抓取）——**不做兜底**，拿不到就明确报错。

安全边界
--------
只读：只用 `tools/call` 调 `get_knowledge_list` / `fetch_media_content`，
不调任何写接口（import_urls / create_note / rename / move / delete）。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

# 需要的 MCP 工具（只读）
TOOL_LIST = "get_knowledge_list"
TOOL_FETCH = "fetch_media_content"


class McpError(RuntimeError):
    """MCP 调用失败（凭据缺失、网络、协议错误都归到这里）。"""


def _mcp_config() -> dict:
    raw = os.environ.get("CODEBUDDY_MCP_CONFIG", "").strip()
    if not raw:
        raise McpError(
            "环境变量 CODEBUDDY_MCP_CONFIG 未设置——"
            "MCP 通道需要 WorkBuddy 运行时注入的凭据。"
            "守护进程（计划任务启动）不继承它，故此通道仅在 WorkBuddy "
            "上下文内可用；开机自动请用笔记本通道（pull_ima_inbox.py 默认模式）。")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise McpError(f"CODEBUDDY_MCP_CONFIG 不是合法 JSON：{exc}") from exc


def endpoint(server: str = "ima-mcp") -> tuple[str, dict]:
    """返回 (url, headers)。"""
    cfg = _mcp_config()
    servers = cfg.get("mcpServers") or {}
    srv = servers.get(server)
    if not srv:
        raise McpError(f"MCP 配置里没有 {server}（可用：{sorted(servers)}）")
    url = srv.get("url") or ""
    if not url:
        raise McpError(f"{server} 没有 url")
    return url, dict(srv.get("headers") or {})


class McpClient:
    """MCP streamable-http 客户端（够用即可：initialize + tools/call）。

    与 scripts/push_via_mcp.py 的实现同型（那边是 GitHub 推送专用），
    这里抽成可复用的小客户端，只做只读调用。
    """

    def __init__(self, url: str, headers: dict, timeout: int = 180):
        self.url = url
        self.timeout = timeout
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        self._id = 0

    # -- 底层 ----------------------------------------------------------
    def _post(self, body: dict) -> dict:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, **body}
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, headers=self.headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise McpError(f"MCP HTTP {exc.code}: {exc.read()[:160]}") from exc
        except Exception as exc:  # noqa: BLE001
            raise McpError(f"MCP 请求失败：{type(exc).__name__}: {exc}") from exc
        # SSE 响应：逐行找 data: {...}
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    return json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise McpError(f"MCP 响应不是 JSON：{raw[:160]}") from exc

    def initialize(self) -> dict:
        r = self._post({
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "douyin-knowledge", "version": "1"},
            },
        })
        if "error" in r:
            raise McpError(f"MCP initialize 失败：{r['error']}")
        return r.get("result") or {}

    def call_tool(self, name: str, arguments: dict) -> Any:
        """调一个工具，返回**解包后的文本内容**（而不是 MCP 响应信封）。"""
        r = self._post({"method": "tools/call",
                        "params": {"name": name, "arguments": arguments}})
        if "error" in r:
            raise McpError(f"MCP {name} 失败：{r['error']}")
        result = r.get("result") or {}
        if result.get("isError"):
            raise McpError(f"MCP {name} 返回错误：{str(result)[:200]}")
        # content: [{type:"text", text:"..."}]；若 text 本身是 JSON 串则再解一层
        chunks = []
        for c in (result.get("content") or []):
            if isinstance(c, dict) and c.get("type") == "text":
                chunks.append(c.get("text") or "")
        text = "".join(chunks)
        if not text:
            return text
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return text
        # 有的工具回 {"content": "..."} —— 取出来
        if isinstance(parsed, dict) and "content" in parsed:
            return parsed.get("content")
        return parsed

    def tools(self) -> list[str]:
        r = self._post({"method": "tools/list", "params": {}})
        return [t.get("name") for t in (r.get("result", {}).get("tools") or [])]


# -- 便捷函数 -----------------------------------------------------------


def connect(server: str = "ima-mcp") -> McpClient:
    """建连接并完成 initialize。"""
    url, headers = endpoint(server)
    c = McpClient(url, headers)
    c.initialize()
    return c


def tools() -> list[str]:
    """列可用工具名。"""
    return connect().tools()


def call_tool(name: str, arguments: dict) -> Any:
    """调一个工具并返回解包后的内容（模块级便捷入口）。"""
    return connect().call_tool(name, arguments)


def list_knowledge(kb_id: str, limit: int = 50) -> list[dict]:
    """列知识库条目（只读）。

    实测：知识库侧的条目只有 media_id / title / media_type 等**元数据**，
    没有正文——正文要靠 fetch_media_content 单独取。
    """
    c = connect()
    res = c.call_tool(TOOL_LIST, {"knowledge_base_id": kb_id, "limit": limit})
    if isinstance(res, dict):
        for key in ("knowledge_list", "knowledge_base_list", "list", "items"):
            v = res.get(key)
            if isinstance(v, list):
                return v
    return res if isinstance(res, list) else []


def fetch_media(media_id: str) -> str:
    """取知识库条目的正文（HTML 片段）。

    实测：对 `wechatarticle_*` 的 media_id 能取到**完整正文**
    （含 <h id="#activity-name"> 标题、作者、发布时间、段落、<img> 图片）。
    """
    c = connect()
    res = c.call_tool(TOOL_FETCH, {"media_id": media_id})
    return res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        cli = connect()
        print("✓ MCP 连接成功")
        print("工具：", ", ".join(cli.tools()[:12]))
    except McpError as exc:
        print(f"✗ {exc}")
        sys.exit(1)
