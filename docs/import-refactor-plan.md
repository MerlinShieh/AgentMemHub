# 采集层重构计划：扫描 → 选择 → 导入 / 蒸馏

> 状态：**仅计划，未动任何代码**（2026-12-13）。
> 目标：把"自动全量采集"改成"用户自主扫描 + 勾选 + 选择处置（导入 / 蒸馏）"，
> 记忆读写检索、LLM wiki 两层、外部投喂、日志与通知**全部保持现状**。
> 本文所有结论都来自对现有代码与 DSH 0.2.2-rc.5 包内文档的实读，证据带 `文件:行号`。
>
> **与 4.0 slim 轨道的关系（2026-12-13 补，同日二次更新）**：slim 轨道做的是同一件事的**另一层**——
> 它先把"自动采集"停掉（`ingest.enabled: false` + 独立数据目录 `database_slim/` +
> `logs_slim/`），本文则设计"停掉之后怎么把历史会话**手选**进来"。两者不冲突：
> slim 负责**停采与隔离**，本文负责**按需导入**。
> **P4（物理删 `adapters/`）已于 2026-12-13 关闭**（用户决定）：采集链路**保留、只是默认关**，代码还在、随时能开。
> 因此本文 §P2「手动导入写采集库」的**前提仍然成立** —— 采集库仍是活的写入目标，
> 这份计划**不需要重写**，其 §0 的锚约束与 DSH 会话格式实读结论继续有效。
> **若将来重启 P4**，先回来看这一节：那时"采集库"只剩历史存量，§P2 要重写。

---

## 0. 结论先行

1. **能原样保留的**：记忆读写与六路召回、生命周期（衰减/冲突/归档）、wiki 两层编译、
   投喂（外部素材 → MD → 页面层第二根）、日志三流、通知、配置、快照。
   它们对采集层的依赖是**"输入变少"，不是"链路断裂"**（逐条核实见 §2）。
2. **必须新建的**：① 扫描/清单层（现适配器清单能力不足）；② 选择与处置向导（面板 + CLI）；
   ③ 导出/转换器（现在**完全没有**"写出某 Agent 原生会话格式"的能力）。
3. **最大未知（必须先验证）**："转成当前 Agent（DSH）可导入的格式"目前**没有可行实现路径**——
   DSH 侧没有导入 API，v4 会话文件有严格结构准入 + 插件投影注册 + 请求头依赖（§5）。
   建议一期只承诺**中立格式导出**，"生成 DSH 会话"降级为实验项。
4. **最大不可逆风险**：wiki 的锚是 `(source, conversation_id)`。**改锚 = 227 页 L1 + 300 页 L2
   只能全量重编**（上次全量 L2 ≈ ¥6.57，L1+L2 增量 ≈ ¥26），且产物目录与两级 manifest 全部作废。
   → 本计划**不动锚**：导入仍然写采集库，蒸馏仍然走 `distill → L1 → L2`。
5. **建议路线**：P0 可行性验证 + 拍板 → P1 只读扫描 → P2 手动导入（写采集库）→
   P3 蒸馏入口 → P4 导出/转换 → P5 收尾（停采入口处置、文档、守卫）。

---

## 1. 需求拆解

| 编号 | 需求 | 现状 | 判定 |
|---|---|---|---|
| R1 | 扫描本机各 Agent 会话历史，列出清单 | `ingest list`/`adapters`/`folders` 只能看**已入库**的；源端清单能力弱（§4 R-1） | **新建** |
| R2 | 用户勾选（单选/批量/按源/按时间/按项目） | 无 | **新建** |
| R3 | 处置①：导入（转成当前 Agent 可导入的格式） | 无任何反向写出能力（`export.py` 只出统一事件 JSONL/MD） | **新建 + 高风险** |
| R4 | 处置②：蒸馏成 MD 知识库文档 | 有现成链路（`distill --only` → L1 → L2），但没有"选一批 → 一份文档" | **复用 + 需拍板** |
| R5 | 记忆写入/读取/检索，由 Skills 约束 | 写入有 `save-memory`；**检索明确不在其职责内**（`SKILL.md:231`） | **扩展/新增 Skill** |
| R6 | wiki 两层（会话内 + 跨会话聚合） | 现状即如此 | **不动** |
| R7 | 外部数据投喂 | 现状即如此 | **不动** |
| R8 | 日志 / 通知等模块保留 | 保留，但采集链路**无专属事件**、通知类别不命中 | **补事件，不改架构** |

