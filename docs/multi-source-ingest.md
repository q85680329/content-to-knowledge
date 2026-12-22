# 多平台来源导入实操手册（2026-12-14）

把**书签、公众号、小红书、WPS 办公文件、网页、随手文字、图片截图**统一导进本地知识库。
所有来源都复用同一条落库链（`ingest_generic.ingest_doc` → `store.upsert_item`），
不碰抖音采集、不碰 ima 投递（投递事件仍为 0）。

## 一、三步通用流程

1. **准备素材**：按下面「二、各平台怎么取素材」把内容放到本机。
2. **写清单**：复制 `config/manifest.example.json`，改成你的文件路径，保存成一个 `.json`（UTF-8）。
3. **先 dry-run 再真跑**：

```bat
REM 只预览，不写任何文件/数据库——先核对条数、标题、字数
.venv\Scripts\python.exe scripts/ingest_sources.py 我的清单.json --dry-run

REM 确认无误后真正入库
.venv\Scripts\python.exe scripts/ingest_sources.py 我的清单.json
```

导入后由**现有守护**自动摘要 → 忠实度抽检 → 进卷，不用额外操作。
同一来源重复导入会**自动跳过**（不会覆盖已有摘要/纠错）；导入即 `keep_status=keep`，不再跑抖音价值过滤。

## 二、各平台怎么取素材

| 来源 kind | 怎么拿到文件 | 导入形式 |
|---|---|---|
| `bookmark` | Chrome/Edge：书签管理器 → 右上角「···」→ 导出书签；Firefox：书签 → 管理书签 → 导入和备份 → 导出书签 | `.html`，整份自动拆成多条，文件夹名作分类 |
| `wechat` | 公众号文章在浏览器打开 → 另存为「网页，仅 HTML」；或用导出工具生成的 `.md` | `.html`（只取正文 `js_content`）/ `.md` |
| `xhs` | 小红书笔记用导出工具（如 RedLink、xhs-extractor 等开源项目）导出成 Markdown | `.md` / `.txt` |
| `wps` | WPS 云盘本地同步目录，或任意本地办公文件夹 | 单个文件，或整个目录（递归，自动跳过占位文件） |
| `web` | 任意公开网页链接 | 直接给 URL |
| `note` | 随手记的文字，直接写进清单 | `text` 字段，不用文件 |
| `image` | 截图 / 拍照图片 | `.png/.jpg/.jpeg`，RapidOCR 自动提字 |
| `obsidian` | Obsidian 库里的手写笔记（见下「四、Obsidian 收件箱」） | `.md/.txt`，递归整个目录；frontmatter 带稳定 id |
| `report` | 公司数据报表 | `.xlsx/.xls/.csv`，表格转 Markdown 表格（见「五、数据报表」） |

**WPS 支持格式**：docx / xlsx / xls / pptx / pdf / html / ofd / doc / png / jpg / jpeg / zip / csv / rtf。
`.wpsonline`/`.khi`/`.ini` 是云端占位文件（本地无正文），自动跳过。

**两个必须说清的限制**：
- **公众号/小红书不在线抓取**。公众号正文抓取要应对反爬与页面改版；小红书在线抓取需要扫码登录 Cookie。本项目选择**只接你已导出的本地文件**，稳定、无封号风险，也不代存你的登录凭据。要批量导出可参考上表列的开源工具。
- **书签默认只存标题+URL**（快、零网络）。若要连正文一起抓，在清单那条加 `"fetch_bookmarks": true`，会逐条抓网页，慢但内容全；抓不到的书签会单独报失败，不影响其余。

## 三、清单格式（manifest.json）

UTF-8 的 JSON 数组，每条至少 `kind`，多数还要 `target`：

```json
[
  {"kind": "bookmark", "target": "D:/导出/书签.html"},
  {"kind": "bookmark", "target": "D:/导出/书签2.html", "fetch_bookmarks": true},
  {"kind": "wechat",   "target": "D:/导出/文章.html"},
  {"kind": "wechat",   "target": "D:/导出/另一篇.md"},
  {"kind": "xhs",      "target": "D:/导出/小红书笔记.md"},
  {"kind": "wps",      "target": "D:/WPS云盘/资料"},
  {"kind": "wps",      "target": "D:/WPS云盘/手册.pdf"},
  {"kind": "web",      "target": "https://example.com/article"},
  {"kind": "note",     "text": "今天看到的一个知识点……", "bucket": "随手记"},
  {"kind": "image",    "target": "D:/截图/图1.png"}
]
```

