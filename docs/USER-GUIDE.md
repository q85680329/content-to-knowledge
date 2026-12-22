# 使用手册 · 抖音收藏转本地知识库

把你自己抖音账号里的收藏，抓下来、转成文字、整理成一套本地可搜索的 Markdown 知识库。

编目、质检、摘要全在你自己的电脑上跑。首次配置时若选择云端转录（选项 1/2），音视频会发给对应服务商；想完全本地处理选「本地 Whisper」（选项 3）。扫码登录和首次下载模型需要联网，其余步骤离线可用。

---

## 一、你需要准备什么

| 项 | 必需 | 说明 |
|---|---|---|
| Windows 10/11 | ✓ | 目前只在 Windows 上验证过 |
| **Python 3.11** | ✓ | **不要用 3.12 / 3.13**，numpy 2.4 与 ctranslate2 4.9 在这里装不上 |
| **ffmpeg** | ✓ | 下载视频、抽关键帧要用。`winget install Gyan.FFmpeg` |
| Git | ✓ | 拉取代码用 |
| NVIDIA 显卡 | 可选 | 有的话转录快 8 倍。没有也能跑，只是慢 |
| ollama | 可选 | 要本地大模型写摘要才需要，建议 8GB 以上显存 |
| 抖音 App | ✓ | 扫码登录用 |

**磁盘**：视频缓存很占地方。1000 条收藏预留 20GB 起。

---

## 二、三步开始

### 第 1 步：拿到代码

本工具由两部分组成，缺一不可：

```bat
:: ① 主项目（编目 / 知识库 / 质检）
git clone https://github.com/q85680329/content-to-knowledge.git
cd content-to-knowledge

:: ② 采集器（登录抖音、读收藏列表）
git clone https://gitee.com/tars123/douyin-favorites-to-knowledge.git douyin-favorites-to-knowledge
```

> 采集器的目录名必须是 `douyin-favorites-to-knowledge`，且与主项目同级（在主项目里面）。
> 主项目目录名可以随便改，脚本全部使用相对路径，不依赖具体名字。

### 第 2 步：装环境（自动，中途停 1 次）

```bat
setup.cmd
```

它会自动做 8 件事：检查 Python → 检查 ffmpeg → 检查采集器 → 建虚拟环境 → 装依赖 → **问你有没有显卡** → 下浏览器驱动 → 建目录。

**这是第 1 个停点**，只有一道题：

```
[6/8] GPU acceleration - YOUR CHOICE
  Do you have an NVIDIA graphics card?
    Y = install CUDA runtime (transcription ~82x realtime)
    N = CPU only (transcription ~10x realtime, int8)
  Your choice [Y/N]:
```

选错了不要紧：装完后再跑一次 `python -m pip install -r requirements-gpu.txt` 就能补上，转录会自动检测。

想先看看环境够不够，不装任何东西：

```bat
setup.cmd --check
```

### 第 3 步：首次配置 + 扫码（停 2 次）

`setup.cmd` 末尾会问 `Start first-time setup now? [Y/N]`，答 Y 就继续。也可以随时手动跑：

```bat
douyin.cmd setup --knowledge-dir "%CD%\douyin-kb"
```

**这是第 2 个停点，两道题：**

**① 选转录方式**

```
选择转录方案：
  1. SiliconFlow 云端（推荐，需 SILICONFLOW_API_KEY）
  2. 百炼 URL-ASR（可选，需 DASHSCOPE_API_KEY）
  3. 本地 Whisper（无 API 费用；首次约下载 500 MB 模型，需要 ffmpeg）
  4. 暂不转录（只保存标题、描述与链接）

选择 [1/2/3/4，默认 1]:
```

注意：程序默认是 **1**（云端，需 API key）。是否联网、是否花钱取决于这里选哪个：