---

## 2. 现状核实：谁依赖采集层

| 模块 | 依赖点 | 停采/改手动后的表现 | 结论 |
|---|---|---|---|
| 记忆写入（`memory_save`） | 只写索引库 + `distilled_memories`；项目推断读**磁盘会话目录**（`session_origin.py:358-421`）与**会话日志文件**（`:227-322`） | **完全不受影响** | 保留 |
| 召回 | 只读索引库 `units`；会话限席只约束 message 层，memory/wiki 各自成席（`search.py:868-872`） | 记忆召回不退化；**证据面**（message 命中、页面池、会话蒸馏记忆）不再增长 | 保留 |
| 蒸馏 | `distill.list_conversations` 从采集库 `events` 分组（role 白名单、`is_system=0`、`memory_exclusions`），`LEFT JOIN conversations` 只取 title（`distill.py:1164-1193`） | **无采集库即无输入** → 导入必须写采集库 | 复用，绑采集库 |
| wiki L1 | 编译单位 `(source, conversation_id)`，读**索引库** `distilled_memories`，标题取 `units`（`scripts/wiki_compile.py:228-258`） | 不直读采集库，但 cid 唯一来源是 events | 保留，**锚不动** |
| wiki L2 | 读 L1 产物目录（`load_pages:179-244`） | 不受影响 | 保留 |
| 面板「统一会话」 | 数据源 = 采集库（`web/app.py:694/780/855/879/891`），聚合全基于 Store（`aggregates.py:53-202`） | 变成"已导入会话查看器"；导入不写采集库则整页失源 | 保留 + 加向导 |
| 记忆溯源 | 只读回查采集库补 `session_uid`/`title`/`has_conversation`（`app.py:1127-1140`、`1376-1381`） | `has_conversation` 恒 false，前端不给回跳（不会坏，但溯源退化） | 保留 |
| 索引投影 | `rag/ingest.run_ingest_multi` **整源扫描、无会话子集**（`rag/ingest.py:666-747`） | 手动导入若要进 message 层，需要新增子集入口 | **需扩展** |
| `conv_scores` / `score --sync-episodes` | 只统计非 memory 行（`rag_bridge.py:836-849`；`scoring.py:243-252`） | 停采即空表 → no-op（不影响记忆召回） | 保留（死数据） |
| health 体检 | 全在索引库（`health.py:27-104`） | **不会误报**；但"库里少了会话"无人发现 | 保留 + 补巡检 |
| 快照 | 索引库整库 + L1/L2 产物目录（`snapshot.py:88-106`），**不含采集库与投喂目录** | 导入的原始会话**不可回滚** | **需扩展范围** |
| 投喂 | 独立旁路（外部素材 → `materials.db` → `out_feed/`，`origin=external`） | 不受影响 | 保留 |
| 日志 | 采集只有 cli 一行 `ingest sources=… → N 会话`（`cli.py:164`）、单源失败 warning（`adapters/__init__.py:69-71`）、面板"提交任务：采集"（`app.py:1598`） | 无扫描/选择/处置事件 | **补事件** |
| 通知 | 触发点：蒸馏写入、wiki 触发器、离线批次、投喂三处；**采集零通知**；`should_push` 只有 memory / WIKI_CATEGORIES / 等级三路（`notify.py:276-280`） | 新"导入"类别不命中任何开关 | **复用现有类别，不新增键** |
| Skill | `save-memory`（源仓 `D:\work\Skills\Agent-skill-save-memory` → 副本 `~/.dsh/skills/save-memory/`）；`SKILL.md:98-101` 把 `sync` 描述为"采集+向量化写入" | 采集改手动后这句指向一个不再采集的命令 | **改文案 + 扩检索** |