可选字段（每条都支持）：
- `title` / `author` / `bucket`：覆盖自动识别的标题、作者、分类；
- `url`：给公众号/小红书导出文件补一个原始链接（用于溯源）。

命令行参数：
- `--min-chars N`：正文最少字数，默认 30（比抖音低，导出材料常较短）；低于此值判为抓取失败，单独报出。
- `--dry-run`：只预览不写。
- `--db` / `--note-dir`：数据库与笔记目录（调试用，正常不用给）。

## 四、常见问题

**Q：导入后多久能看到？**
A：正文与笔记当场写入；摘要/进卷由守护按既有节奏处理，可在控制台「进度」页看。

**Q：重复运行会不会产生重复条目？**
A：不会。`uid = 平台:hash(来源)`，同一来源重复导入自动跳过。

**Q：会不会进 ima？**
A：不会。本工具只写本地 catalog/笔记，ima 投递维持暂停（既定规矩）。

**Q：一个文件解析失败了会怎样？**
A：逐条隔离，最后汇总里列失败明细；其余条目照常入库。

**Q：media_kind 是什么？为什么都是 article？**
A：本项目对 media_kind 的消费全是 `==image`/`==video` 二分，新值容易被 OCR/关键帧队列误拾取。用户主动导入的材料自带正文、不需要再走那些队列，所以统一 `article`，并由自检 Q188 守卫锁定。

## 五、技术边界（给维护者）

- 适配器代码：`scripts/source_adapters.py`（8 类来源 → `SourceDoc`，纯解析不写库）。
- 统一入口：`scripts/ingest_sources.py`（清单 → 逐条适配器 → 落库，错误隔离）。
- 落库共用：`scripts/ingest_generic.py` 的 `_persist()`，所有来源同一条写库链（Q184/Q188）。
- WPS 解析复用 `scripts/ingest_wps.py` 已有的 14 种 `PARSERS`，不重复造。
- 守卫：Q184（单一写库入口）、Q188（来源归一 + media_kind 值域）；回归测试 `tests/test_source_adapters.py`（12 项）。

---

## 四、Obsidian 收件箱（R193）

把 Obsidian 当成**输入端**：你在库里 `00-收件箱/` 手写/剪藏的笔记，写完后跑一次导入即进本地知识库。

1. 在 vault（`F:\Obsidian仓库\00-收件箱`，R200 定版；旧 `F:\本地仓库\00-输入\Obsidian收件箱` 仍兼容，可用 `--target` 指到任意目录）放 `.md`：
   ```markdown
   ---
   id: 2026-12-14-ppt-template        # 可选但强烈建议：稳定 id，改正文不产生重复条目
   title: 数据多 PPT 怎么排版
   bucket: 办公与演示                  # 可选：落到哪个分类
   tags: PPT, 版式                     # 可选：逗号分隔，供主题标注参考
   source: https://mp.weixin.qq.com/s/xxx  # 可选：溯源链接
   ---
   正文……
   ```
2. 写清单（目录会自动递归，空正文/隐藏文件自动跳过）：
   ```json
   [{"kind":"obsidian","target":"F:/Obsidian仓库/00-收件箱"}]
   ```
3. `python scripts/ingest_sources.py 清单.json --dry-run` 预览 → 去掉 `--dry-run` 正式入库。

**幂等**：`id` 不变 → uid 不变，重复导入跳过（沿用 note 语义，不覆盖已有摘要）。改了正文想强制更新，给该笔记换一个新的 `id`。笔记落 `platform=obsidian`，与公众号/微信收藏互相隔离。

## 五、手机速记（R194）

控制台新增「速记」页签：手机同一 WiFi 打开 `http://<电脑IP>:18888`（或云端页面），写一句话点「存入知识库」即刻落库。

