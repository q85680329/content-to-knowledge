# RUNBOOK：出事了怎么办（2026-12-06）

> 这份文档回答的是**故障**，不是**功能**。
> 功能怎么用看 `docs/USER-GUIDE.md`；设计决策看 `docs/plan-v3-2026-12-05.md`。
>
> 写它的理由：项目里有几件**不可逆**的事（ima 没有删除接口、数据库是唯一
> 数据源、抖音采集有风控）。出事时如果只能读代码猜，那就是在赌。

---

## 一、三条红线

| 红线 | 含义 | 违反的后果 |
|---|---|---|
| **ima 没有删除接口** | 投进去的条目只能改名或移动 | 投错的条目**永远清不掉**（只能改名占位） |
| **用户的 `工作` 夹是私人资料** | `工作 / 2006…2026`、`个人证件与资料`、`工作 / 图片素材`（287 张生意素材） | 误删/误改 = 毁掉用户的工作资料 |
| **数据库是唯一数据源** | 84 万字转录只在 `config/state/catalog.sqlite3` | 库坏了 = 内容全没了（除非备份可用） |

代码层面的保险：
- `core/ima_target.py` 的 `PROTECTED_ROOT_FOLDERS` —— 写入这些名字直接抛错；
- `core/upload_gate.py` —— `--apply` + `--confirm-upload` 双开关才真投递；
- `scripts/backup_db.py` —— 备份自带完整性校验。

---

## 二、常见故障与处置

### 2.1 流水线不动了（守护没跑）

**现象**：控制台「待办」数字不动，日志没有新记录。

**排查**（日志是 UTF-8）：
```powershell
# PowerShell（推荐，Windows 原生读 UTF-8，中文正常）：
Get-Content -Encoding UTF8 logs\pipeline.log -Tail 20    # 守护主日志（当前活跃）
Get-Content -Encoding UTF8 logs\watchdog.log -Tail 30    # 看门狗的判断（当前活跃）
```
```bash
# Git Bash：tail 默认按 GBK 显示 → 满屏乱码（文件本身没坏），需过 iconv：
tail -20 logs/pipeline.log | iconv -f UTF-8 -t UTF-8
tail -30 logs/watchdog.log | iconv -f UTF-8 -t UTF-8
# 端口探测（两种 shell 都行）：
python -c "import socket;s=socket.socket();s.settimeout(2);print(s.connect_ex(('127.0.0.1',18735)))"
```
- 返回 `0` = 端口在监听，守护活着（可能只是在等 ollama）；
- 返回 `111` = 守护不在。看护会自动拉起，等 3 秒再查。

> **日志名以代码里的 `LOG_FILE` 为准**（`pipeline_daemon.py` → `pipeline.log`、
> `pipeline_watchdog.py` → `watchdog.log`）。`daemon.log`（12-03 停更）与
> `supervisor.log`（旧看护，12-18 后停更）是历史文件——**照旧名 tail 会看到
> 几天前的记录，误判成「日志没动」**。
>
> 端口探测用的是 **connect 口径**（`connect_ex` 返回 0 = 可连上）。
> 守护自己判「我是不是唯一实例」用的是 **bind 口径**（`core/daemon_ports.py`），
> 两者在正常情况下等价，但 Windows 出现残留监听时 connect 会假成功。
> 判定守护是否在跑，以 `core/daemon_ports.daemon_alive()`（bind）为准。

**先分清三种「不动」**（判定顺序即下表，**按顺序查，别跳**）：

| 症状 | 判定命令 | 含义 | 处置 |
|---|---|---|---|
| 端口不通 | 上面的 `connect_ex` 返回 `111` | 守护没在跑 | 看门狗会自动拉起，等 3 秒再查；仍不通查 `logs/watchdog.log` |
| 端口通 + 日志有 `⚠` 行 | `grep '⚠' logs/pipeline.log \| tail` | **有活但某个子环节在报错**（备份/预览/投递/配置） | 按 `⚠` 后的提示处理，**子进程日志在 `logs/child-*.log`** |
| 端口通 + 日志有 `降频到 10 分钟一轮继续跑` | `grep '降频到' logs/pipeline.log \| tail` | 守护遇到**它自己修不了**的问题（数据脏、脚本崩），主动降频等人处理 | 按提示修数据/脚本，下轮自动恢复 |
| 端口通 + 日志**完全没新行** | `tail -3 logs/pipeline.log` 看最后一行时间 | 守护卡住或在下一次长等待里（转录单轮上限 55 分钟） | 等一轮；超过 55 分钟仍无新行 → 按 8.3 查触发器 |