---

## 3. 需求冲突（必须先拍板）

- **C1「导入」到底导入到哪里？** 三种语义差别巨大：
  (a) 写进采集库（= 现有 ingest 的手动版，保留面板/溯源/蒸馏/锚）；
  (b) 生成 DSH 会话文件，让 DSH 能**续聊**（用户原话语义）；
  (c) 导出中立文件（JSONL/MD），给别的 Agent 或工具读。
  → (b) 目前无实现路径（§5）；(a) 与 (b) 是否同时发生也要定。
- **C2「蒸馏成 MD 知识库文档」的产物形态**：现有链路是"一会话 → 多组 → 多页 L1"，
  再由 L2 跨会话归域。选 5 个会话会得到 **5 个 L1 页 + 脏域连带重编**（`wiki.py:920-957`），
  **不会**产出"一份合并文档"。若要"选一批 → 一份文档"，等于新增第三种产物，
  会撞上**产物层 origin 二值（native/external）+ 根序身份**（`wiki_pages.py:55-56/116-117`、
  `wiki_index.py:165-209`）：写 out_l2 会混进 native，新建第三根撞二值规则，走 feed 被标 external。
- **C3「只处理我选的那几条」vs 全库口径**：manifest/align/触发器都是全库口径；
  `wiki_pending` 硬删会重建 manifest，把同批未勾选的 added/changed **记成已编译**（`wiki_pending.py:16-24,255`）——
  "只处理选中的"会静默丢其余。缺 manifest 直接早退（`wiki.py:892-895`）。
- **C4 自动入口与"用户自主"的冲突**：`sync` **无条件先跑全源** `run_ingest`（`cli.py:363-364`），
  `--full` 整源重写；面板 `/api/admin/ingest`（`app.py:1587-1599`）、TUI `action_ingest`（`console.py:161-167`）
  都是全源入口。`docs/project-buckets.md` §6.1 已写"本地会话采集不再作为主线"，但代码里自动入口仍在。
- **C5 绕过 `run_ingest` 的副作用**：不写 delta → `clean` 不清洗、`score --pending` 空转（`cli.py:382-387/1376-1379`）；
  已导入未变化者判 `unchanged` 静默跳过（`store.py:317-321`）；
  **有墓碑者永远跳过**（`store.py:300-307`）→ "重新导入我删过的会话"会**静默失败**。
- **C6 蒸馏输入契约绑采集库**：不写采集库 ⇒ 蒸馏、L1 增量、面板统计、记忆溯源同时断源。
- **C7 面板会话页定位**：改"导入向导"还是保留为"已导入会话查看器"？
  现有删除会**级联清索引 + 写墓碑**（`app.py:879-889`），不可逆。
- **C8 Skill 范围**：现有 Skill 只管写入，明确"检索不是本 skill 的职责"；
  用户要求 Skills 约束"写入读取检索" → 扩展还是新增（`recall-memory` / `import-memory`）？
- **C9 快照覆盖**：新产物（导入的会话、蒸馏 MD、新 DB/目录）必须同步进快照与 restore 的 `rmtree` 范围，
  否则 restore 后索引库与产物不一致（`snapshot.py:88-106/246-247`；`config.py:246-250`）。
- **C10「当前 Agent」的边界**：只支持 DSH，还是"任意 Agent 各写一个转换器"？
  后者等于长期维护 N 份格式写入器（每个都会随上游版本漂移）。

---

## 4. 功能风险（技术）