- 想**完全离线、不花钱** → 选 **3**（本地 Whisper，本手册推荐离线用户选它）
- 有 SiliconFlow 账号、想省本地算力 → 选 **1**（默认，按量计费）
- 只想先看标题 → 选 **4**，以后可改

**② 扫码**

选完会自动弹出浏览器，显示抖音登录页。**用手机抖音 App 扫码**，扫完等页面跳转到收藏页，程序会自动保存登录态并关闭浏览器。

> 登录态存在 `profile/` 目录，只在你本机有效。**不要把它发给任何人**，那等于把你的抖音账号交出去。

看到下面这样的输出就成功了：

```json
{"status": "ready", "login": "ok", "transcription": "local"}
```

### 第 4 步：验证

```bat
knowledge.cmd status
python scripts\check_toolchain.py
```

`status` 返回 `"status": "ok"` 即正常。`check_toolchain` 会逐项报告 ollama / 显存 / ffmpeg / 浏览器驱动是否就绪。

---

## 三、日常怎么用

### 拉新收藏

```bat
knowledge.cmd sync --max-items 300
```

首次运行会**下载 Whisper 模型**（`large-v3`，约 3GB，只在第一次），之后离线。嫌大可以换小模型：

```bat
python scripts\transcribe_batch.py --model small
```

### 只要标题不要正文（最快）

```bat
douyin.cmd sync
```

只抓列表存成 Markdown，不转录。后面想补转录再跑 `knowledge.cmd enrich`。

### 看进度

```bat
knowledge.cmd status
```

想要一个界面，双击 `console.cmd`：本机控制台会开在 `http://127.0.0.1:18888/`（默认只监听本机，不上云，断网也能用）。若要在手机/局域网访问，把 `config/state/console-host.txt` 改成 `0.0.0.0` 后重启控制台；**该服务没有密码鉴权，开 LAN 前确认网络可信**。

- **概览**看四件事：现在在跑哪一步、六个环节各剩多少、速度是多少条/小时、磁盘还剩多少
- **待复核**是唯一需要你花时间的地方：一页 20 条，点「查看全文」才展开原文和纠错后正文，确认是语音识别同音字就点「通过」，内容不对就点「丢弃」；可以勾选多条一起处理
- **占位队列**（R209）：正文补抓的进度页——pending 在自动重试不用管；dead（连败降级）等你在手机上复制正文，兜底完或放弃就点「人工关闭」结束记录；「摘要对照」可并排核对摘要与原文
- **待归类**（R209）：支持勾选多条批量「保留（迁主卷）/ 排除 / 重判」
- 页面顶部如果出现「数据过期」横幅，说明流水线停了或进度进程没起来，不是页面坏了
- **双面板分工**（R209）：`/`（console.html，本机）是唯一功能源；`/cloud`（index.html）只是只读子集。改功能改 console，再同步 index 的只读块，不要在 index 里加新逻辑

### 登录过期了

抖音登录态大约几个月失效。症状：同步报 `login_required`。

```bat
douyin.cmd login
```

重新扫码即可，**知识库和已转录内容都不受影响**。

---

## 四、跑完你会得到什么

```
douyin-kb/                      每条收藏一个 .md 文件
  ├── collection-7xxxx.md           标题 / 作者 / 标签 / 链接
  │                                 口播原文（转录）
  │                                 摘要 / 要点
  └── ...
config/state/catalog.sqlite3     编目库（标题、状态、质检结果）
media/                           下载的视频与图片
output/                          整理好的长卷（每卷几十条，适合通读）
```

随手打开一个 `.md` 就能读，也能直接丢进 Obsidian、VS Code、任何支持 Markdown 的笔记软件。

---

## 五、几个常见问题

**Q：转录很慢怎么办？**
看 `check_toolchain.py` 输出。如果是 CPU 模式，1 小时视频约 6 分钟。想快就装 GPU 依赖（`requirements-gpu.txt`），能到 45 秒。

**Q：能不能只存不转录？**
能。`douyin.cmd sync` 或者 setup 时选 4。之后想补：`knowledge.cmd enrich plan` 再跑转录脚本。

