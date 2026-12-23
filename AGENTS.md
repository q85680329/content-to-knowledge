# AGENTS.md — 抖音知识库工作规范

> 给 AI 助手（WorkBuddy / Claude 等）看的项目入口。人用请读 `README.md`。

## 项目定位

把抖音 / B站 / 微信公众号收藏与 WPS 工作资料，经采集、转录、摘要、质检、分流，编译成可检索的本地知识库与 Obsidian vault。**生产库 `config/state/catalog.sqlite3` 是当前判定与状态的唯一真相源**；`douyin-kb/*.md` 是可读正文档案，`ima-export/` 是分卷产物，`F:\Obsidian仓库\10-知识库\` 是镜像（不是数据源）。

## 三层分工（对应文章的 raw → wiki → index/log）

| 层 | 本项目位置 | 谁写 | 能不能手改 |
|---|---|---|---|
| 输入 / raw | `00-收件箱/`（vault）、`inputs/`、各采集脚本 | 用户 / 采集侧 | 可以，用户自有区 |
| 生产库 | `config/state/catalog.sqlite3` + `ledger.sqlite3` | 流水线 | 只走人工裁定入口；改判定口径须升 `POLICY_VERSION` |
| 编译 / wiki | `F:\Obsidian仓库\10-知识库\`（根由 `config.json -> inputs.vault` 唯一决定） | `scripts/build_obsidian.py` | `<!-- AUTO -->` 区与 frontmatter 不可手改；只可写每篇「我的笔记」区 |
| 索引 / 日志 | `10-知识库/00-导航/首页.md`、`概念索引.md`、`导入总日志.md`、领域 MOC、综合页 | 生成器 | 不手改，改生成器；协议见 `99-规则/索引与日志协议.md` |

## 开工读序（先读后改）

1. `docs/未闭环与计划总表.md` — 未闭环事项与已拍板决策的**权威清单**。
2. `docs/审查禁错清单.md` — 已踩过的口径陷阱、撤回过的误判、有意保留的旧分支；审计先跑 `scripts/audit_guardrails.py`。
3. `docs/RUNBOOK.md` — 故障处置、三条红线、禁止操作、自检基线戳。
4. `config/config.json` — `inputs.vault` 唯一来源；`config/state/` 存生产库与快照。
5. vault 侧：`99-规则/` 五份口径规则 + `99-规则/索引与日志协议.md`（AI 查询协议）。

## 底层规则（每轮必守）

- **公开资料借鉴、不编造**：给出方案、实现思路、代码示例时，可参考公开开源项目、成熟商业项目、公开文档与网络资料，合理借鉴、复刻适合当前需求的方案；借鉴时优先参考公开可验证的资料，不编造不存在的项目、功能或数据。借鉴内容必须与本项目的既有体系联动，明确落到哪个目录、脚本、口径或守卫。
- **每轮必答两项**：无论当轮话题是什么，回答末尾都要给出「下一步计划」与「未闭环任务」（以 `docs/未闭环与计划总表.md` 为唯一权威清单，不臆造新状态）。
- **后期只读评审口径**：按「风险等级 / 位置 / 问题 / 后果 / 建议」分类【阻断 bug】【隐性条件 bug】【规范优化】，标注假阳性；不擅改业务逻辑、不越权改生产库判定。

## 标准改法

1. **读口径**：先查 `docs/审查禁错清单.md` 与相关 `core/` 单源函数，禁止另写第二套阈值/状态词/口径。
2. **改生成器**：结构变化改 `scripts/` 或 `core/`，不改 vault 镜像文件；新写 vault 的脚本根目录只能取 `config.json -> inputs.vault`，禁止 `ROOT / "10-知识库"`。
3. **编译**：按序 `build_briefing --all` → `build_kb --export` → `topic_grow overview` → `build_obsidian.py`；后者的首页/MOC/索引随重建自动更新，日志由 `runs` 表自动生成。
4. **三方对账**：库内现状 vs 现码重算 vs 卷/产出实物，逐条比对数必须一致。报数只用生产库 SQL 或「备份快照 + 现码重算」，不用沙盒脚本算绝对值。
5. **验收**：`pytest tests/ -q`、`selfcheck.py --force`、`audit_guardrails.py`；改守卫数量或基线后同步 `docs/RUNBOOK.md` / `docs/USER-GUIDE.md` 的 Q268-FACTS 核对戳。

## 写权与不可逆操作

- `ima.auto_deliver=False`（默认关）。投递 ima 需用户先确认，且 `--confirm-upload`；ima 无删除接口，误投只能改名。
- 删、覆盖、批量改写、投递、推送、启停服务前，先说明影响范围与回滚方式，收到明确确认再执行。
- WAL 库备份只用 `core.store.backup_database` + `scripts/backup_guard.py`；schema 改动须 `SCHEMA_VERSION+1` 并登记 `VERSIONED_MIGRATIONS`。
- 无明确指令不提交、不推送、不建分支；提交信息不带 AI 标识。

## 查询协议

见 `F:\Obsidian仓库\10-知识库\99-规则\索引与日志协议.md`（index/log 映射与问答读序）。