> **冷却/退避的真实日志形态**：转录失败重试的退避记在
> `logs/child-transcribe_batch.log`（按 `2^n` 小时，上限见 `BACKOFF_CAP_HOURS`）；
> 守护层的等待只体现为「降频到 10 分钟一轮」这类降频行。
> **旧版本这里写的「第 N/5 波重试前冷却 XXX 分钟（等待抖音风控解除，逐波加长）」
> 在代码与真实日志里都不存在（实测 0 命中），照着 grep 永远找不到——已删除。**

### 2.2 ollama 不可用

**现象**：`LLM 异常默认保留` / `连接失败`。

```bash
curl -s http://127.0.0.1:11434/api/version
```
- 连不上 → ollama 没起。**注意**：ollama 必须在**用户交互会话**里跑
  （计划任务要设 Interactive），Agent 会话 spawn 必败（exit 5）。
- 显存：3080Ti 12GB，whisper 与 qwen 必须**串行**，不能同时加载。

### 2.3 数据库被锁（database is locked）

**现象**：审查脚本报 `sqlite3.OperationalError: database is locked`。

**已缓解**：`core/db_retry.py`（tenacity）会在 locked 时等 30s 重试，
最多 20 次（约 10 分钟）。守护的审查子进程事务横跨几十次 LLM 调用，
锁窗只在 commit 瞬间出现——撞上时等一下就好。

**如果超过 10 分钟还锁**：有进程持锁不放。
```bash
# Windows：看谁在用这个库
python -c "
import sqlite3,time
c=sqlite3.connect('config/state/catalog.sqlite3',timeout=3)
try:
    c.execute('pragma busy_timeout=3000'); c.execute('begin immediate'); print('能拿到写锁')
except Exception as e: print('锁着:',e)
"
```

### 2.4 ima 投递失败 / 投重了

**预防**：投递必须 `--apply --confirm-upload` 双开关。只给 `--apply` 会被
`core/upload_gate.py` 拦下并打印提示。

**已经投重了怎么办**：ima 没有删除接口。唯一的手段是**改名**：
把重复的那条改成 `[归档] 原名` 再移进「· 归档」子夹。
`scripts/archive_old_ima_volumes.py` 专门做这件事（改名前会先备份台账）。

**投递台账丢了怎么办**（`config/state/ima_upload_state.json` 没了）：
```bash
python scripts/ima_review.py --reset-ledger
```
清台账后重跑 `--apply`，会按标题兜底匹配远端已有条目（`sync_volumes`
的 `known` 字典），**不会**产生重复。

### 2.5 卷数对不上 / 目录里有幽灵卷

**现象**：`ima-export/` 里的 md 文件数 ≠ 报告里的卷数。

`build_kb.py` 现在会**自动清理过期卷**（本轮没生成的旧 md 会被删）。
如果看到多余文件，先确认它是不是「卷」：
- 命名 `{两位号}-{名字}[-{序号}].md` 的是卷；
- `plan.json`、`疑似重复清单.md` 不是卷（后者已移到 `docs/`）。

### 2.6 要恢复数据库

```bash
cd /d/douyin-knowledge
python scripts/backup_db.py --verify-only    # 先看哪些备份是好的
```
校验输出形如 `✓ catalog-20261205-2344.sqlite3（27.8 MB）schema v5，items 3356 条`。
`✗` 的别用。（上面这串是**输出格式示例**，数字不是当前值——当前库 items 4182。）

恢复步骤：
1. 停掉守护与看护（否则它们会继续写库）；
2. 备份当前库（哪怕是坏的，留个现场）；
3. 把好的备份**放到** `config/state/catalog.sqlite3`（用文件管理器复制即可；
   备份文件本身已是完整快照，不带 `-wal`，不受「禁止 copy2 复制库文件」那条限制——
   那条针对的是**正在使用的库**）；
4. **删掉同目录的 `-wal` 和 `-shm` 文件**（它们属于旧库，与新库不匹配）；
5. 起守护，`python scripts/selfcheck.py` 验证。