- 写接口 `POST /api/quicknote`，带 `X-Console-Token` 鉴权，内容 4 字～2 万字；
- `client_id` 相同则幂等不重复（前端用 token+正文前 200 字生成）；
- 落 `platform=note`、`bucket=随手记`（页面可改），摘要由守护自动处理；
- 纯本地、不联网、不碰四态/ima。外网录入走云端页面（若已发布）。

## 六、公司数据报表（R195）

公司报表（xlsx/xls/csv）是结构化数据，单独用 `report` kind：

```json
[{"kind":"report","target":"F:/本地仓库/公司报表/2026"}]
```

- 递归目录，表格已转成 Markdown 表格保留表头与数据；
- 落 `platform=report` 独立命名空间，不进收藏流、不进 ima；
- 只解析本地文件、不联网；建议单独 bucket（如「公司报表」）与兴趣收藏隔离。

**敏感数据**：公司数据全程留在本机，`ima.auto_deliver=false` 保持关闭；导入链不写 ima（Q193/Q194/Q195 守卫锁定）。

## 七、一键收网（R196）

晚上开机后跑一次，自动发现并入库所有新输入：

```
python scripts/collect_inputs.py          # dry-run 预览（默认）
python scripts/collect_inputs.py --apply  # 正式入库
```

扫描根与目录名全部来自 `config/config.json` 的 `inputs` 段（R200）。默认两个根：

| 输入根 | input_dir | 发现内容 |
|---|---|---|
| `F:\本地仓库` | `00-输入` | 含 `data.json` 的微信收藏/Moect 导出；Obsidian收件箱、报表、图片、WPS文档、网页链接（*.txt，每行一个 URL） |
| `F:\Obsidian仓库` | `.`（vault 根） | `00-收件箱` 的 `.md`、`报表` / `图片` / `WPS文档` / `网页链接` |

`--repo-root` 传单个根可覆盖配置（测试/临时扫描用）；目录名改配置即生效，代码只在配置损坏时回退内置默认。

**安全**：只读扫描，绝不移动/删除个人文件；幂等（已入库 uid 自动跳过）；Q196/Q200 守卫锁定。

## 八、微信收藏的替代链路（不想再手动 Moect 时）

开源生态参考（2026-12 调研）：

- **wechat-favlink-exporter**（BigheadXL）：Windows 微信客户端 UI 自动化批量「复制链接」，不解密、不碰 Cookie，约 6-8 秒/条，适合挂机跑存量。导出的链接 txt 丢进 `00-输入/网页链接/`，一键收网自动补正文入库。
- **wechat2md**（shiyan521）：剪贴板监听，复制链接即转 Markdown，零依赖全本地。
- **weflow-cli**（zhuobichen）：直读本地 favorite.db（需重新登录提取密钥，属解密级方案，此前已排除，仅记录）。

