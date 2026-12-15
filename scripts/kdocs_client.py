#!/usr/bin/env python
"""金山文档开放平台 KDocs API 客户端(R204,12-15 拍板走 API 路线)。

背景:WPS 云盘 2911 个文件里 94%(2741)是「按需下载」占位,本地解析管道
拿不到;36 个 .wpsonline 在线文档本地永远只有占位符。KDocs 开放平台
(developer.kdocs.cn)个人可用,OAuth 后可列表+下载个人空间全量文件。

凭证:config/state/kdocs_credentials.json(手工填,gitignore 已覆盖)
    {"app_id": "xxx", "app_key": "xxx", "redirect_uri": "http://localhost:18089/kdocs/callback"}
令牌:config/state/kdocs_token.json(access_token 24h,refresh_token 90 天)

子命令:
  auth     起本地回调 server + 打开授权页,授权后自动换 token 存盘
  refresh  用 refresh_token 刷新 access_token
  whoami   验证 token 可用
  list     全量个人文件列表(扁平翻页);--sample 打原始响应样例

限流(测试应用):列表 10,000 次/天,下载 500 次/天 → 全量拉取用 pull_wps_cloud.py
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
CRED = ROOT / "config" / "state" / "kdocs_credentials.json"
TOKEN = ROOT / "config" / "state" / "kdocs_token.json"
BASE = "https://developer.kdocs.cn"
LOCAL_PORT = 18089
SCOPE = "access_personal_files,download_personal_files"


class KdocsError(RuntimeError):
    pass


def load_credentials() -> dict:
    if not CRED.exists():
        raise KdocsError(
            f"凭证文件不存在:{CRED}\n"
            "先到 developer.kdocs.cn 创建服务商+应用(审核约 2 个工作日),"
            "回调地址填 http://localhost:18089/kdocs/callback,"
            "拿到 APPID/APPKEY 后写入该文件:\n"
            '{"app_id": "...", "app_key": "...", '
            '"redirect_uri": "http://localhost:18089/kdocs/callback"}')
    cred = json.loads(CRED.read_text(encoding="utf-8"))
    for key in ("app_id", "app_key", "redirect_uri"):
        if not cred.get(key):
            raise KdocsError(f"凭证缺少 {key} 字段:{CRED}")
    return cred


def _api_get(path: str, params: dict) -> dict:
    url = f"{BASE}{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("code") not in (0, None):
        raise KdocsError(f"API {path} 失败: {body}")
    return body


def exchange_code(code: str, cred: dict) -> dict:
    body = _api_get("/api/v1/oauth2/access_token", {
        "code": code, "app_id": cred["app_id"], "app_key": cred["app_key"]})
    tok = body.get("data") or {}
    if not tok.get("access_token"):
        raise KdocsError(f"换 token 失败: {body}")
    tok["expires_at"] = time.time() + int(tok.get("expires_in") or 86400)
    tok["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    TOKEN.write_text(json.dumps(tok, ensure_ascii=False, indent=2), encoding="utf-8")
    return tok


def load_token(refresh_if_needed: bool = True) -> str:
    """返回可用 access_token;过期自动 refresh。"""
    if not TOKEN.exists():
        raise KdocsError("令牌不存在,先跑:python scripts/kdocs_client.py auth")
    tok = json.loads(TOKEN.read_text(encoding="utf-8"))
    if time.time() < tok.get("expires_at", 0) - 300:
        return tok["access_token"]
    if not refresh_if_needed:
        raise KdocsError("access_token 已过期(且未允许自动刷新)")
    return refresh_token(tok.get("refresh_token", ""))


def refresh_token(refresh_token_str: str) -> str:
    if not refresh_token_str:
        raise KdocsError("refresh_token 为空,重新授权:python scripts/kdocs_client.py auth")
    cred = load_credentials()
    url = (f"{BASE}/api/v1/oauth2/refresh_token?"
           + urllib.parse.urlencode({"app_id": cred["app_id"]}))
    payload = json.dumps({"app_key": cred["app_key"],
                          "refresh_token": refresh_token_str}).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("code") not in (0, None):
        raise KdocsError(f"刷新失败(90 天未用会失效,重新 auth): {body}")
    tok = body["data"]
    tok["expires_at"] = time.time() + int(tok.get("expires_in") or 86400)
    tok["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    TOKEN.write_text(json.dumps(tok, ensure_ascii=False, indent=2), encoding="utf-8")
    print("token 已刷新并写入", TOKEN.name)
    return tok["access_token"]


def auth_flow() -> None:
    """起本地回调 server,打开授权页,自动收 code 换 token。"""
    cred = load_credentials()
    state = f"kdocs-{int(time.time())}"
    got: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in qs:
                got["code"] = qs["code"][0]
                got["state"] = (qs.get("state") or [""])[0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write("授权成功,可关闭此页面。".encode("utf-8"))
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(f"回调参数异常: {qs}".encode("utf-8"))
            threading.Thread(target=self.server.shutdown).start()

        def log_message(self, *_a):  # 静默访问日志
            pass

    auth_url = (f"{BASE}/h5/auth?"
                + urllib.parse.urlencode({
                    "app_id": cred["app_id"], "scope": SCOPE,
                    "redirect_uri": cred["redirect_uri"], "state": state}))
    server = HTTPServer(("127.0.0.1", LOCAL_PORT), Handler)
    print("1) 浏览器将打开授权页,登录你的 WPS 账号并点「授权」")
    print(f"2) 授权后回调 {cred['redirect_uri']} 自动完成")
    print(f"授权页: {auth_url}\n")
    threading.Thread(target=lambda: (time.sleep(1.5), webbrowser.open(auth_url))).start()
    server.serve_forever()
    server.server_close()
    if got.get("state") != state:
        raise KdocsError(f"state 不匹配(防 CSRF): {got.get('state')}")
    tok = exchange_code(got["code"], cred)
    print(f"✅ 授权完成,token 已存 {TOKEN.name}(有效期 {tok.get('expires_in')}s)")


def list_files_flat(page_size: int = 200, max_pages: int = 1000) -> list[dict]:
    """扁平全量列表(忽略目录结构),翻页至 next_offset=-1。"""
    files: list[dict] = []
    offset = 0
    token = load_token()
    for _page in range(max_pages):
        body = _api_get("/api/v1/openapi/personal/files/flat", {
            "access_token": token, "count": page_size, "offset": offset})
        data = body.get("data") or {}
        batch = data.get("files") or data.get("list") or []
        files.extend(batch)
        nxt = data.get("next_offset", -1)
        if nxt in (-1, None) or not batch:
            break
        offset = int(nxt)
    return files


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth", help="浏览器授权并保存 token")
    sub.add_parser("refresh", help="刷新 access_token")
    sub.add_parser("whoami", help="验证 token 可用")
    p_list = sub.add_parser("list", help="全量个人文件列表")
    p_list.add_argument("--sample", action="store_true",
                        help="只打第一页原始响应(看字段名用)")
    p_list.add_argument("--out", default="",
                        help="列表存盘路径(json),不填只打印统计")
    args = parser.parse_args()

    if args.cmd == "auth":
        auth_flow()
    elif args.cmd == "refresh":
        tok = json.loads(TOKEN.read_text(encoding="utf-8"))
        refresh_token(tok.get("refresh_token", ""))
    elif args.cmd == "whoami":
        token = load_token()
        print("token 可用:", token[:8] + "…")
    elif args.cmd == "list":
        if args.sample:
            token = load_token()
            body = _api_get("/api/v1/openapi/personal/files/flat",
                            {"access_token": token, "count": 3, "offset": 0})
            print(json.dumps(body, ensure_ascii=False, indent=2)[:2000])
            return 0
        files = list_files_flat()
        print(f"共 {len(files)} 个文件")
        if args.out:
            Path(args.out).write_text(
                json.dumps(files, ensure_ascii=False, indent=1), encoding="utf-8")
            print("已存", args.out)
        else:
            for f in files[:10]:
                print(" ", json.dumps(f, ensure_ascii=False)[:140])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KdocsError as exc:
        print(f"✗ {exc}")
        raise SystemExit(1)