---

## 三、恢复演练（建议每季度做一次）

**没有演练过的备份不算备份。**

```bash
cd /d/douyin-knowledge
# 1. 校验所有备份
python scripts/backup_db.py --verify-only
# 2. 拿最新一份到临时目录，实际打开、查行数
python - << 'EOF'
import sqlite3, shutil, glob, os
# 两处备份目录都要扫：backups/ 是每日自动快照（--keep 14 份轮转），
# config/state/backups/ 是手工/迁移前快照（改判定链前的那份，往往最新最重要）。
# 只扫 backups/ 会漏掉手工备份 —— 实测手工备份更新（12-19 15:11）而
# 自动快照停在 12-19 00:02。
snaps = (glob.glob('backups/catalog-*.sqlite3')
         + glob.glob('config/state/backups/catalog-*.sqlite3'))
if not snaps:
    raise SystemExit('没有找到任何备份快照')
snap = max(snaps, key=os.path.getmtime)
print('取用', snap)
tmp = 'config/tmp/restore_test.sqlite3'
shutil.copy2(snap, tmp)
c = sqlite3.connect(tmp)
print('items', c.execute('select count(*) from items').fetchone()[0])
print('transcripts', c.execute('select count(*) from transcripts').fetchone()[0])
print('summaries ok', c.execute("select count(*) from summaries where status='ok'").fetchone()[0])
c.close(); os.remove(tmp)
EOF
```

---

## 四、数据在哪

| 数据 | 位置 | 丢了会怎样 |
|---|---|---|
| 转录 + 摘要 + 分类 | `config/state/catalog.sqlite3` | **内容全没**（靠备份恢复） |
| 向量索引 | `config/state/vector_index.sqlite3` | 语义检索失效，**可重建** |
| 视频副本 | `media/douyin/<native_id>/` | 重新转录要重新下载（可能被风控） |
| 封面 | `media/covers/` | 可重新抓 |
| 图文原图 | `media/douyin/<native_id>/NN.jpg` | 同上 |
| 投递台账 | `config/state/ima_upload_state.json` | 用 `--reset-ledger` 重置 |
| 控制台 token | `config/state/console-token.txt` | 删掉会重新生成 |

---

## 五、禁止的操作

| 不要做 | 原因 |
|---|---|
| 在 ima 客户端删「工作」夹或它的子夹 | 那是用户的私人资料，**不可恢复** |
| 直接 `rm` 掉 `config/state/catalog.sqlite3` | 唯一数据源 |
| 用 `shutil.copy2` 复制数据库文件 | WAL 模式下会漏掉 `-wal` 里未合并的数据 → 备份缺尾。用 `core.store.backup_database()` |
| 手动改 `items.decision_layer` / `decision_status` 而不同步跑 build | 卷与库口径不一致。**判卷看四态，不看 `keep_status`**——A17 起 `keep_status` 是与四态分叉的旧字段（实测 667 条 core/keep 仍是 drop 状态），改它不影响判卷，也别拿它当闸门 |
| 单独跑 `scripts/ima_upload_images.py --apply` | 已弃用（裸图投递），脚本会拒绝 |
| 在没看 `docs/kb-preview/index.html` 前就 `--apply` | 投进去删不掉 |

---

## 六、自检

任何改动之后跑一次：
```bash
cd /d/douyin-knowledge && python scripts/selfcheck.py
```
当前基线：**295 通过 / 0 警告 / 0 失败**（2026-12-19，R266 后实测）。

> 改动自检项数后须同步更新本行（口径 + 日期）。旧基线 49（2026-12-06）
> 与 294（2026-12-19 R264b）已作废——照旧数字判断「自检项数对不对」会误判成回归。
> **查当前值的命令**：`python scripts/selfcheck.py --force | tail -2`
> （带签名缓存时非全绿会真跑，约 60 秒）。

自检覆盖：A 口径一致性 / B 状态机 / C 数值边界 / D 交付闭环 /
E 进程互斥 / F 转录净化 / G 质检与禁碰保护 / H 排版规则 /
**I 代码可编译性（含守护 venv 的 3.11 兼容）** / J 投递闸门与重写闭环。

---

## 七、两个开关（2026-12-06 新增）

### 7.1 `ima.auto_deliver` —— 守护是否自动投递