- **R-1 扫描清单能力不足（阻塞 R1/R2）**：`list_sessions` 契约**只有 `{id, updated_at}`**
  （`adapters/base.py:66-73`），无标题/创建时间/大小/消息数；标题只能靠 `load` 或库内 `conversations.title`。
  `trae` 无 `list_sessions` 且**忽略 `only_ids`** → 恒整源重扫（`trae.py:68-70`）；
  DSH 多文件可合并成一个会话、peek 失败回落目录名（`dsh.py:63/136-137/155-163`）；
  `qwen` 清单 id 与入库 id 可能不等 ⇒ 每轮都判"新增"；
  `trae` 三类数据共用 id 空间，同名即整会话覆盖（一.6）。
  → 扫描层必须定义**自己的清单契约**（建议 `scan()`：id/title/created/updated/项目/大小/事件数/来源路径/已导入/已蒸馏）。
- **R-2 幂等与重复**：`events.src_id` 注释称幂等锚但**无 UNIQUE**（`schema.sql:42`）→ seq 编号一变就产生重复行；
  `upsert_sessions` 整会话删后重插（`store.py:278-330`）；`session_uid` 只增不复用（`store.py:118-123`）。
- **R-3 产物层 origin 二值**：见 C2。
- **R-4 转换器风险**：见 §5。
- **R-5 触发/通知失触发点**：wiki 触发器只在 `run_distill` 尾部（`distill.py:1434-1440`）与 MCP 写入钩子调用；
  新写入入口若绕过 `on_memories_written()`（`distill.py:1417-1440`），**wiki 增量与 memory_write 通知同时失触发**。
  通知不得新增键、批量只推一条（`feed.md:828-832`）。
- **R-6 日志缺口**：需新增"扫描清单（源/发现数/已导入/跳过原因）""用户选择（导入 or 蒸馏）"
  "产物路径与格式/origin/失败原因"；`memory.log` 的 `path` 枚举（mcp/http/distill/cli）需扩"导入"；
  新事件必须登记 `docs/logging.md` §5。
- **R-7 配置**：example **无 ingest/adapters 段**；新键必须与"写进 example"同一步做
  （`check_config_keys.py:60-79` 只扫出现过的键，否则防线是空的）；yaml 只读一次需重启（`config.md:87-89`）；
  `logs.files.<名>` 不登记即回落全局。
- **R-8 面板长任务约束**：单槽（running→409、僵尸检测不可删、槽位等线程真退出，`app.py:1587-1599`、`tasks.py:186-205`）；
  取消只置旗标 + 阶段边界（`tasks.py:111/127-134`）；无检查点用 `_submit_no_cancel`（`app.py:492-505`）；
  必给 `timeout_s`；`_same_site_guard` 自动覆盖新 POST，但 `_wiki_out_guard` **只管 l1/l2**（`app.py:432-468`）；
  新视图必须在 `#app` 内并同步 `VIEW_IDS`（`tests/test_web_layout.py:28/64-127`）；
  副作用动作二次确认。
- **R-9 成本**：蒸馏与 wiki 是 LLM 成本大户；"导入即蒸馏"必须显式估价 + 二次确认；
  快照一份约 190 MB、keep 默认 5（`snapshot.py:20`、`config.py:183-185`）。
- **R-10 索引侧**：`rag/ingest` **无会话子集参数**；`rebuild=True` 会 `drop_vec_table` 掉**全部**向量表
  （连 MCP 记忆向量也删，`rag/ingest.py:391-404`），被删 units 的 `unit_values/unit_feedback/conv_scores` 成永久孤儿
  → **手动导入绝不能走 rebuild**。
- **R-11 停采后的死数据**：`conv_scores` 空表、`max_per_conversation`/`expand_turn`/`exclude_session` 空转
  （`search.py:456/701-708`）——不影响记忆召回，只影响证据面。
