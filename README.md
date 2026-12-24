# content-to-knowledge

把散在各平台收藏里的内容抓下来，转成文字，整理成本地可搜索的 Markdown 知识库。

当前只跑通了抖音收藏这一条链路，B 站、公众号、WPS 云盘共用同一套编目、质检、摘要与分卷逻辑，尚未接入。本机实测规模（2026-12-22，生产库 `catalog.sqlite3` 直查）：4210 条收藏、3539 条已转录正文、89 个分卷（`ima-export/`，主题/弃权/素材）；有领域标题的素材已归到对应领域卷的「素材与图集」小节。规模会随同步增长，实时数字用 `knowledge.cmd status` 查。

## 它解决什么问题

抖音收藏夹是个黑洞。收藏的时候觉得"以后要看"，之后就再也没打开过——几千条收藏，能看到的只有标题，想找"那个讲混音空气感的插件"得靠翻。

这套东西做的是把「视频」变成「能搜、能读的文本」：

- 每条收藏生成一个 `.md`：标题、作者、标签、原链接、口播全文、要点摘要
- 同一个主题的条目合成一个长卷，适合顺序通读
- 全文留在本地 SQLite 和 Markdown 里，平台下架、账号异常都不影响已有内容
- 产出可以直接导入 ima 或 Obsidian

## 5 分钟试跑

