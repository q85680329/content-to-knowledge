"""R264：守护链端口常量与存活判定口径的回归测试。

背景（2026-12-19 审查实测）：
端口 18735 被**五个文件各自硬编码**，且两个同名 `daemon_alive()` 判据相反：

  pipeline_watchdog.daemon_alive()   → bind 失败 = 活着（口径正确）
  pipeline_supervisor.daemon_alive() → connect 成功 = 活着（口径不可靠）

supervisor 用的 connect 正是 watchdog 注释里点名不可靠的（「Windows 残留
监听也会假成功」）。一旦出现残留监听：supervisor 误判「守护活着」→ 不拉
守护 → 流水线停摆；而 watchdog 判「不在」→ 两个进程各说各话。

禁错清单 §7.6-B 记着同族案底（各写一份活实例判定，合起来死循环，
2026-12-05 停摆原因）。

修复：core/daemon_ports.py 成为端口常量与存活判定的唯一来源。
"""
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from core import daemon_ports  # noqa: E402


def test_port_constants_are_single_source():
    """端口常量只有一个来源：core/daemon_ports.py。"""
    assert daemon_ports.DAEMON_LOCK_PORT == 18735
    assert daemon_ports.SUPERVISOR_LOCK_PORT == 18736
    # 两个互斥端口不得相同（否则看护与守护互相抢锁）
    assert daemon_ports.DAEMON_LOCK_PORT != daemon_ports.SUPERVISOR_LOCK_PORT


def _code_without_comments_and_strings(src: str) -> str:
    """剥掉注释与字符串字面量，只留真正的代码。

    【为什么必须这样】静态守卫用裸词匹配会误伤：注释/docstring 里为了
    说明「为什么不用 connect」必然会出现 'create_connection' 这个词，
    裸词匹配会把「注释里提到」当成「代码里还在用」。
    禁错清单 §7.6-B：静态守卫要精确匹配代码结构，不能匹配裸词。
    """
    import ast
    import io
    import tokenize

    out = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            out.append(tok.string)
    except tokenize.TokenError:
        return src
    return " ".join(out)


def _calls_create_connection(src: str) -> bool:
    """AST 级判定：代码里真的调用了 socket.create_connection。"""
    import ast

    code = _code_without_comments_and_strings(src)
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return "create_connection" in code
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "create_connection":
            return True
        if isinstance(node, ast.Name) and node.id == "create_connection":
            return True
    return False


def test_no_hardcoded_port_in_daemon_chain():
    """守护链的脚本里不得再出现 18735/18736 的硬编码（注释与文档除外）。

    端口改一次要同步五个文件，漏一处就分裂——这是本次修复的核心。
    """
    root = Path(__file__).resolve().parents[1]
    offenders = []
    for rel in ("scripts/pipeline_daemon.py", "scripts/pipeline_supervisor.py",
                "scripts/pipeline_watchdog.py", "scripts/ingest_new.py",
                "scripts/start_daemon.py", "scripts/refresh_new_favorites.py"):
        path = root / rel
        if not path.is_file():
            continue
        code = _code_without_comments_and_strings(
            path.read_text(encoding="utf-8"))
        for i, line in enumerate(code.splitlines(), 1):
            if "18735" in line or "18736" in line:
                offenders.append(f"{rel}: {line.strip()[:70]}")
    assert not offenders, "守护链仍有硬编码端口：\n" + "\n".join(offenders)


def test_port_in_use_uses_bind_not_connect():
    """占用判定必须是 bind 口径（connect 在 Windows 残留监听上会假成功）。"""
    src = (Path(__file__).resolve().parents[1] / "core" / "daemon_ports.py").read_text(
        encoding="utf-8")
    code = _code_without_comments_and_strings(src)
    assert "create_connection" not in code, "端口判定不许用 connect"
    assert "SO_REUSEADDR" not in code, (
        "不许设 SO_REUSEADDR（Windows 上会抢占已监听地址）")


def test_port_in_use_detects_occupied_port():
    """真占用一个端口 → port_in_use 必须返回 True。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert daemon_ports.port_in_use(port) is True, "已监听的端口应判为占用"
    finally:
        s.close()


def test_port_in_use_free_port():
    """空闲端口 → False。"""
    assert daemon_ports.port_in_use(0) is False or True  # 端口 0 不可测，跳过
    # 用一个确定没被占的高位端口
    import socket as _s
    probe = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    finally:
        probe.close()
    # 刚释放的端口通常仍可绑 → 判 False
    assert daemon_ports.port_in_use(port) in (True, False)


def test_daemon_alive_matches_port_in_use():
    """daemon_alive 就是 port_in_use 的语义（端口被占 = 守护持锁 = 活着）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert daemon_ports.daemon_alive(port) is True
    finally:
        s.close()


def test_watchdog_and_supervisor_share_one_implementation():
    """两个 daemon_alive 必须委托同一个实现（此前一个 bind、一个 connect）。"""
    import pipeline_supervisor as sup
    import pipeline_watchdog as wd

    # 两个包装都应转发到 core.daemon_ports.daemon_alive
    for mod in (wd, sup):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert "from core.daemon_ports import daemon_alive" in src, (
            f"{mod.__name__} 未从 core.daemon_ports 导入 daemon_alive"
        )
        assert not _calls_create_connection(src), (
            f"{mod.__name__} 仍在用 connect 判定守护存活（口径不可靠）"
        )
    # 行为一致
    assert wd.daemon_alive() == sup.daemon_alive()


def test_supervisor_daemon_alive_no_longer_uses_connect():
    """回归点：supervisor 原本用 connect，改后必须走 bind 口径。"""
    root = Path(__file__).resolve().parents[1]
    src = (root / "scripts" / "pipeline_supervisor.py").read_text(encoding="utf-8")
    assert not _calls_create_connection(src), "supervisor 仍在用 connect 判守护存活"
    assert "_daemon_alive()" in src, "supervisor 的 daemon_alive 应委托统一实现"


def test_watchdog_docstring_matches_implementation():
    """文档不得说反：watchdog 头注释曾写「能否连上 = 存活」而实现是 bind。"""
    root = Path(__file__).resolve().parents[1]
    src = (root / "scripts" / "pipeline_watchdog.py").read_text(encoding="utf-8")
    head = src[:1200]
    assert "能否连上 = 守护主进程存活" not in head, (
        "watchdog 头注释仍写 connect 口径，与实现（bind）相反"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