- **R-12 既有隐患（会被放大）**：双投影 hash 分叉（实测 114 条中 11 条）在**归档路径没有正文兜底**
  （`conflicts.py:555-595`）；`distill` 的 `only` 在 `limit` **之后**过滤（`distill.py:1284-1287`），同用会漏选。
- **R-13 文档漂移**：`docs/modules/ingest-adapters.md:34/130` 声称 `ingest --only`，**实际不存在**
  （`cli.py:1318-1322`；`--only` 只属于 distill）。
- **R-14 快照/回滚盲区**：采集库不在快照内 → 手动导入/删除原始会话**不可回滚**；会话变少会改 `out_l1` 体积与
  `manifest_l1.n_inputs`，触发器 dirty 判定随之变（`wiki_triggers.py:300-328/683-696`）。

---

## 5. 专项：「转成 DSH 可导入格式」可行性（已查证，结论偏保守）

**DSH 侧证据**（`<DSH 安装目录>\resources\app.asar\dsh\node_modules\@deepseek-ai\*`）：

- 落盘布局 `<root>/--<normalized-cwd>--/<encoded-id>/session.vN.jsonl.zstd`；**当前代为 v4**；
  运行时选数字最大的规范代；**"flat-file storage layout does not load"**；**"nothing deletes session files"**。
- 物理编码 = **多个独立 zstd 帧**：1 个只含 header 行的帧 + 每个 append 批次 1 帧；
  完整帧的校验/解压/结构失败**按损坏拒绝**；当前代扫描器先做**结构准入检查**——
  已退役的必需 PTC 标签、`request/header.header.system` 会**直接拒绝整个文件**，且不会当作损坏尾部截断。
- 会话层（`dsh-session`）：`session.append(type, data, opts)`；**surface 事件必须带 `surfaceOp`**；
  Assistant 消息必须**内嵌精确的紧凑 provider 流**且禁止 `sourceEventSeqs`；
  `developer/message` 的工具增删**必须引用一个更早的 `request/header`**；
  **插件自有消息投影必须已注册，否则 append 与 restore 都拒绝**；
  append/seed/restore **拒绝任何 `header.system`** 与"恰好为空的可选请求头字段"（`tools: []`、`adapterDefaults: {}`）；
  `system/message` 是 surface node 0，替换它有专门规则。
- 受支持的写路径只有持久化层的 `create(header)` + `append`（或 `Session.fromRestore()` + `prepare()/enter()`，
  需 `session/created` 公告）；**没有面向用户的"导入外部会话"入口**（包内 README 未见）。
- 单会话单写者：`session.lock` flock / Windows 命名信号量；DSH 运行中并发写有排斥。

**AgentMemHub 侧现状**：**只读不写**——`adapters/dsh.py:92-163` 解析 v4；全仓**无 zstd 写出、无 v4 生成**；
`export.py:17-53` 只导出统一 `Event` JSONL / Markdown。适配器是**有损**的：`_SKIP_TYPES` 丢掉
session 头/权限/沙箱/审批/config/init/system/heartbeat/注入/**请求头**/重试/边界/流式分块；
`raw_json` 只能保住"没被丢的那些行"的原文。

**结论**：

1. **手写 v4 文件 = 高风险 + 版本强耦合**：v5 一出即失效；准入检查会整文件拒绝；
   缺请求头/工具 schema/插件投影 ⇒ 可能 restore 失败，或续聊时工具不可用。
2. **走官方 API（DSH 插件 + `sessions.create/append` 或 `fromRestore`）是唯一"受支持"的写路径**，
   但仍须满足 surfaceOp / provider 流 / header 引用 / 投影注册，且要装一个 DSH 插件；
   "能否用统一 Event 合成出合规事件"**必须先做 spike**。
3. **一期不承诺"导入 = 生成 DSH 会话"**；默认导出**中立格式**（统一事件 JSONL + Markdown），
   DSH 转换器作为实验项，spike 通过再排期。