**默认 `false`**。守护只重建卷（`build_kb.py --export`），
投递仍需人工跑 `build_kb.py --apply --confirm-upload`。

打开 = 授权守护自动往 ima 投（**不可逆**：ima 没有删除接口，
投错的条目只能改名不能删）。

```bash
# 打开 / 关闭
python -m core.cli config --set ima.auto_deliver=true
python -m core.cli config --set ima.auto_deliver=false
```

开启后守护在两处卷重建点（全部加工完成 / 复核裁决重建）自动投递，
投递结果写 `events` 表，失败落 `deadletter` 表，控制台「死信」页签可见。

**建议**：先把 `docs/kb-preview/index.html` 看一遍，确认排版没问题再开。

### 7.2 ima 对账（Q100）

看远端现在是什么状态、我们投的东西有没有丢：

```bash
cd /d/douyin-knowledge && python scripts/ima_reconcile.py
```

**只读远端**：不建夹、不上传、不改名、不移动、不删除。
用户的 `工作` 区只统计数量，不列标题、不进差异清单。

耗时约 **3.5 分钟**（远端 178 个夹，ima 有 0.4s 限流）。
控制台「对账」按钮是后台跑的，页面立即返回，完成后刷新即可。

输出解读：
| 字段 | 含义 |
|---|---|
| `remote_items` | 远端**我们区**的条目数 |
| `protected_items_count` | 用户自有资料区的条目数（**只读，不碰**） |
| `orphan_count` | 远端有、本地台账没记过 |
| `gone_count` | 本地有、远端已删（用户在 ima 客户端删的） |
| `duplicate_groups` | 同名重复组数（**需要人工决定保留哪个**） |

---

## 八、两类隐蔽故障（2026-12-06 实测踩出来的）

### 8.1 「本地全绿」≠「守护能跑」

守护的子进程用 **`douyin-favorites-to-knowledge/.venv/Scripts/python.exe`（Python 3.11）**，
不是开发时用的默认 python（3.13）。两边语法与依赖都不同。

实测事故：Q55 引入 `tenacity` 没装进那个 venv →
**主日志累计 104 轮 `ModuleNotFoundError`**，转录/质检/摘要全部起不来，
而开发机上所有检查都通过。

**规矩**：
- 改依赖必须装进守护用的那个 venv；
- 自检已加 **I2**（全部脚本在 venv 的 3.11 下编译）+
  **I3**（venv 能导入核心模块）——但**新依赖仍要自己装**；
- 3.12 才有的语法（比如 f-string 表达式里带反斜杠）在 3.11 下直接 SyntaxError。

### 8.2 改了代码但正在跑的进程不会报错

**后台进程早已把模块加载进内存**，改磁盘上的文件不影响它。
所以「改完没报错」不能证明「改对了」。

实测事故：`faithfulness_check.py` 缩进写错（整个模块 IndentationError），
因为当时有后台进程在跑，错误一直没暴露，直到下一次真正调用才崩。

**规矩**：改完必须**重新跑一次那个脚本**验证，别只看日志没报错。
自检 I1（全部脚本可编译）就是为此加的。

### 8.3 某一类积压「永远不动」：先查触发器，别查取数

**判断**：面板或日志里某个环节的数字长期不降，但库里有大量候选。

**先查的不是脚本能不能选出数据，而是有没有人叫它跑。**

实测事故（R17）：384 条 `needs_rewrite` 待重写，`pick_rows` 能选出、
自检全绿，但守护的 `count_pending()` 只数「从未摘要」的条目（重写候选
本来就有 ok 摘要 → 恒 0），看护的 `has_work()` 也不含重写 →
**一条都不会执行**，面板还显示「全部待办清零」。

**排查顺序**：
1. 守护主循环：该环节的计数函数是否被调、是否进空转判定与触发条件；
2. 看护 `pending_counts()` / `has_work()`：是否漏了这个键（漏了会提前停看护）；
3. 控制台 `collect_counts()`：是否漏了（漏了人看不到，误以为没活）。

三处必须共用**同一个计数函数**（现在重写走 `store.count_rewrites`），
各写一份 SQL 一定会分叉。自检 G16~G19 固化了这三处。

### 8.4 「函数存在」≠「接线存在」：三个从没执行过的函数