只想先确认「能不能跑起来」，按这 5 步走（Windows；每一步的停点与排错见下方 [快速开始](#快速开始)）：

```bat
:: 1. 拉代码（采集器必须放在主项目内部，目录名固定）
git clone https://github.com/q85680329/content-to-knowledge.git
cd content-to-knowledge
git clone https://gitee.com/tars123/douyin-favorites-to-knowledge.git douyin-favorites-to-knowledge

:: 2. 装环境（中途只问一次显卡）
setup.cmd

:: 3. 首次配置 + 扫码（转录选 3 = 本地 Whisper，才能离线免费）
douyin.cmd setup --knowledge-dir "%CD%\douyin-kb"

:: 4. 先拉 30 条试跑
knowledge.cmd sync --max-items 30

:: 5. 打开控制台看结果
console.cmd
```

> 首次跑第 4 步会下载 Whisper 模型（约 3GB，仅一次），这段时间不计入「5 分钟」。
> 跑通后再用 `knowledge.cmd sync --max-items 300` 正式同步。

## 完整流程

```
收藏列表 API
   │  分页拉取（默认 2 秒/页）
   ▼
候选条目 ──► 与 ledger 比对 ──► 已入库则跳过
   │                              │新条目
   ▼                              ▼
下载音视频 ──► Whisper 转录 ──► 纠错（数字/专名）
                                   │
                                   ▼
                           价值过滤（要不要进库）
                                   │
                    ┌──────────────┴──────────────┐
                    ▼                             ▼
                  保留                          丢弃
                    │
                    ▼
            摘要（本地 qwen） ──► 质检三层
                                   │
                     ┌─────────────┴─────────────┐
                     ▼                           ▼
                   通过                        存疑
                     │                           │
                     ▼                           ▼
              主题分卷 → 导入 ima         隔离卷「待复核」
```

每一段的产物和状态都落在 `config/state/catalog.sqlite3` 里，`douyin-kb/*.md` 是可读的正文，`output/` 与 `ima-export/` 是分卷结果。

### 状态机

每条记录独立走这几个字段，任何一步失败只影响自己，可以单独重跑：

| 字段 | 取值 | 含义 |
|---|---|---|
| `transcript_status` | `not_requested` / `ok` / `empty` / `failed` / `filtered` / `skipped_no_video` | 有没有正文。`empty` 是视频里没人说话（纯画面），`filtered` 是价值过滤判定不进库 |
| `polish_status` | `not_requested` / `ok` / `rejected` / `failed` | 纠错是否通过。`rejected` 是终态，指纠错改坏了原文 |
| `halluc_status` | 空 / `clean` / `suspect` | 转录文本有没有编造内容 |
| `faith_status` | 空 / `ok` / `suspect` | 摘要是否忠实于原文 |
| `keep_status` | 空 / `keep` / `drop` | 最终是否进知识库 |

`drop` 不等于删除：本地 Markdown、转录、摘要都还在，把 `keep_status` 改回 `keep` 就能重新进卷。

## 技术特点

**1. 数据层从第一天就是平台无关的**

主键是 `platform:native_id`（`douyin:6661910443541400846`），平台是独立字段，不是路径前缀。接 B 站时只需写入 `bilibili:<bvid>`，编目、质检、摘要、分卷都不用改。

**2. 单一事实来源，其余都是派生**

SQLite 是状态的唯一来源，`douyin-kb/*.md` 是渲染出来的可读版本。库文件删了不丢数据，`knowledge.cmd rebuild` 能从 Markdown 重建编目。

**3. 幂等增量，靠内容指纹判断"真的变了"**

`ledger.sqlite3` 记录每条内容的 `content_sha256` 和 `review_sha256`。作者改了昵称只算元数据变化，正文没变就不重复下载、不重复转录。这决定了日常同步只花几十秒，而不是几小时。

**4. 采集与编目解耦**

采集器是独立项目（gitee 上的 `douyin-favorites-to-knowledge`），通过 `douyin.cmd` 调用，只负责登录和拿列表。编目侧 `core/` 不关心内容从哪来，所以换平台、换采集方式都不用动主链路。

**5. 质检分三层，各查各的**

| 层 | 查什么 | 触发时机 |
|---|---|---|
| 转录幻觉 | 专有名词、数字有没有原文里没有的东西 | 转录完成后 |
| 数字漂移 | 纠错前后数字是否被改坏（逐条对照原文） | 纠错完成后 |
| 忠实度检查 | 摘要里的说法能不能在原文找到支撑 | 摘要完成后，守护按 10% 抽样（单轮上限 200）；全量需 `--rate 1 --limit 0` |

> **R320（2026-12-24）口径核实**：Q66（2026-12-05）文档曾写「已统一为全量」，
> 与现码不符——`faithfulness_check.py` 的 `--rate` 默认仍是 `0.1`，守护调用
> `--limit 200` 时实际按待检量 10% 抽样、单轮上限 200（`limit` 不是全量开关）。
> 当时只改了文档措辞，未改 `--rate` 默认值。是否把守护真正改为全量
> （显式 `--rate 1` 或改默认值）属质检覆盖率口径变更，待用户拍板；在拍板前
> 以上描述以现码为准，不宣称「全量」。

存疑的进隔离卷，不进主卷，避免"看着像知识、其实是模型编的"。

**6. GPU 不可用时自动降级**

`transcribe_batch.py` 里 CUDA 初始化失败会退回 CPU int8，不会整批失败。代价是速度从约 82 倍实时降到约 10 倍实时。

**7. 编目侧全本地，转录方案可选**

摘要、质检、向量索引都在本机跑，不依赖云 API，`config/state/` 里没有密钥，只有模型名和路径。

转录要分清两侧：**编目侧**的纠错、幻觉检测是本地的；**采集侧**的语音转文字（`douyin.cmd setup` 里选）默认推荐 SiliconFlow 云端（需 `SILICONFLOW_API_KEY`，按量计费），也有「本地 Whisper」（选项 3）和「暂不转录」（选项 4）。想开箱即离线、不花钱，setup 时选 3；路径见 [`docs/USER-GUIDE.md`](docs/USER-GUIDE.md) §二第 3 步。

## 风控：怎么避免把账号搞挂

这部分是采集侧的核心，做法是"少请求、慢一点、像个人"，不是硬攻。

**不碰签名算法，复用浏览器登录态**

走 `www.douyin.com` 页面上下文里的官方 web 接口（`/aweme/v1/web/aweme/listcollection/` 拉列表，`/aweme/v1/web/aweme/detail/` 取播放地址），请求自带当前登录的 Cookie 和设备指纹，不需要逆向 `a_bogus` 之类的签名参数。

**抹掉自动化特征**

页面初始化时注入脚本处理三处最容易被识别的标志：`navigator.webdriver`、headless 模式 UA 里的 `HeadlessChrome`、缺失的 `window.chrome` 对象。

**请求节奏是实测调出来的**

| 位置 | 间隔 | 依据 |
|---|---|---|
| 收藏列表翻页 | 默认 2.0 秒，可用 `DOUYIN_PAGE_DELAY` 调 | 代码里留了注释：0.5 秒会在深度翻页时触发限流，这是踩过的坑 |
| 逐条取播放地址 | 0.2 秒/条，图片条目直接跳过 | 视频条目才需要播放地址 |
| 只要标题和链接时 | 设 `DOUYIN_SKIP_PLAY_URL_REFRESH=1` 整段跳过 | 请求量直接少一半 |

**单实例锁**

`profile/` 目录加文件锁，60 秒内拿不到锁就退出，不会出现两个进程同时用同一份登录态互相打架。历史上"同步时好时坏"多半是这个问题。

**限流识别后立刻停，不硬刚**

接口返回 `status_code != 0` 或请求超时，直接抛错退出，提示"网络慢或被限流，稍后再试"。不做自动重试轰炸，也不换 IP 重来。

**分页防死循环**

`cursor` 不前进就中止，避免在限流状态下空转几百次请求。

**有上限，不贪**

单次采集默认 200 条（`--max-items` 可调），每日转录预算默认 100 条。第一次建议 `--max-items 30` 试跑。

**失败退避，不静默**

需要二次采集的明细（内容漂移判断）失败时按 3 秒、8 秒退避重试，仍失败就显式标 `unavailable` 并告警，不会假装成功。

**不做的事**：不绕验证码、不多账号轮换、不并发抓取。任何自动化都有账号风险，建议一天不超过一次全量同步。

## 本地模型要哪些

只有转录和摘要是可选依赖，其余都是纯 Python。

| 用途 | 模型 | 磁盘 | 显存 | 不给会怎样 |
|---|---|---|---|---|
| 转录（必需） | `faster-whisper-large-v3` | 4.5GB | 约 3GB | 没有正文，只有标题 |
| 摘要（可选） | `qwen3.5:9b`（ollama） | 6.6GB | 约 8GB | 没有摘要和要点，卷里只有口播原文 |
| 向量索引（可选） | `bge-m3`（ollama） | 1.2GB | 可 CPU | 没有语义检索，只能用关键词 |

12GB 显存的卡（如 3080Ti）上，Whisper 和 qwen 需要串行跑，流水线里已经排队处理。没有 NVIDIA 显卡也能用，转录走 CPU int8，约 10 倍实时（1 小时视频约 6 分钟）。

首次运行会自动下载 Whisper 模型（约 3GB，只在第一次），之后转入离线模式。

## 接入 ima

ima 只支持 API 写知识库，且限制不少，这部分是专门适配过的。

**卷的组织方式**

文件夹名形如 `11-抖音-AI与效率`：十位是平台（`1x` 抖音、`2x` B 站、`6x` 公众号、`8x` WPS），个位是领域。ima 不支持文件夹嵌套，所以用名字前缀表达层级，手机端一屏能看完。

**三条通道，各自解决一类内容**

| 通道 | 用途 | 关键点 |
|---|---|---|
| `import_doc`（Markdown） | 主题长卷、单条笔记 | 走 markdown→富文本转换器，**会剥掉所有图片** |
| docx 上传 | 带图的内容 | 图片会被解析并重托管，是唯一能保留图片的写法 |
| 独立图片 media | 以图为主的内容（图文收藏） | 图片单独上传，可被检索 |

**存疑内容不进主卷**

忠实度或幻觉判定为 `suspect` 的条目，导入时进 `29-抖音-待复核`，人工看过再决定回主卷还是丢弃。这样知识库里看到的内容都是过了质检的。

**ima 的硬限制**（实测）

- 文件夹不能嵌套，只能靠命名分层
- `delete_knowledge` 接口返回 404，API 删不掉条目，只能在客户端手动删
- 一个账号只有一个可写知识库，没法按平台分库
- 改名可以，但移动文件夹不行（`move_knowledge` 对文件夹无效，对文件有效）

## 优点

- **编目不依赖云端**：摘要、质检、检索全在本机，断网可用；转录若选本地 Whisper 也不花钱（云端方案按需自选）
- **可重建**：正文是 Markdown，编目是派生索引，库坏了能重建
- **能增量**：靠内容指纹判断，日常同步几十秒，不重复消耗 GPU
- **能回溯**：`drop` 只是标记，原文和摘要都留着，随时可以捞回来
- **换平台成本低**：数据层平台无关，采集器可替换

## 局限

- **只在 Windows 验证过**。脚本用 `.cmd`，路径处理偏 Windows，Linux/macOS 需要自己改
- **抖音是唯一跑通的平台**。B 站链路验证过（yt-dlp + Whisper），但没有接进主流程
- **抖音接口可能变**。采集依赖页面上下文里的非公开接口，平台改动会导致采集失败，需要跟着修
- **质检有误报**。忠实度检测目前拿"字符串是否逐字出现"判断，会把纠错当成编造（`Cloud`→`Claude` 这类），隔离队列里误报偏多
- **编号会失效**。卷内序号在换卷后会变，ima 又删不掉旧条目，所以长期引用不稳定

## 快速开始

> 只想快速试跑，走前面的 [5 分钟试跑](#5-分钟试跑)；本节展开每一步的停点、配置与排错。

本工具由两个仓库组成，第二个（采集器）必须放在主项目内部，目录名固定。

```bat
:: 1. 主项目
git clone https://github.com/q85680329/content-to-knowledge.git
cd content-to-knowledge

:: 2. 采集器（负责登录与抓列表）
git clone https://gitee.com/tars123/douyin-favorites-to-knowledge.git douyin-favorites-to-knowledge

:: 3. 一键装环境（自动，中途只问一次显卡）
setup.cmd

:: 4. 首次配置 + 扫码
douyin.cmd setup --knowledge-dir "%CD%\douyin-kb"
```

装完验证：

```bat
knowledge.cmd status
python scripts\check_toolchain.py
```

只检查环境、不装任何东西：`setup.cmd --check`

### 两处会停下来等你

**① 显卡选择（`setup.cmd` 内）**

```
Do you have an NVIDIA graphics card?
  Y = 装 CUDA 运行时，转录约 82x 实时
  N = 纯 CPU，int8，约 10x 实时
```

选错不影响正确性，补装即可：`python -m pip install -r requirements-gpu.txt`。

**② 转录方案 + 扫码（`douyin.cmd setup` 内）**

选完会自动弹出抖音登录页，用手机扫码。登录态保存在 `profile/`，只在本机有效。

> **不要分享 `profile/` 目录**，它等同于你的抖音账号凭证。

## 日常使用

```bat
knowledge.cmd sync --max-items 300     :: 拉取并转录（首次会下载模型约 3GB）
douyin.cmd sync                        :: 只要标题和链接，不转录（最快）
knowledge.cmd status                   :: 查看进度
douyin.cmd login                       :: 登录过期时重新扫码
console.cmd                            :: 打开本机控制台，看实时进度
```

同步返回值的含义：

| status | 含义 | 要处理吗 |
|---|---|---|
| `committed` | 有新增并已入库 | 否 |
| `no_changes` | 没有新候选 | 否 |
| `metadata_updated` | 只有昵称等元数据变化，已自动改写 | 否 |
| `drift_skipped` | 有条目内容变动被跳过，其余已入库 | 是，跑 `knowledge.cmd drift list` |

## 本机控制台

`console.cmd` 会在后台起一个监听 `18888` 端口的小服务，打开 `admin-panel/console.html`（纯静态、无 CDN、断网可用）。默认只监听 `127.0.0.1`（仅本机）；本机 `config/state/console-host.txt` 设为 `0.0.0.0` 时会监听所有网卡，方便手机/局域网访问——**该服务无密码鉴权，开 LAN 前确认网络可信**：

- **概览**：三个状态灯（守护 / 本地模型 / 磁盘）、四个累计指标、六个环节的待办数、当前正在跑哪个子脚本及其日志尾部、最近一小时速率
- **待复核**：分页每页 20 条，按「摘要抽检 / 转录核查」筛选，点开才取全文（原文与纠错后正文左右对照），支持多选批量通过 / 丢弃，键盘 `j/k` 移动、`1` 通过、`2` 丢弃、`x` 多选、`Enter` 展开
- **日志**：`logs/` 下所有日志可切换查看，可选自动刷新并跟到底部
- **告警**：只收 `Traceback` / `ERROR` / 磁盘不足 / 登录失效；守护正常收工（`rc=0`）不算告警
- 顶部启动 / 停止 / 拉取三个按钮，调用的都是既有脚本，带二次确认与冷却倒计时

数据每 6 秒轮询一次（服务端快照缓存 8 秒）；快照超过 2 分钟没更新会在页面顶部挂「数据过期」横幅，不会让你对着旧数字猜。

`admin-panel/index.html` 是给云端/手机看的那张，数据来自云端，和本机控制台共用同一套接口形状但不同数据源。地址栏 `#review` / `#log` / `#alert` 可以直接落到对应页签。

**常驻进程不会在桌面留窗口。** 看护、守护、看门狗、进度上报都通过 `scripts/proc_flags.py` 以「隐藏控制台」方式启动：任务栏和桌面上看不到黑窗口，进度统一去控制台页面或 `logs/` 看。不要手动去关某个黑窗口——那会把整条链路带走；要停就用控制台的「停止」，或 `taskkill` 掉看护进程。

## 产出结构

```
douyin-kb/                      每条收藏一个 .md（可读正文）
config/state/catalog.sqlite3    编目与质检状态（派生索引，可重建）
config/state/ledger.sqlite3     已入库记录与内容指纹（增量判断依据）
media/                          视频与图片缓存（可删，按需重新下载）
ima-export/                     分好主题的长卷
```

`catalog.sqlite3` 删了不会丢数据，`knowledge.cmd rebuild` 会从 `douyin-kb/` 重建。

## 换机器

必须带走：`config/state/catalog.sqlite3`、`config/state/ledger.sqlite3`、`douyin-kb/`（合计约 50MB）。

**不要带 `config/config.json`**：里面的 `knowledge_dir`、`ledger_path` 是旧机器的绝对路径，照搬过去会让新机器把笔记写回旧路径。新机器跑 `setup.cmd`，检测到没有 config.json 会自动生成指向新路径的配置。

不用带（可重建）：`media/`、`models/`、`profile/`、`.venv/`、`config/config.json`。

新机器重新 `setup.cmd` + `douyin.cmd login` 扫码即可。登录态用本机 DPAPI 加密，拷过去也解不开，必须重新扫码。若已把 config.json 带过去，先删掉再跑 `setup.cmd`，或手工把 `knowledge_dir`、`ledger_path` 改成新机器实际路径（格式见 `config/settings.py`）。

## 详细文档

- [`docs/USER-GUIDE.md`](docs/USER-GUIDE.md)：准备清单、每步预期输出、常见错误排查

## 说明

- 工具走已登录浏览器的正常页面，默认 2 秒/页。但任何自动化都有账号风险，建议一天不超过一次。
- 仅用于同步**你自己账号**的收藏，请遵守抖音服务条款。
- 采集器 [douyin-favorites-to-knowledge](https://gitee.com/tars123/douyin-favorites-to-knowledge) 版权归其作者，遵循原许可证。
