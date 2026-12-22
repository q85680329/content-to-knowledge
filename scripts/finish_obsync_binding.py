#!/usr/bin/env python3
"""等用户在微信小程序绑定后，自动把 token/userId 写入 Obsync 配置并重启 Obsidian。

用法：
    python scripts/finish_obsync_binding.py --code 528793 --wait 900

流程：
1. 轮询 /v1/bind/status?code=<code>，直到 confirmed（拿到 token/userId）。
2. 原子写入 data.json（保留其它设置，如 syncFolder=00-收件箱）。
3. 优雅关闭 Obsidian 并重启，让插件重新加载配置。
4. 打印结果，供调用方核验。
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PLUGIN_DIR = Path(r"F:\Obsidian仓库\.obsidian\plugins\wechat-obsync")
DATA_FILE = PLUGIN_DIR / "data.json"
OBSIDIAN_EXE = Path(r"D:\Obsidian\Obsidian.exe")
API_BASE = "https://ob.agentok.top"


def poll_status(code: str) -> dict:
    url = f"{API_BASE}/v1/bind/status?code={code}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "content-type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def write_config(token: str, user_id: str) -> dict:
    raw = DATA_FILE.read_text(encoding="utf-8")
    data = json.loads(raw)
    before = dict(data)
    data["token"] = token
    data["userId"] = user_id
    data["syncFolder"] = "00-收件箱"  # 确保落库目录正确
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, DATA_FILE)
    return before, data


def _run_cmd(args: list[str]) -> str:
    """运行 Windows 命令并按容错方式解码输出（中文系统为 GBK/CP936）。"""
    r = subprocess.run(args, capture_output=True, timeout=30)
    return ((r.stdout or b"") + (r.stderr or b"")).decode(
        "utf-8", errors="replace"
    )


def kill_obsidian() -> bool:
    """强制结束所有 Obsidian 进程，并确认归零。"""
    _run_cmd(["taskkill", "/F", "/IM", "Obsidian.exe"])
    for _ in range(10):
        out = _run_cmd(["tasklist", "/FI", "IMAGENAME eq Obsidian.exe"])
        if "Obsidian.exe" not in out:
            return True
        time.sleep(1)
    print("[warn] Obsidian 进程未完全退出", file=sys.stderr)
    return False


def start_obsidian() -> bool:
    try:
        subprocess.Popen([str(OBSIDIAN_EXE)])
        return True
    except Exception as e:
        print(f"[error] 启动 Obsidian 失败: {e}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--wait", type=int, default=900, help="最长等待秒数")
    args = ap.parse_args()

    deadline = time.time() + args.wait
    print(f"等待绑定码 {args.code} 确认（最多 {args.wait}s）...", flush=True)
    status = None
    while time.time() < deadline:
        try:
            status = poll_status(args.code)
        except Exception as e:
            print(f"  poll 失败: {type(e).__name__}，重试", flush=True)
            time.sleep(5)
            continue
        st = status.get("status")
        print(f"  status={st}", flush=True)
        if st == "confirmed" and status.get("token"):
            break
        if st == "expired":
            print("绑定码已过期，请在 Obsidian 里重新生成后再运行本脚本。", file=sys.stderr)
            return 2
        time.sleep(5)
    else:
        print("等待超时，用户尚未在小程序完成绑定。", file=sys.stderr)
        return 3

    token = status["token"]
    user_id = status.get("userId", "")
    print(f"绑定成功，token 长度={len(token)}，userId={user_id}", flush=True)

    # 顺序关键：先彻底结束 Obsidian（否则旧进程内存里的空 token 会在退出时覆盖文件），
    # 再写配置，最后启动。写完后等进程稳定再核验一次，确认没被回写。
    print("先强制结束 Obsidian...", flush=True)
    killed = kill_obsidian()
    print(f"  进程已归零: {'OK' if killed else '失败'}", flush=True)

    before, after = write_config(token, user_id)
    print(f"  配置已写：syncFolder={after['syncFolder']}, token={'已填' if after['token'] else '空'}", flush=True)

    print("启动 Obsidian 让配置生效...", flush=True)
    ok = start_obsidian()
    print(f"  启动发起: {'OK' if ok else '失败'}", flush=True)
    if ok:
        time.sleep(10)
        # 核验：插件加载后不应再把 token 清空；等几秒再读一次，确认稳定
        final = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        print(
            f"核验：syncFolder={final['syncFolder']}, token={'已填' if final['token'] else '空'}",
            flush=True,
        )
        time.sleep(5)
        final2 = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        print(
            f"5秒后再核验：token={'已填' if final2['token'] else '空'}（稳定={final2['token'] == final['token']}）",
            flush=True,
        )
    return 0 if (killed and ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