R18 实测发现，`core/store.py` 的 `backfill_media_kind()` 与
`core/failure_class.py` 的 `should_retry()` / `backoff_seconds()`
**全仓没有任何调用点**。后果不是报错，而是：

- `media_kind` 该补的没补（新条目一直是空串）；
- 「转录失败试满 3 次就放弃」从不生效 → 永久失败的条目天天重跑。

**规矩**：新增/修改任何「判定函数」，必须同时 `grep` 它的调用点。
只写函数不接线，等于没写。自检 G23/G24 现在钉住了这两处。

## 九、图片链接有效期（Q101）

卷内图片是抖音 CDN 签名直链，URL 里的 `x-expires` 是失效时间。
**2026-12-06 实测**：713 张图里 454 张原图集中在 **2027-01-02** 到期。

- 查现状：`python scripts/image_link_audit.py` → `output/image-link-audit-*.md`
  （同时刷新 `config/state/image-audit-latest.json`，控制台 pill 读它）。
- 重建卷时过期图会自动降级成文字说明（含本地副本路径），不再内嵌破图；
  本地预览页在过期后自动切本地副本。
- 原图本地副本在 `media/douyin/<native_id>/NN.jpg`，审计确认 454/454 齐全。
- **要在 ima 里长期看图，必须在到期前**：重新抓取详情刷新签名，或把本地
  副本上传成图片条目。只重建卷不会刷新链接（DB 里存的是入库那一刻的 URL）。

## 十、备份卫生

- `python scripts/backup_db.py`：每天第一轮由守护自动做一次；
  手工补跑也可以，默认保留 14 份。
- `python scripts/backup_db.py --verify-only`：只校验现有快照（恢复演练）。
- `python scripts/backup_db.py --normalize`：把快照从 WAL 转 delete 并清侧车。
  快照若继承 WAL，每次校验都会生成 `-wal`/`-shm`，backups/ 会积垃圾。
- ⚠ 不要用 `shutil.copy2` 复制 `catalog.sqlite3`（WAL 下会丢 `-wal` 里的尾部），
  一律走 `core.store.backup_database()`。

---

## 十一、环境变量总表（2026-12-22 补）

> 来源：`grep -rn "os.environ\|os.getenv" scripts/ core/`，逐条读上下文整理。
> **只列变量名，不列值**——凭据实际值存 `config/` 或由系统注入，禁止写进文档。
> 「默认」为代码里的兜底值；标「无」表示没设时走该脚本自己的分支逻辑。

### 11.1 控制台 / 守护

| 变量名 | 默认 | 谁读 | 作用 |
|---|---|---|---|
| `KB_CONSOLE_HOST` | `127.0.0.1` | `console_server.py:85` | 控制台监听地址 |
| `KB_CONSOLE_PORT` | `core/daemon_ports.py` 的 `CONSOLE_PORT` | `console_server.py:87` | 控制台端口（默认 18888） |
| `APPDATA` | 系统提供 | `console_server.py:1044` | 定位 Obsidian 配置，解析 vault 真身 |
| `USERPROFILE` | 系统提供 | `rebuild_when_idle.py:46` | 用户目录兜底 |
| `TEMP` | `/tmp` | `verify_pending_popup.py:52` | 弹窗验证的临时目录 |
| `PYTHONPATH` | 清空 | `selfcheck.py:7045` | 子进程隔离，避免继承污染 |

### 11.2 采集 / 转录

| 变量名 | 默认 | 谁读 | 作用 |
|---|---|---|---|
| `DOUYIN_PAGE_DELAY` | 无（采集路径设 `2.0`） | `console_server.py:2224`、`core/cli.py:224` | 抖音翻页延迟，慢一点抗风控 |
| `DOUYIN_SKIP_PLAY_URL_REFRESH` | 无 | `console_server.py`、`core/cli.py:224` | 定时同步跳过播放 URL 刷新 |
| `DOUYIN_FAVORITES_CONFIG` | 项目 `config/config.json` | `core/account_status.py:108` | 让状态探测子进程读同一份配置 |
| `DOUYIN_FAVORITES_PROFILE_DIR` | 项目 `profile` | `pipeline_daemon.py:1200`、`account_status.py:108` | 浏览器登录态目录 |
| `WHISPER_DEVICE` | 无（非 `cpu` 即尝试 GPU） | `bilibili_transcribe.py:89`、`transcribe_batch.py:341` | 转录设备选择 |
| `WHISPER_REQUIRE_GPU` | 无（`1` = 强制 GPU） | 同上 `:90` / `:344` | 没 GPU 就直接失败，不静默降级 |
| `HF_HUB_CACHE` | 项目 `models` | `ab_test_models.py:18`、`pipeline_daemon.py:1201` | 模型缓存目录 |
| `HF_HUB_OFFLINE` | 空（`1` = 离线） | `core/offline.py:50` | 断网跑模型 |
| `PATH` | 系统提供 | 多个转录脚本 | 追加项目 bin 目录后找 ffmpeg 等 |

