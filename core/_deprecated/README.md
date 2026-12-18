# core/_deprecated — 零调用但保留回滚价值的旧实现

> 建立于 2026-12-18（R245 批次 7）。R242 审计出 14 个公开函数全项目零调用
> （AST 解析调用形态 `name(`，含 tests，均 0）；R243 拍板「别删回滚手柄」。
> **这里只收「整模块已死」的代码**；分散在活跃模块里的 13 个函数原位标注，不搬家——
> 拆走会破坏模块结构，标注已足够让下一个人不误用。

## 已迁入本目录

| 文件 | 原位置 | 原用途 | 现真相源 | 核验 |
|---|---|---|---|---|
| `factcheck.py`（305 行） | `core/factcheck.py` | 旧事实核查入口 `check_summary()` + 7 个配套 helper（`split_claims`/`retrieve`/`_call`/`_render`/`FactReport`/`ClaimVerdict`/`PROMPT`） | `scripts/faithfulness_check.py`（R220 分级 + p4-2026-12-18 规则） | AST 零调用；全项目零 `import factcheck`；tests 零引用；2026-12-18 18:02 移入 |

**回滚**：`git checkout -- core/factcheck.py`（文件在本仓库 HEAD 里，未 commit 也能取回）；
或 `cp core/_deprecated/factcheck.py core/factcheck.py`。迁移前后文件字节完全一致（12921B）。

## 原位标注（不搬家，13 个）

| 模块 | 函数 | 性质 | 真相源 |
|---|---|---|---|
| `core/store.py` | `count_events` / `events_by_kind` | 守卫在管、功能是死的 | G7/G8 用 SQL 直查 `events` 表 |
| `core/gone.py` | `gone_uids` | gone 标记侧空转 | `gone.restore_on_reseen` / `restore_from_sync_payload`（R244 恢复侧） |
| `core/review_tiers.py` | `tier_summary` | 分档统计另算一套 | `scripts/upload_review_queue.py`（**同判据副本**，别改一边漏一边） |
| `core/title_anchor.py` | `title_name_conflicts` | 旧实现残留 | `title_conflicts()`（Q31/Q32 守的是后者） |
| `core/game_filter.py` | `is_game_primary` | 游戏门旧实现 | `core/decision_policy.py` + `game_filter.in_game_scope()` |
| `core/entry_format.py` | `is_low_readability` | 可读性旧口径 | 现证据口径 `core/forms.py::speech_evidence_chars` |
| `core/image_link.py` | `expiry_label` | 过期图旧文案 | `is_stale()` / `build_kb` 现行渲染 |
| `core/loop_fold.py` | `fold_report` | 折叠报告旧入口 | `fold_loops()` |
| `core/md_report.py` | `list_section` | 报表段落旧助手 | 现行 `clean_title` / `escape_cell` |
| `core/offline.py` | `is_offline` | 离线判定旧入口 | `apply_offline()` |
| `core/transcript_clean.py` | `normalize_for_term` | 术语归一旧入口 | `fix_terms()` |
| `core/wakeup.py` | `sleep_with_watch` | 唤醒等待旧入口 | `should_sync_now()` |

标注形式：函数定义上方一行 `# DEPRECATED (R245)：零调用，见 core/_deprecated/README.md；真相源=...`
——只加注释，不改签名、不改行为、不改默认值。

## 铁律

1. **这里是终点不是中转**：往里放东西前必须 AST grep 全项目调用点（含 tests），
   纯 `grep name` 不够——定义自身/字符串/注释都会命中，必须解析 `ast.Call`。
2. **整模块才搬家**：单个函数分散在活跃模块里只标注，不拆模块。
3. **搬走不等于删除**：本目录内容随时可搬回；真要删除须单独拍板 + 备份。
4. **真相源写清楚**：每条必须指向现在真正生效的入口，否则下一个人不知道该改哪。