**推荐日常主链路（不需要微信侧工具）**：手机任意 App → 分享 → 微信收藏（离线排队，微信服务器中转）→ 偶尔挂机跑 favlink-exporter 或 Moect 导出 → 一键收网。手写笔记走 Obsidian 手机端 → 坚果云/Nutstore Sync 同步到 `F:\Obsidian仓库\00-收件箱\` → 一键收网（iOS 快捷指令定版见 §十）。

## 九、待补队列自动重试（R197）

导入时补抓失败的公众号条目会进 `body_retry_queue` 表（独立于 R30 的 enrich_queue 富化队列），守护每轮自动重试一小批（`--limit 30`）：

- **重试策略**：直抓公开页失败 → jina 只读代理（`r.jina.ai/<url>`）兜底；都失败则按 2ⁿ 小时指数退避（上限 72h），连败 8 次降级 `dead` 等人工
- **覆盖阈值**：与 R192 相同——新正文 +100 字且 ≥1.5 倍才写，原文永不丢
- **安全**：只允许 `mp.weixin.qq.com` 链接（jina 同白名单）；不带登录态；不碰四态/ima/topic

## 十、iOS「存知识库」快捷指令定版（R200）

**前提**：iPhone 装坚果云 App 并登录；电脑装坚果云客户端，只同步 `F:\Obsidian仓库\00-收件箱`（不要把 `10-知识库` 镜像区一起同步，避免双向冲突）。Obsidian 手机端装官方 Nutstore Sync 插件指向同一收件箱目录。

**快捷指令步骤**（iOS「快捷指令」App 新建，命名「存知识库」）：

1. 接收输入：分享表单勾选「文本」「URL」「链接」；输入传「快捷指令输入」。
2. 生成 id：格式化日期 `yyyyMMdd-HHmm` + 随机 6 位小写字母数字，例 `20261215-1143-a1b2c3`（稳定幂等：同一 id 重复写入只入库一次）。
3. 拼正文：若输入是 URL → **只存链接**（正文交给电脑端收网时抓，见 §十.1）；
   若是文本 → 原文。
4. 拼 Markdown（frontmatter 字段只用 `id/title/source/bucket/tags`，其余字段解析器会忽略）：

   ```markdown
   ---
   id: <第2步生成的 id>
   title: <分享标题或正文前 30 字>
   source: <原链接，无链接则留空>
   bucket: 待归类
   tags: 手机速记
   ---
   <正文>
   ```

5. 存储文件：坚果云「知识库收件箱 / <id>.md」；编码 UTF-8。
6. 通知：「已存入知识库收件箱」。

**闭环**：手机分享 → 10 秒入收件箱 → 坚果云同步到 `F:\Obsidian仓库\00-收件箱` → 一键收网（或夜间维护自动）→ 本地库。安卓对应：坚果云 App + FolderSync 上传同一路径。

**注意**：`id` 决定幂等，换 id 才会重新入库；旧正文不会被覆盖（保护已有摘要）。

**实操指引（2026-12-20 补）**：本节是「定版设计」，**照着做的分步手册**在
`docs/手机端入库指引.md`。**当前推荐路径是 §★「百度网盘 App 内投」**：手机在
App 内直接把链接/文字/截图写进「我的 → 同步空间」的三个子目录，电脑端
`F:\BaiduSyncdisk` 同步下来即收网——这是截图/文字通道唯一走得通的路。

> ✅ **公众号专用通道已闭环（2026-12-20 晚）**：不走网盘，走开源 **WeChat Obsync**
> （小程序「Obsidian同步助手」→ 云端临时缓冲 → 电脑 Obsidian 插件拉取）。插件设置
> 「同步文件夹」= `00-收件箱`，token 已绑定并写入
> `F:\Obsidian仓库\.obsidian\plugins\wechat-obsync\data.json`（脚本
> `scripts/finish_obsync_binding.py`，已修复 Windows GBK 解码崩溃）。
> 实测：用户投的《没想到WorkBuddy+剪映还能自动剪辑视频了》自动落 `00-收件箱`，
> 正文 + 11 张配图齐全，云端队列清空。完整步骤见
> `docs/WeChat-Obsync落地步骤-20261220.md`。**公众号首选此路；截图仍走百度网盘 App。**

> ⚠️ **快捷指令路径已在 2026-12-20 查实为架构死路**（详见手册 §五开头）：iOS
> 快捷指令的「分享」走系统分享扩展，文件落到百度网盘「我的网盘/我的资源」，
> 与收网监控的「同步空间」是两个不互通的区域 → 传了也收不到。载荷与签名产物
> （`scripts/make_ios_shortcut.py` → `output/shortcut/存知识库.signed.shortcut`）
> 保留作历史记录，**不要再照它操作**。

手册另含 ①**三家网盘怎么接**（§六：坚果云 / 百度网盘「同步空间」/ 夸克「同步盘」+ PC 端
「自动同步文件夹」）、②Android 三条路（§七）、③**云端三个文件夹 ↔ 电脑本地目录**映射表（§二）：
`知识库收件箱 → F:\Obsidian仓库\00-收件箱`、`知识库链接 → F:\Obsidian仓库\网页链接`、
`知识库图片 → F:\Obsidian仓库\图片`（本地三个目录已建；另：`F:\BaiduSyncdisk`
百度网盘同步空间根目录已加成第三个输入根，收网实测能发现）。

> 关键差异（选云盘前先看）：**只有坚果云有 WebDAV，iOS 快捷指令的「存储文件」才能
> 一步写进网盘**；百度/夸克没有 WebDAV，要么把「存储文件」换成「分享」动作（多两步），
> 要么干脆用网盘 App 自带的同步空间/同步盘在手机上直接丢文件（10 秒回传电脑，更省事）。
> 无论哪家，**云端那层的目录名必须正好是 `00-收件箱`/`网页链接`/`图片`**，否则收网扫不到。

> 快捷指令第 3 步的**两个分支**：URL → 存 `知识库链接/<id>.txt`（一行一个 URL，
> 收网抓正文）；文本 → 存 `知识库收件箱/<id>.md`（frontmatter 只用
> id/title/source/bucket/tags 五字段）。**不要**用「获取 URL 内容」（会拖 4MB base64）。
> WebDAV 写不进去时的备选：用「分享」动作 → 目标选「坚果云」。

### 十.1 R274 补：第 3 步「获取 URL 内容」对公众号文章**实测可用**（2026-12-20）

原方案第 3 步写「若输入是 URL → 用『获取 URL 内容』取正文」，但此前**没验证过**它对
微信公众号文章是否成立。R274 实测结论：**现在成立了**，且新增了专门通道。

**为什么此前不行**（通用通道两个硬伤，实测）：
1. **体积上限**：公众号页把图片以 base64 内联，单页常 4~5MB → 通用抓取器
   `MAX_BYTES`（2MB）直接拒：`ValueError: 网页超过 1MB/2MB`。
2. **容器不认**：公众号正文固定在 `id="js_content"` 容器里，通用
   article/main 选择器抓不到（`source_adapters` 注释早已写明）。

**R274 的修法**：新增 `scripts/fetch_wechat_article.py` ——
下载 → 剥掉 base64 内联图片 → 用项目**既有**的 `_Wechat正文Extractor`
（只取 `#js_content`、跳过 script/style/推荐区）取正文。
`source_adapters.doc_from_url` 对 `mp.weixin.qq.com` 改走这条通道。

