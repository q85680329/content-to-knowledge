# content-to-knowledge

把你散在各个平台里的收藏（抖音、B 站、公众号、WPS 云盘），批量抓下来、转录成文字、整理成一套本地可搜索的 Markdown 知识库。

全程跑在本地，不上传云端。产出的 `*.md` 可以直接用 Obsidian、VS Code 或任何 Markdown 编辑器打开。

目前**抖音收藏一条链路已完整验证**（下载 → 转录 → 质检 → 摘要 → 分卷）。数据层从第一天起就是平台无关的（`uid = <platform>:<id>`），B 站、公众号、WPS 复用同一套编目、质检、摘要与分卷逻辑，号段按「十位=平台、个位=领域」预留（`1x` 抖音 / `2x` B 站 / `6x` 公众号 / `8x` WPS），接入时不需要改动既有结构。


---

## 它做什么

```
抖音收藏列表  →  逐条下载  →  Whisper 转录  →  质检 / 摘要  →  Markdown 笔记 + 分主题长卷
```

每条收藏生成一个 `.md`：标题、作者、标签、原链接、口播全文、要点摘要。

## 环境要求

| 项 | 必需 | 说明 |
|---|---|---|
| Windows 10 / 11 | ✓ | 目前只在 Windows 验证 |
| **Python 3.11** | ✓ | **不要用 3.12 / 3.13**（numpy 2.4 / ctranslate2 4.9 装不上） |
| ffmpeg | ✓ | `winget install Gyan.FFmpeg` |
| Git | ✓ | |
| NVIDIA 显卡 | 可选 | 有则转录约 82x 实时，无则约 10x |
| [ollama](https://ollama.com) | 可选 | 要本地大模型写摘要才需要，建议 8GB 显存 |
| 抖音 App | ✓ | 扫码登录用 |

磁盘：按 1000 条收藏预留 20GB。

## 快速开始

本项目由两个仓库组成，缺一不可。第二个（采集器）**必须**放在主项目内部，且目录名固定。

```bat
:: 1. 主项目
git clone https://github.com/q85680329/content-to-knowledge.git
cd content-to-knowledge

:: 2. 采集器（开源项目，负责登录与抓列表）
git clone https://gitee.com/tars123/douyin-favorites-to-knowledge.git douyin-favorites-to-knowledge

:: 3. 一键装环境（自动，中途只问一次显卡）
setup.cmd

:: 4. 首次配置 + 扫码（问转录方式，然后扫码）
douyin.cmd setup --knowledge-dir "%CD%\douyin-kb"
```

装完验证：

```bat
knowledge.cmd status
python scripts\check_toolchain.py
```

只检查环境、不装任何东西：

```bat
setup.cmd --check
```

## 两处会停下来等你

**① 显卡选择（`setup.cmd` 内）**

```
Do you have an NVIDIA graphics card?
  Y = 装 CUDA 运行时，转录约 82x 实时
  N = 纯 CPU，int8，约 10x 实时
```

选错不影响正确性，补装即可：`python -m pip install -r requirements-gpu.txt`。

**② 转录方案 + 扫码（`douyin.cmd setup` 内）**

```
1. SiliconFlow 云端（需 API key）
2. 百炼 URL-ASR（需 key，抖音源常失败）
3. 本地 Whisper（免费离线，推荐）
4. 暂不转录
```

选完自动弹出抖音登录页，**用手机扫码**。登录态保存在 `profile/`，只在本机有效。

> ⚠️ **不要分享 `profile/` 目录**，它等同于你的抖音账号凭证。

## 日常使用

```bat
knowledge.cmd sync --max-items 300     :: 拉取并转录（首次会下载模型约 3GB）
douyin.cmd sync                        :: 只要标题和链接，不转录（最快）
knowledge.cmd status                   :: 查看进度
douyin.cmd login                       :: 登录过期时重新扫码
```

首次建议 `--max-items 30` 试跑，确认链路通了再全量。

同步返回 `status` 的含义：

| status | 含义 | 要处理吗 |
|---|---|---|
| `committed` | 有新增并已入库 | 否 |
| `no_changes` | 没有新候选 | 否 |
| `metadata_updated` | 只有昵称等元数据变化，已自动改写 | 否 |
| `drift_skipped` | 有条目内容变动被跳过，其余已入库 | 是，跑 `knowledge.cmd drift list` |

## 产出结构

```
douyin-kb/                      每条收藏一个 .md（真相源）
config/state/catalog.sqlite3    编目与质检状态（可重建的派生索引）
media/                          视频与图片缓存
output/                         按主题合并的长卷（适合通读）
```

`catalog.sqlite3` 删了不会丢数据，`knowledge.cmd rebuild` 会从 `douyin-kb/` 重建。

## 换机器

必须带走：`config/state/catalog.sqlite3`、`config/config.json`、`douyin-kb/`。

不用带（可重建）：`media/`、`models/`、`profile/`、`.venv/`。

新机器重新 `setup.cmd` + `douyin.cmd login` 扫码即可。

## 详细文档

- [`docs/USER-GUIDE.md`](docs/USER-GUIDE.md) —— 完整中文手册：准备清单、每步预期输出、常见错误排查

## 说明

- 工具走已登录浏览器的正常页面，默认 2 秒/条随机延迟。但**任何自动化都有账号风险**，建议一天不超过一次。
- 仅用于同步**你自己账号**的收藏，请遵守抖音服务条款。
- 采集器 [douyin-favorites-to-knowledge](https://gitee.com/tars123/douyin-favorites-to-knowledge) 版权归其作者，遵循原许可证。