**Q：我的收藏太多，第一次要跑多久？**
300 条大约 1-2 小时（含转录）。建议先 `--max-items 30` 试跑，确认没问题再全量。

**Q：会封号吗？**
工具走的是你已登录浏览器的正常页面，带随机延迟（默认 2 秒/条）。但**任何自动化都有风险**，建议不要高频跑，一天一次足够。

**Q：能同步点赞吗？**
可以，登录时加 `--source like`：

```bat
douyin.cmd login --source like
```

**Q：换电脑了怎么办？**
**三样东西必须带走**：`config/state/catalog.sqlite3`（编目库）、`config/state/ledger.sqlite3`（内容指纹库，带它才能增量同步、不重复转录）、`douyin-kb/` 目录（笔记原文）。合计约 50MB。
**不要带走 `config/config.json`**——它里面的 `knowledge_dir`、`ledger_path` 是旧机器的绝对路径
（如 `D:\douyin-knowledge\...`），照搬过去会让新机器把笔记写回旧路径，且旧路径不存在时脚本会失败。
新机器重新跑 `setup.cmd`（检测到没有 config.json 会自动生成指向新机器路径的配置），
再跑 `douyin.cmd login` 扫码即可。`media/`、`models/`、`profile/`、`.venv/`、`config/config.json` 不用带（可重建或自动生成）。

如果已经把 config.json 带过去了：先把文件删掉再跑 `setup.cmd`，或手工把里面
`knowledge_dir`、`ledger_path` 两个值改成新机器上的实际路径（格式见
`config/settings.py`）。改完可用 `setup.cmd --check` 核对。
若用 B站导入，`bilibili-kb/` 目录也一并带走。

**Q：为什么桌面上看不到任何窗口，是没在跑吗？**
在跑。看护、守护、看门狗都按「无可见窗口」方式启动（`scripts/proc_flags.py`），不会在桌面或任务栏留黑窗口。判断有没有在跑，用 `knowledge.cmd status`、控制台页面，或看 `logs/` 里最新的日志。**不要**去任务管理器里随手结束 python 进程——要停就在控制台点「停止」。反过来，如果桌面上突然冒出一个标题是 `...\.venv\Scripts\python.exe` 的黑色窗口，那说明有脚本绕过了统一启动方式，属于 bug，应该报出来。

---

## 六、进阶（可选）

### 本地大模型写摘要