4. **预期管理**：即便成功，导入的会话在 DSH 里也**不是原会话**——模型、工具、系统提示、请求头全不同，
   语义是"新会话带着一段历史"，且可能被 DSH 的历史修复/压缩规则改写。

---

## 6. 建议的目标架构（不动现有锚）

```
[扫描器 scan] ──► [清单] ──► [向导：勾选 + 处置]
                                 ├─ 导入 ─► 写采集库（复用 load(only_ids) + upsert_sessions）
                                 │           └─ 可选：转 DSH（实验，spike 通过才做）
                                 └─ 蒸馏 ─► distill --only ─► L1（按会话）─► L2（按域）
```

**原则**：采集库仍是唯一会话落地处 ⇒ `(source, conversation_id)` 锚不变 ⇒
227 页 L1 / 300 页 L2 / 两级 manifest / units 全部不动。

新增组件（全部为**新增**，不改既有语义）：

1. `agentmemhub/scan.py` + 各适配器 `scan()`：统一清单契约；只读、便宜、可分页；
   无清单能力的源（trae 等）走"整源加载但只取元数据"的降级路径。
2. `import plan / apply`：复用 `load(only_ids)` + `upsert_sessions`，但**必须补 delta**
   （否则 clean/score 空转）、**必须显式处理墓碑**（默认拒绝 + `--revive`）、**禁止 rebuild**。
3. 蒸馏入口：复用 `distill --only`（注意 `only` 在 `limit` 之后）；面板新增入口 + 估价 + 二次确认。
4. 导出/转换：`export --format jsonl|markdown`（已有）+（实验）`dsh-v4`。
5. 面板：新"导入向导"视图（遵守 `#app`/`VIEW_IDS`/单槽/旗标取消/`timeout_s`/二次确认/`_same_site_guard`）。
6. Skill：扩 `save-memory`（补检索）或新增 `recall-memory`；新增"导入/蒸馏"操作指引；修正 `sync` 文案。
7. 日志/通知/配置/快照：新事件登记 `docs/logging.md` §5；`path` 枚举扩"导入"；
   通知复用现有类别（不新增键）；新配置键同步写 example；快照范围扩到采集库与新产物。

---

## 7. 分阶段计划

**P0 前置验证（不动代码）**
- V1 DSH 导入可行性 spike：写最小 DSH 插件，用 `sessions.create/append`（或 `fromRestore`）
  灌 3–5 条统一事件，看能否过校验、GUI 可见、可续聊；记录必须补哪些字段（surfaceOp / provider 流 / header / 投影）。
  **失败即结论"只做中立导出"**。
- V2 清单能力盘点：逐源确认 `scan` 可行性与代价（dsh/qwen/qodercn/opencode/zcode/hermes/workbuddy/trae）。
- V3 拍板 §8 的待决项。

**P1 扫描与清单（只读、零副作用）**
统一 `scan` 契约 + 各适配器实现 + `agentmemhub scan` CLI + 面板清单视图；不写任何库。

**P2 选择与导入（写采集库）**
`import plan/apply`；delta / 墓碑 / 幂等处理；面板向导（单选/批量/按源/按时间/按项目）；
日志事件；进度与取消；二次确认；导入后可选"进 message 层投影"（需给 `rag/ingest` 加会话子集入口）。

**P3 蒸馏入口**
面板/CLI 复用 `distill --only`；显式估价与确认；wiki 增量策略（只编选中会话 → 脏域连带）；
修 `wiki_pending` 硬删"静默丢其余"；是否要"批次合并 MD"取决于 C2。

**P4 导出 / 转换**
中立导出（已有）+（实验）DSH 转换器（仅 V1 通过后）。