### 11.3 ima（投递 / 对账）

| 变量名 | 默认 | 谁读 | 作用 |
|---|---|---|---|
| `IMA_KB_ID` | 空 | `core/ima_target.py:34` | 目标知识库 ID，覆盖配置文件 |
| `IMA_PLATFORM_FOLDER` | 空 | `core/ima_target.py:46` | 平台文件夹名覆盖 |
| `IMA_MIN_INTERVAL` | `0.4` | `ima_openapi.py:109` | 调用最小间隔（秒），限流 |
| `IMA_USE_PROXY` | 空（`1` = 启用） | `ima_openapi.py:85` | 代理开关 |
| `IMA_UPLOAD_CONFIRM` | 空（`1` = 确认） | `core/upload_gate.py:30` | 投递确认闸门；**默认不自动投递** |
| `IMA_OPENAPI_CLIENTID` | 空（回退 `config/client_id`） | `ima_openapi.py:57` | ima 凭据，值禁止入库 |
| `IMA_OPENAPI_APIKEY` | 空（回退 `config/api_key`） | `ima_openapi.py:57` | ima 凭据，值禁止入库 |
| `CODEBUDDY_MCP_CONFIG` | 空 | `ima_mcp_client.py:57`、`push_via_mcp.py:35` | MCP 配置 JSON（含凭据，勿打印） |

### 11.4 其它

| 变量名 | 默认 | 谁读 | 作用 |
|---|---|---|---|
| `OBSIDIAN_VAULT` | 无 | `build_obsidian.py:66`、`download_obsidian_images.py:31`、`selfcheck.py:4937` | 覆盖 vault 路径；正常从 `%APPDATA%/obsidian/obsidian.json` 解析 |
| `OLLAMA_NUM_PARALLEL` | `0` | `check_toolchain.py:166` | ollama 并发数 |
| `OLLAMA_KEEP_ALIVE` | 空 | `check_toolchain.py:221` | 模型驻留时长 |
| `VECTOR_INDEX_PYTHON` | 无 | `rebuild_when_idle.py:43` | 索引脚本的解释器覆盖 |
| `FEISHU_WEBHOOK_URL` | 空 | `refresh_new_favorites.py:114` | 飞书通知 webhook（配置文件优先） |

> ⚠ 改这些环境变量属于改运行行为。按红线三：**不可逆操作先讲影响与回滚**，
> 尤其是 `IMA_UPLOAD_CONFIRM=1`（会打开投递闸门）和 `WHISPER_REQUIRE_GPU=1`（没 GPU 直接失败）。

## 最后核对

> 本行由 Q268 守卫校验。改了本文档里的路径/数字/基线，**同批更新本块**；
> 守卫会拿这里的事实与现码/生产库对账，对不上就报红（不是"戳存在"就算过）。

- **核对日期**：2026-12-21
- **核对方式**：`python scripts/selfcheck.py --force`（全量）+ 生产库 SQL 只读对账
- **本轮基线**：`items 4210` 条｜`selfcheck 316 通过 / 0 警告 / 0 失败`｜
  `pytest 854 passed`｜`audit 19 PASS / 2 WARN / 0 FAIL`
- **守护端口**：`18735`（单实例锁）｜`18736`（supervisor 锁）｜控制台 `18888`
- **卷实物**：`douyin-kb` 3452 md｜`ima-export` 90 卷（条目去重 3801）｜vault 真身 `F:\Obsidian仓库`

<!-- Q268-FACTS
items=4210
selfcheck=316
pytest=854
daemon_port=18735
console_port=18888
-->