需要先装 [ollama](https://ollama.com)，然后：

```bat
ollama pull qwen3.5:9b
```

再跑 `scripts/summarize_batch.py`（用本地模型给已转录的条目写摘要卡片）。
没有 ollama 也能用，只是没有摘要，只有口播原文。

> 注：`scripts/build_summary.py` 已于 R264 归档（它基于早期一次性快照
> `scripts/rows.json` 生成主题摘要，不用本地模型）。本节入口是
> `summarize_batch.py` —— 唯一「用本地模型写 L0 摘要」的脚本。

显存建议 8GB 以上。本项目全部脚本默认就用 `qwen3.5:9b`（纠错 / 摘要 / 质检 / 关键帧四处都用它）。

### 生成通读长卷

```bat
python scripts\build_kb.py
```

把几百条同主题的收藏合并成一个 `.md` 长卷，方便一次读完。

---

## 七、导入其他平台的知识（书签 / 公众号 / 小红书 / WPS / 微信收藏 / 网页 / 文字 / 图片）

抖音/B 站之外的零碎知识也能进同一个本地库。**三步**：取素材 → 写清单 → 先预览再导入。

**1. 取素材**（各平台做法）：

| 来源 | 怎么拿 |
|---|---|
| 书签 | 浏览器书签管理器 →「导出书签」得 `.html` |
| 公众号 | 文章在浏览器打开 → 另存为「网页，仅 HTML」；或用导出工具得 `.md` |
| 小红书 | 用开源导出工具（RedLink / xhs-extractor）导出成 `.md` |
| WPS | 云盘本地同步目录，或任意本地办公文件夹（docx/xlsx/pdf/pptx 等 14 种格式） |
| 微信收藏 | 用 **Moect**（开源，GPL-3.0）连接电脑微信 →「收藏」页刷新 → 勾选需要的条目 → 导出，得到一个文件夹（含 `data.json` 和 `Markdown/`）；清单里 target 填这个**文件夹** |
| 网页 | 直接给链接 |
| 文字 | 直接写进清单 |
| 图片 | 截图 `.png/.jpg`，自动 OCR 提字 |

公众号/小红书**只接本地导出文件**，不做在线抓取（避免反爬与登录 Cookie 风险）。
微信收藏也**只读 Moect 导出的文件夹**，不读加密的微信数据库、不扫码、不碰登录态；公众号类型的收藏若想连正文一起存，导出时勾选「联网保存正文」。

**微信收藏里的公众号文章**：正文导入顺序是 逐条 Markdown → `data.json` 的 `text` → `data.json` 的 `blocks`。Moect 勾选「联网保存正文」后，公众号正文挂在 `blocks`，所以即使你只保留了 `data.json`（没带 `Markdown/` 目录），正文也不会丢；「未勾选联网保存正文」这类系统提示不会被当成正文写入。未勾选时只会保存标题、摘要和原链接，导出的正文提示会明确标注，不会被误当作文章正文。

**2. 写清单**：复制 `config/manifest.example.json`，改成你的文件或链接（UTF-8 JSON 数组）。例：

```json
[
  {"kind": "bookmark", "target": "D:/导出/书签.html"},
  {"kind": "wechat",   "target": "D:/导出/文章.html"},
  {"kind": "wps",      "target": "D:/WPS云盘/资料"},
  {"kind": "wechat_fav", "target": "D:/文档/Moect/exports/收藏导出"},
  {"kind": "note",     "text": "随手记的一个知识点"},
  {"kind": "image",    "target": "D:/截图/图1.png"}
]
```

**3. 先预览、再导入**：

```bat
.venv\Scripts\python.exe scripts\ingest_sources.py 我的清单.json --dry-run
.venv\Scripts\python.exe scripts\ingest_sources.py 我的清单.json
```

导入后由守护自动摘要 → 抽检 → 进卷；重复导入自动跳过；**不会上传 ima**。
详细格式与常见问题见本地文档 `docs/multi-source-ingest.md`。

**导入即自动分类**：每条内容一入库就按标题/正文自动打上主题标签，其中
「办公与演示」（PPT、模板、述职、WPS/Excel）和「商业与零售」（饮料、快消、零售、
经销商、品牌营销）是两类专门分出来的可见分类，进卷后用主题标签区分；判不出的
留在待归类，不硬塞。分类只写本地数据库的主题表，不动收藏状态、不建新 ima 文件夹。

**公众号正文自动补抓**：Moect 导出时若没勾「联网保存正文」，公众号收藏可能只剩标题+链接+
失败提示。现在**导入时会自动补齐**：只对「微信收藏 + `mp.weixin.qq.com` 链接 + 正文不足/
带失败提示」的条目请求公开文章页，按 `js_content` 提取正文，再走原来的落库和分类链。
请求不带 Cookie、不用登录态、不碰微信数据库；抓不到（文章被删、需验证、图片型文章）
就保留原正文继续入库，不会导致整批失败。同一收藏按 id 幂等，重导只更新不重复。

想关闭联网补抓，加 `--no-enrich`；`--enrich-pause 0.35` 控制连续抓取间隔（默认 0.35 秒），
`--enrich-timeout 12` 控制单篇超时。`--dry-run` 全程不联网。

**已经入库的旧条目**不会被重复导入覆盖（保护已有摘要）。若想给它们补正文，用独立的
定向刷新脚本：先 `python scripts/refresh_wxfav_bodies.py` 预览，确认后加 `--apply` 写库。
它只处理「微信收藏 + 公众号链接 + 正文过短/抓取失败」的条目，写前自动备份数据库，
只有新正文显著更长（+100 字且至少 1.5 倍）才覆盖；被覆盖条目的摘要会标记为待重写，
由守护自动重新生成。可用 `--uid <uid>` 只刷指定条目。

---

## 八、出问题了

```bat
python scripts\check_toolchain.py --verbose
```

按提示逐项排查。常见三类：

| 现象 | 原因 | 处理 |
|---|---|---|
| `pip install` 报 numpy / ctranslate2 编译失败 | Python 版本不对 | 必须 3.11，重装 |
| 同步报 `login_required` | 登录态过期 | `douyin.cmd login` 重扫 |
| 转录报模型下载失败 | 网络 / 磁盘 | 检查 `models/` 空间，或设 `HF_ENDPOINT=https://hf-mirror.com` |
| 关键帧抽不出来 | 没有 ffmpeg | `winget install Gyan.FFmpeg` 后重开终端 |

## 九、夜间维护（R198：一键收网+重试+备份+轮转+全量自检）

每天开机后（或睡前）跑一条命令，整条维护链自动走完：

```bash
python scripts/nightly_maintenance.py                 # 五步全跑（轮转只预览）
python scripts/nightly_maintenance.py --dry-run       # 只看计划不执行
python scripts/nightly_maintenance.py --install-task  # 打印挂 Windows 开机自启的命令
```

固定步骤（前一步失败不阻断后续，结果写进报告）：

| 步 | 做什么 | 说明 |
|---|---|---|
| collect | 一键收网 | 扫 config.json 配置的两个输入根（F:\本地仓库 + F:\Obsidian仓库）入库，uid 幂等 |
| enrich_retry | 待补重试 | 补抓失败正文重试一批（默认 30 条，指数退避） |
| backup | 数据库快照 | 在线备份 + integrity 校验（`backup_db.py --keep`，默认保留最近 **14** 份） |
| rotate | 备份轮转 | **默认只列出会删谁**；真删必须加 `--rotate-apply` |
| selfcheck | 全量自检 | 只读，跑 selfcheck.py 全量守卫（A~W）。守护每轮只跑 `--fast`，静态项靠这里兜底；失败只记报告、不拦备份。**R224/F5 签名缓存**：源码+库结构未变且上次全绿时秒级复用结论（日志有「[F5] 签名缓存命中」），不再每次登录都烧 18 分钟；要强制真跑用 `selfcheck.py --force` |

报告落在 `output/nightly-report-<时刻>.md` 和 `output/nightly-latest.json`，
手机/控制台随时可查。安全：编排层自身不删任何文件；轮转真删走 backup_guard
（自带保留规则：最近 N 份 + 每周锚点 + 意图标记 + 最老一份）。
`--skip selfcheck` 可在紧急排障时跳过这一步；签名未变时全量自检秒级返回，
真跑（源码/库结构变化或首次）约 16~18 分钟。

自检单独点名重跑（R224 阶段 2，改一处想只验一组时用 `--only`，不污染全绿缓存）：

```bash
python scripts/selfcheck.py --only A,W       # 只跑口径一致性 + 嵌套测试套件
python scripts/selfcheck.py --only F5        # 只验签名缓存守卫
python scripts/selfcheck.py --force          # 忽略缓存真跑全量并刷新签名
python scripts/selfcheck.py --fast         # 守护专用快模式（A+B+E，~1 分钟）
```

可用组：A口径 B状态 C数值 D交付 E互斥 F转录 G质检 H排版 I编译 J闸门 K卫生
L新鲜度 M终态 N分流 O静默 P-OCR Q闸门/A17/A18 R分档 S忠实度 T幻觉 U冲突
V渲染 W嵌套测试 F5缓存。不带 `--only` 时行为完全不变（全量或 `--fast`）。

## 十、Obsidian 收件箱与手机速存（R200）

Vault 固定在 `F:\Obsidian仓库`，目录骨架：

| 目录 | 用途 | 谁写 |
|---|---|---|
| `00-收件箱` | 手写/手机速存的输入，**永不覆盖** | 你（电脑/手机坚果云同步） |
| `10-知识库` | 本地库的只读镜像（R203：frontmatter/callout/双链/Bases） | 程序 |
| `90-模板` | 笔记模板 | 你 |
| `99-附件` | 图片等附件 | 你 |

收网自动扫 `00-收件箱` 的 `.md`；目录名与扫描根都在 `config/config.json` 的 `inputs` 段，
改配置即可换路径，不需要改代码。安卓/iOS 的「存知识库」快捷指令配置步骤见
`docs/multi-source-ingest.md` §十。

**手机闭环**：任何 App → 分享 →「存知识库」快捷指令 → 坚果云同步 → 收件箱 →
一键收网/夜间维护 → 本地库 → 精选层后续投 ima（R201，未启用）。

**收件箱自动清空（R275，2026-12-20）**：手机投进 `00-收件箱` 的内容，由常驻守护每轮自动
「入库 → 分类 → 摘要 → 图片归位 → 清空收件箱 → 重建 Obsidian 镜像」。清理脚本
`scripts/clean_ingested_inbox.py` 只清「已确认入库」的源文件（库里有 uid + 正文已落盘），
图片先归位到 `generic-kb\附件资源\` + `ima-export\附件资源\` 校验通过后才送系统回收站（可还原），
带 `keep_inbox: true` frontmatter 的文件永不删。默认 dry-run，`--apply` 才真做。
开关 `config.json inputs.auto_inbox` / `auto_mirror`（默认开）。

** Obsidian 镜像（R203/R206/R275）**：`python scripts/build_obsidian.py` 把本地库渲染进 `10-知识库/`：
frontmatter 属性（domain/no/seq/status/faith/evidence）供 Bases 筛选、摘要用 `> [!abstract]` callout、
相关条目用 `[[编号|标题]]` 双链（编号锚点在 frontmatter `aliases`）。R206 起文件名不带序号——
是剥离尾部 `#话题标签`/`@账号提及` 的干净标题（重名标题自动追加 `(编号)` 消歧），标题原始形态
保留在 frontmatter `title` 不影响搜索。首页 MOC 与「全部收藏/待复核/待判断/抖音/B站/微信」
六个视图在 `10-知识库/00-导航/`，列表以 `seq` 序号列打头。`--incremental` 只重写变化条目，
你在 AUTO 区外「我的笔记」手写的内容永不覆盖。
程序**不碰** `00-收件箱`、`90-模板`、`.obsidian/`（主题/插件配置原样保留）。图片本地化另跑
`python scripts/download_obsidian_images.py`，与生成器共用同一个 vault 配置。

---

## 最后核对

> 本行由 Q268 守卫校验。改了本文档里的路径/数字/基线，**同批更新本块**；
> 守卫会拿这里的事实与现码/生产库对账，对不上就报红（不是"戳存在"就算过）。

- **核对日期**：2026-12-21
- **核对方式**：`python scripts/selfcheck.py --force`（全量）+ 生产库 SQL 只读对账
- **本轮基线**：`items 4210` 条｜`selfcheck 316 通过 / 0 警告 / 0 失败`｜
  `pytest 854 passed`｜`audit 19 PASS / 2 WARN / 0 FAIL`
- **控制台地址**：`http://127.0.0.1:18888/`（只监听本机）
- **Obsidian 真身**：`F:\Obsidian仓库`｜收件箱目录名 `00-收件箱`

<!-- Q268-FACTS
items=4210
selfcheck=316
pytest=854
daemon_port=18735
console_port=18888
-->