**实测数据**：一个 4,172,028 字节的公众号页 → 剥 base64 后 4,016,558 字节 →
正文 **3,511 字**（库内同一条 3,664 字，量级一致），标题从
`<h1 class="rich_media_title " id="activity-name">` 正确抽出。

**两种失败要分清**（脚本会明确区分，不含糊）：
- **被微信拦**（验证页）：HTML 含「环境异常」「请在微信客户端打开」等字样；
- **文章本身失效**：返回 17,692 字节的**空白壳页**——既无正文容器也无验证字样。
  ⚠️ 这不是被拦，是文章已删/已违规。快捷指令取不到正文时应**只存链接**，
  由收网阶段再判。

**给快捷指令的实操建议**（R274 修正）：
- **第 3 步不要在手机上抓正文**，只存链接 → 抓取交给电脑端收网。
  理由（实测）：iOS 快捷指令的「获取 URL 内容」**确实能拿到正文**
  （公众号页的 HTML 里正文本来就在，不依赖 JS 渲染——实测
  `js_content=True`、正文关键词命中），**但它会把页面里 base64 内联的
  图片一起塞进文件**（同一页 4.17MB）→ 坚果云同步极慢、收件箱一堆
  巨型文本。**同型做法见开源项目 `Share to Save`：手机只投 URL，
  抓取放桌面端。**
- 链接存进 `网页链接/links.txt`（一行一个）或笔记的 `source:` 字段；
  收网阶段会再抓一次（`web` 通道已接专用抓取，实测 5/6 成功）。
- 唯一的失败是**文章本身已删/违规**（空白壳页）→ 那时手机端抓也没用，
  只能靠截图或复制正文。
- `id` 仍按第 2 步生成，保证幂等。

**命令行等价物**（调试用）：
```bash
python scripts/fetch_wechat_article.py "<公众号链接>"          # 打印正文
python scripts/fetch_wechat_article.py "<公众号链接>" --json   # 结构化
```
- **手动跑**：`python scripts/enrich_retry.py`（dry-run 预览）/ `--apply --seed --limit 30`
- 守护已挂载（`pipeline_daemon.py` 两处收工分支）；守护重启后生效，期间可手动跑