**P5 收尾**
自动入口处置（`sync` / 面板 ingest / TUI）；文档（`data-architecture.md` / `API.md` / `logging.md` /
`modules/ingest-adapters.md` 修正漂移 / `project-buckets.md` §6.1 落地）；
新增守卫测试（导入不得 rebuild、不得绕过 delta、墓碑语义、快照范围、origin 二值、面板布局）；
`check_config_keys.py` + `sensitive_scan.py`；全量 `uv run pytest` 绿。

**明确不做**：改 `(source, conversation_id)` 锚；改 L1/L2 编译单位；动记忆读写/召回/生命周期；
动投喂四条闸；动 MCP 五工具与面板响应契约。

---

## 8. 待拍板（建议按此顺序回答）

| # | 问题 | 建议默认 |
|---|---|---|
| Q1 | 「导入」的目标格式：DSH 可续聊会话 / 中立文件 / 两者？ | 先中立，DSH 待 spike |
| Q2 | 导入是否仍写采集库？ | **是**（保住面板、溯源、蒸馏、锚） |
| Q3 | 「蒸馏成 MD」接受"一会话一页 L1 + 域级 L2"，还是要"选一批合并成一份文档"？ | 先接受现状，合并文档另评估 |
| Q4 | 自动采集入口（`sync`/面板 ingest/TUI）：删除 / 保留为高级入口 / 改为"仅扫描不导入"？ | 保留为高级入口 + 默认不跑 |
| Q5 | 已删除会话（墓碑）是否允许重新导入？ | 默认拒绝，提供 `--revive` |
| Q6 | Skill：扩展 `save-memory`，还是新增 `recall-memory` / `import-memory`？ | 扩展 + 新增 `recall-memory` |

---

## 9. 附：本文引用的关键证据索引

- 采集：`agentmemhub/cli.py:60-166`（run_ingest/plan/force/full）、`store.py:158-330`（replace_source/upsert/墓碑/session_uid）、
  `adapters/base.py:31-92`（契约）、`adapters/dsh.py:60-163`、`adapters/trae.py:68-70`、
  `agentmemhub/watermarks.py:41-184`、`schema.sql:18-65`。
- 蒸馏/wiki：`agentmemhub/distill.py:371-472/641-648/1164-1290/1345-1440/1609-1696`、
  `scripts/wiki_compile.py:179-350/534-584`、`agentmemhub/wiki.py:789-957`、
  `scripts/wiki_aggregate.py:1441-1453/2030-2052`、`agentmemhub/wiki_manifest.py:95-144`、
  `agentmemhub/wiki_triggers.py:300-336/565-572/683-696/802-829`、`agentmemhub/wiki_pending.py:16-24,255`。
- 记忆：`agentmemhub/mcp_server.py:85-95/219-369`、`agentmemhub/rag_bridge.py:98-115/276-298/458-541/836-849`、
  `agentmemhub/distill.py:824-927`、`agentmemhub/search.py:99-106/456/701-708/722-934`、
  `agentmemhub/conflicts.py:555-595`、`agentmemhub/lifecycle.py:224-276`。
- 面板/投喂/日志/通知/配置/快照：`agentmemhub/web/app.py:432-505/694-898/1127-1140/1289-1381/1587-1599/2165-2207`、
  `agentmemhub/web/aggregates.py:53-202`、`agentmemhub/web/wiki_pages.py:35-117`、`agentmemhub/wiki_index.py:165-209`、
  `agentmemhub/feed/service.py:56/310/426/461/632/732-777`、`agentmemhub/logs.py:86/482/593/649`、
  `agentmemhub/notify.py:276-280`、`agentmemhub/snapshot.py:12-24/61-106/166-247`、
  `agentmemhub/health.py:27-104`、`scripts/check_config_keys.py:60-79/122-163`。
- DSH：`dsh-session-persistence-jsonl/README.md`（布局/帧/准入/锁/无删除）、
  `dsh-session/README.md`（append/surfaceOp/provider 流/header 引用/投影注册/header.system 拒绝/fromRestore）、
  `dsh-session-format/README.md`（codec/恢复/可恢复后缀）。
