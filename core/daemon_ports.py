"""守护链路的端口常量与「守护是否存活」判定（单一真相源）。

【为什么需要这个模块】
2026-12-19（R264）审查发现：端口 18735 被**四个文件各自硬编码**为
`LOCK_PORT = 18735`：

  scripts/pipeline_daemon.py      ← 真正的持有者（bind + listen 做单实例锁）
  scripts/pipeline_supervisor.py  ← 看护，判断守护是否活着
  scripts/pipeline_watchdog.py    ← 看门狗，判断守护是否活着
  scripts/ingest_new.py           ← 探测守护是否在跑

端口号改一次要同步四个文件，漏一处就出现「守护以为端口没人占、看护以为
守护占着」的分裂——禁错清单 §7.6-B 记着同一类案底（看护与守护各写一份
「还有没有活实例」判定，各自正确、合起来死循环，2026-12-05 停摆原因）。

更要紧的是：**两个同名的 `daemon_alive()` 判据相反**——

  pipeline_watchdog.daemon_alive()：bind 失败 = 活着
      注释写明理由：「connect 在 Windows 上残留监听也会假成功，只有 bind
      的结果与守护自己的判断等价」

  pipeline_supervisor.daemon_alive()：connect 成功 = 活着
      用的正是 watchdog 批评过的 connect 口径

两者在同一时刻结论相同（守护持锁时 bind 失败且 connect 成功），但一旦
Windows 出现残留监听，connect 会假成功 → supervisor 误判「守护活着」
→ 不拉守护 → 流水线停摆，而 watchdog 用 bind 判出来是「不在」→ 两者
对同一件事各说各话。

【本模块的职责】
1. 端口常量的唯一来源（改一处即全链路生效）；
2. `daemon_alive()` 的唯一实现，**用 bind 口径**（与守护自己的单实例锁
   判断等价），watchdog 与 supervisor 都用它；
3. `port_in_use()` 的唯一实现（通用端口探测，同为 bind 口径）。

【为什么坚持用 bind 而不是 connect】
Windows 上 SO_REUSEADDR 允许新 socket 抢占已被监听的地址；bind 在端口
被占时必然失败，而 connect 在残留监听上会假成功。守护的互斥就是靠 bind
建立的，所以「能不能 bind」是与守护判断等价的唯一信号。

【Windows 注意】
不要设 SO_REUSEADDR——设了它，端口被占时 bind 依然成功，判定会永远是
「未占用」，互斥失效。
"""
from __future__ import annotations

import socket

# 守护的单实例锁端口（守护 bind + listen 持有）。
DAEMON_LOCK_PORT = 18735
# 看护（supervisor）自己的单实例锁端口，与守护的区分开。
# 2026-12-04 23:08 教训：watchdog 与 supervisor 都去拉守护，两个 supervisor
# 实例同时抢同一个守护锁 → 互相 rc=5 → 10 次「崩溃」额度在 20 秒内烧光
# → 看护放弃 → 流水线彻底停下。
SUPERVISOR_LOCK_PORT = 18736
# 看门狗（watchdog）自己的单实例锁端口。
# 2026-12-20 教训：start_daemon.py 一直用 18800 判「看门狗是否已在运行」，
# 但 watchdog.py 自己从不 bind 这个端口 → 判断永远 False → 每次调用
# start_daemon 都重复拉一个看门狗（实测同时存在 4 个 watchdog 进程 = 2 组）。
# 补齐常量并让 watchdog 真正持有它，与守护(18735)/看护(18736)同为单实例锁。
WATCHDOG_LOCK_PORT = 18800
# 本机控制台（HTTP）端口。
# R266 补：原先只硬编码在 scripts/console_server.py 的 `PORT = int(os.environ.get(
# "KB_CONSOLE_PORT", "18888"))` 里——与上面两个端口同类（改一处漏 N 处），
# 但当时没进本模块。现补齐，控制台侧改为从这里取默认值。
# 注：环境变量 KB_CONSOLE_PORT 仍可覆盖（测试/临时换端口用）。
CONSOLE_PORT = 18888


def port_in_use(port: int) -> bool:
    """用 bind 判端口占用。

    不用 connect：Windows 残留监听会让 connect 假成功。
    不设 SO_REUSEADDR：Windows 上它允许抢占已被监听的地址，实测设了它
    bind 在端口被占时依然成功，判定会永远是「未占用」。

    Args:
        port: 本机端口号。

    Returns:
        True=端口已被占用；False=可绑定（没人占）。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def daemon_alive(port: int = DAEMON_LOCK_PORT) -> bool:
    """守护是否存活（唯一实现，bind 口径）。

    判据：bind 守护的锁端口**失败** = 端口已被占 = 守护持锁 = 活着。
    能绑上 = 没人占 = 守护不在。

    与守护自己的单实例锁判断完全等价（守护就是 bind 这个端口做互斥），
    所以这是最可靠的信号——比 connect 可靠（Windows 残留监听假成功），
    比 netstat 可靠（受限会话里可能看不到监听）。

    Args:
        port: 守护锁端口，默认 ``DAEMON_LOCK_PORT``。

    Returns:
        True=守护在跑。
    """
    return port_in_use(port)
