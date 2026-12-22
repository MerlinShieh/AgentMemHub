# 记忆生命周期：衰减 / 冲突检测 / 分层淘汰（设计方案）

> **状态**：设计稿 + **M1 / M2 / M3 已实施**（M1/M2：2026-11-07；M3.1–3.3：2026-11-19，见 §12–§14）。
> M4（NLI/LLM 兜底、自动归档）按 §11.3 的实测结论再定。
> 实施细节与**四轮实测的规则收敛过程**见 §11（重要：它推翻了 §4.1 的部分初稿判断）。
>
> **本文管什么**：生命周期**决策**——"一条记忆该如何随时间演化、何时该退场"。
> **不管什么**：删除的**执行机制**（墓碑、引用重映射、面板勾选交互）——那属于
> [`memory-deletion.md`](memory-deletion.md)（已进 wiki 记忆的删除，设计已定待实施）
> 与 `wiki_pending.py`（未进 wiki 记忆的删除，已实现）。两份互补、互不替代：
> 本文说"该不该删、删到哪一层"，那份说"怎么删才不断链"。
>
> **关联**：[`data-architecture.md`](data-architecture.md)（§0 架构图 ③′ 命中库、§5 价值体系）。

---

## 0. 一句话设计

**衰减给记忆标"新鲜度"，命中给它"续命"；冲突检测只标记不执行；
淘汰分四层走、每层可逆，第一期全部"只报告不自动"。**

---

## 1. 问题：数据只增不减的三个缺口

当前库内记忆类 unit 约 2.2 万条（蒸馏 1,916 + 直写投影 + 页面投影），增长无上界。
已就位的：软删除（`wiki_ignore_at`）、wiki 增量、零命中报表（`stale`，2026-11-07）、
命中统计（`recall_hits.db`，2026-11-07）。缺的：

| # | 缺口 | 后果 |
|---|---|---|
| 1 | **衰减参数错配**：现有衰减按"创建时间、半衰期 30 天"算，技术知识半年后权重只剩 1/64；且"被用过"完全不参与 | 老而有效的记忆沉底；新写的记忆刚入库就互相被时间拉开 |
| 2 | **"旧结论被新结论取代"不可见**：内容演进（v2.5→v2.6）在新记忆入库后，旧记忆仍以同等资格参与召回 | 召回结果里新旧结论并排，Agent 无法分辨哪个是当前事实 |
| 3 | **淘汰无标准**：`stale` 报表给出了"零命中"候选，但从"看见"到"处置"之间没有分层路径与判定标准 | 清理要么不敢做（怕误删），要么一步到位硬删（不可逆）|

---

## 2. 现状机制矩阵（已逐点核实，2026-11-07）

| 机制 | 语义 | 位置 | 生命周期效果 |
|---|---|---|---|
| 初始分 | 蒸馏 0.3 / 直写 0.4~0.8 | `memstore.ensure_base_value` | 起点，不回落 |
| 反馈演化 | 👍/👎 有符号均值重算 value | `set_user_feedback` / `put_feedback` | value ≤ 0 撤出召回 |
| 时间衰减 | `v × 0.5^(Δt/30天)`，Δt=创建时间 | `ext.decayed_value` + `apply_value_boost` | **仅 tie-breaker**（BOOST_CAP=0.3）|
| 手动加权 | `manual_value` 锁定，**不衰减** | `unit_values.manual_value` | no_decay 白名单 |
| 归档打标 | similar（0.80~0.92）/ duplicate（≥0.92）| `distill` S3 | 不再投影/召回（duplicate）或互链（similar）|
| prompt_ver 清理 | 旧提示词版本产物物理删除 | `purge_stale_memories` | 全自动、不可逆（可重蒸馏）|
| 软删除 | `wiki_ignore_at`：不进 wiki、**仍可召回** | `wiki_pending.py` | 手动、可逆 |
| 硬删除 | 蒸馏行+投影+向量删除 | `wiki_pending.drop --mode hard` | 手动、不可逆 |
| 命中统计 | 最终命中记 `recall_hits.db` | `recall_stats.record_hits` | 2026-11-07 起积累 |
| 零命中报表 | `stale --days 90` 清单 | `recall_stats.stale_memories` | 只报告 |

关键代码事实（设计依赖的三个支点）：

1. `apply_value_boost` 对 `v ≤ 0` 的条目**直接剔除**出召回结果
   （`include_low_value=True` 的复盘场景除外）；
2. `ValueStore.values` 返回 `COALESCE(manual_value, value)`——
   **`manual_value` 锁 0 ⇒ 召回面看不见它；清除加权 ⇒ 完整恢复**，且零新表零新列；
3. 衰减参与排序的通道已存在（`rel + min(0.3 × decayed_value, 0.3)`），
   有 `BOOST_CAP=0.3` 有界保护——**升级它比绕开它另开一路风险更低**。

---

## 3. 设计一：衰减——freshness（新鲜度）

### 3.1 公式与参数

```python
anchor  = max(创建时间, last_hit_at or 0)      # 双锚点：被用过就"续命"
age     = now - anchor
freshness = 1.0                              , age ≤ offset
         = 0.5 ** ((age - offset) / half_life), age > offset
```

| 参数 | 取值 | 理由 |
|---|---|---|
| **offset（保鲜期）** | 90 天 | 刚沉淀的记忆之间不互相拉开；技术知识的"新"以季度计 |
| **half_life（半衰期）** | 180 天 | 1 年后剩 12.5%、3 年后剩 1.6%——老知识沉底但**不归零**，`value≤0` 仍是唯一的"撤出"判据 |
| **锚点** | `max(创建, 最后命中)` | LRU 语义：老而常用的记忆是"经典"不是"过期"。`last_hit_at` 缺失（冷启动）自动回落创建时间，优雅降级 |

与旧参数对比：**30→180 天、单锚→双锚、无保鲜→90 天保鲜**。
方向不变（指数衰减、有界 tie-breaker），只修参数与锚点。

### 3.2 用在哪、不用在哪

| 用途 | 用法 |
|---|---|
| **召回排序**（升级既有通道）| `apply_value_boost` 内部改用 freshness：`rel + min(0.3 × freshness(v), 0.3)`。BOOST_CAP 语义不变，正反馈自激天然有界（见 §3.3）|
| **stale 报表排序** | 排序键从纯时间改为 `value × freshness`（低分老记忆排最前）|
| **淘汰判定** | freshness + 零命中时长共同决定分层候选（§5）|
| **展示层标注** | 面板/溯源浮层显示"沉淀于 N 天前，最后命中 M 天前"——**提示而非隐藏** |

### 3.3 正反馈自激的有界性（为什么命中可以续命）

"被召回 → 续命 → 更靠前 → 更容易被召回"的环路存在，但增益有硬顶：
boost 上限 0.3，freshness 上限 1.0，且**主排序是相关性**（六路融合名次），
价值只做同分簇内的次级权重。自激最多把一条记忆从"排序边缘"抬到"簇内靠前"，
抬不进不相关的查询——相关性与价值解耦的既有设计（recall-fusion.md 的核心结论）
恰好挡住了失控路径。观察期后如有"热门记忆霸屏"迹象，可引入**命中衰减折扣**
（每次续命只回 90% 的保鲜期）——列为备选，不进第一期。

### 3.4 改造点（精确到行）

| 文件 | 改动 |
|---|---|
| `rag/ext.py` | `decayed_value` 加 `offset_days` 参数（默认 0 兼容既有调用方）；`HALF_LIFE_DAYS 30→180`；新增 `FRESH_OFFSET_DAYS=90` |
| `rag/search.py` ~815 | `meta` 构造处把锚点换为 `max(units.time, last_hit_at)`：候选 ids 一次查 `recall_hits.db`（ATTACH，文件不存在跳过）|
| `rag_bridge.py` | 无需改（`no_decay_ids` 语义不变：⭐ 锁定的仍不衰减）|
| `recall_stats.py` | `stale_memories` 排序键改 `value × freshness`，返回列加 `freshness`、`last_hit_at` |

### 3.5 配置策略（暂不加配置键）

半衰期/保鲜期先用**模块常量**，不进 `agentmemhub.yaml`。理由：本项目在
"配置键没有消费点/值恰等于默认值"上踩过四次（`wiki.enabled` 等），新键的
维护成本（example 同步 + `check_config_keys` + 体检）只有出现**真实调参需求**
（≥2 个场景要求不同参数，比如"行情类记忆要 7 天半衰期"）后才值得付。
文档写明常量位置，升键条件记录在案。⭐ 锁定值与 `no_decay` 白名单机制已保证
用户对单条记忆的意志永远优先于全局参数。

---

## 4. 设计二：冲突检测（矛盾检测的分层方案）

### 4.0 先回答"是不是只能 LLM"——不是

LLM（Mem0 的 ADD/UPDATE/DELETE/NOOP 四操作）是**开放域**的通用解。
个人/团队知识库的记忆有强结构性——绝大多数"矛盾"是**同一事实的版本演进**
而非语义对立，且人表达"更新"时几乎总会留下语言标记（"改为/废弃/不再"）。
规则层（零成本、可解释）能抓住大头，LLM 只兜剩余的高价值不确定项。

### 4.1 四层漏斗

```
L0 候选生成（向量近邻，已有基建）    2.2 万条 → 每条 top-10 候选对
L1 变更词规则（零成本）              抓 70~80%：显式版本演进/否定
L2 结构化槽位对比（零成本）          抓配置类矛盾：同槽位不同值
L3 本地 NLI 小模型（不进第一期）      语义对立、无表面标记——误报不可解释
L4 LLM 判定（按需，兜底）            仅对高价值 open 项，人工确认后执行
```

**L0 候选生成**：
- 增量：蒸馏投影 / Agent 直写落库钩子内，对新 unit 用 active 向量查 top-10 近邻
  （sqlite-vec KNN，单条毫秒级），相似 ≥0.80 的成对；
- 存量：CLI 离线批扫（`conflicts --scan`），2.2 万次 KNN 估分钟级，跑一次即可；
- 复用 S3 既有 similar 互链（`dedup_of`）作为补充候选源。

**L1 变更词规则**：新记忆含变更标记词，且与某旧记忆相似 ≥0.85：

```
中文：改为/换成/替换为/迁移到/不再/停用/废弃/弃用/取消/回退到/纠正/其实不是…
英文：deprecated / removed / no longer / instead of / replaced by / reverted…
```

命中 → 判定 kind=`evolution`（演进对：新条目疑似取代旧条目）。

**L2 槽位对比**：对候选对各自跑 `extract_identifiers`（已有）+ 数字抽取：

- 同槽位不同值（`8086` vs `9100`、`0.92` vs `0.85`、路径/模型名）→ kind=`conflict`；
- 版本号演进（`v2.5` vs `v2.6`）→ kind=`evolution`（非矛盾，但标注"有新版本"）；
- 仅修饰词不同 → 不报告（交给既有 S3 判重）。

**L3（缓做）**：本地 NLI（mDeBERTa 级，~500MB）CPU 每对 50~200ms、
中文误报不可解释——**等 L1+L2 跑一个月，看实际漏报再决定**。文档记录此决策。

**L4（兜底）**：open 状态的候选对按 `value` 排序取 Top N 交 LLM 判定，
结论仍进人工确认队列——LLM 也可能错，不自动执行。

### 4.2 数据模型（新表，索引库）

```sql
CREATE TABLE IF NOT EXISTS memory_conflicts(
  id INTEGER PRIMARY KEY,
  unit_new  INTEGER NOT NULL,   -- 新（疑似取代方）
  unit_old  INTEGER NOT NULL,   -- 旧（疑似被取代方）
  kind      TEXT NOT NULL,      -- 'conflict' | 'evolution'
  rule_hit  TEXT NOT NULL,      -- 命中证据：'l1:改为' / 'l2:slot=port 8086≠9100'
  similarity REAL,
  status    TEXT NOT NULL DEFAULT 'open',
             -- open | superseded（旧已归档）| kept_both（都不动）
             -- dismissed（误报，附 dismiss_reason）
  detected_at INTEGER, resolved_at INTEGER, resolved_by TEXT
);
CREATE UNIQUE INDEX idx_mc_pair ON memory_conflicts(unit_new, unit_old);
```

**只标记、不执行**。处置动作全部复用既有能力（§5），不新发明删除语义。
表放 `session_rag.db`（引擎域：读写都走索引库连接，与 `distill_hashes` 同级）。

### 4.3 误报治理

- 每条候选对带**证据链**：哪层规则、命中什么词、相似度、槽位 diff——面板上一眼可判；
- `dismissed` 保留记录（不删行），同一对永不重复报告；
- dismissed 达到一定量后**回顾规则**（某 marker 误报率高就从清单撤下）——
  规则清单可热改（与 `feed` 格式白名单同模式）。

---

## 5. 设计三：分层淘汰（每层可逆，第一期只报告）

```
                     ┌─ 人工确认前，任何自动动作都不发生 ─┐
Tier 0  报告      stale 报表（已上线）：零命中 + freshness 排序          [只读]
Tier 1  归档      manual_value 锁 0：撤出召回面、数据完整保留、⭐即恢复  [可逆]
Tier 2  隔离      wiki_ignore_at：不进 wiki、仍可召回（既有软删除）      [可逆]
Tier 3  硬删      蒸馏行 + 投影 + 向量物理删除                          [不可逆]
```

### 5.1 为什么中间层用 `manual_value 锁 0` 而不是新概念

§2 支点 2 已核实：`manual_value=0` ⇒ `COALESCE` 后 v=0 ⇒ `apply_value_boost`
硬剔除；清除加权 ⇒ 立即恢复。它天然满足"撤出召回面、可逆、用户意志（no_decay）
优先"三重要求，**零新表零新列零新代码路径**——第一层淘汰直接复用面板 ⭐ 的
既有 UI 与 API（`POST /api/engine/weight`）。`include_low_value=True` 的复盘
场景仍能看见归档条目（有意保留的出口）。

### 5.2 判定标准（候选生成，非自动执行）

一条记忆进入 Tier 1 候选，需同时满足：

- 创建已满 90 天（保鲜期外）；
- 最近 90 天零命中（`recall_hits` 无记录或 `last_hit_at` 早于窗口）；
- freshness < 0.5（即锚点年龄 > 90 + 180 天）；
- `memory_conflicts` 里不是任何 `superseded` 对的**旧方**（被取代的旧结论
  应优先归档——这把冲突检测与淘汰接成闭环）。

满足即进"建议归档"清单，**人工在面板逐条或批量确认**。自动归档列为远期
（默认关闭的配置键 + 干跑日志，等跑稳两三个周期再议）。

### 5.3 与 `memory-deletion.md` 的衔接

Tier 3（硬删）对"已进 wiki"的记忆**必须走那份设计的墓碑 + 引用重映射**，
本文不重复设计；对"未进 wiki"的记忆走既有 `wiki_pending.drop --mode hard`。
实施顺序上：本设计 M1~M3 不依赖墓碑表；如果用户在 Tier 3 前只做 Tier 1/2，
`memory-deletion.md` 可以继续缓——**分层方案让重的那块（墓碑）不再阻塞轻的那块（归档）**。

---

## 6. 入口设计

| 入口 | 形态 | 状态（2026-11-19） |
|---|---|---|
| **CLI** | `stale`（含 `tier` 字段）与 `conflicts [--scan] [--status open] [--resolve]`：扫描 / 列表 / 处置 | `stale`、`conflicts`（含 `--scan` / `--list` / `--resolve` / `--from-wiki`）**已上线**；原设计的 `--suggest-action` 开关**不再需要** —— `tier` 已随 M3.1 的输出可见（见 [`lifecycle-panel-plan.md`](lifecycle-panel-plan.md) §3.5）|
| **HTTP** | `GET /api/lifecycle/stale`（报表数据源）、`GET/POST /api/lifecycle/conflicts`（列表与处置）。归档/恢复**不复用** `/api/engine/weight`（它只退召回层、退不掉 wiki 层，见 §11.5） | ✅ **已落地**（M3.2，7 个路由，见 [`API.md`](API.md) §3.9）|
| **面板** | 记忆报表页新增「生命周期」视图：stale 清单（按建议层级分组）+ 冲突队列（证据链展示 + 二选一按钮）。**所有处置动作二次确认**（面板既有纪律）| ✅ **已落地**（M3.3）：概览 chips + 候选（tier 徽章 / 单条与批量归档）+ 冲突队列 + 已归档抽屉（恢复）|
| **日志** | 新事件登记 `docs/logging.md`：`conflict_detected`、`lifecycle_archive`、`lifecycle_restore`、`lifecycle_conflict_resolve` | ✅ **已落地**（M3.1）|
| **service 层** | `agentmemhub/lifecycle.py`：CLI 与 HTTP 共用一份实现（避免两处口径漂移）| ✅ **已落地**（M3.1）|

MCP 侧**不加**新工具：处置是人工决策，不给 Agent 无人值守入口
（与"投喂不给删除"同一纪律）；只读的冲突查询可后续按需加。

---

## 7. 明确不做的（第一期）

- **不做自动归档/自动删除**：所有处置动作人工确认（数据是派生物，但重蒸馏花钱且会漂移）；
- **不做命中加分**：命中只用于续命（freshness 锚点）与零命中判定，不写 `unit_values`——避免"高频召回→高分→更易召回"进反馈账本；
- **不做 NLI**：等规则层数据（§4.1 L3）；
- **不加配置键**：§3.5；
- **不动 `priority` 语义**：`max(old, abs(value))` 只升不降的问题在评分语义
  重排时一并解决（audit §4.5-4，已挂起等业务口径），本设计绕开它而不修它。

---

## 8. 里程碑与验收

| 里程碑 | 内容 | 验收标准 |
|---|---|---|
| **M1** 衰减升级 | freshness 双锚点 + 保鲜期 + 半衰期 180（§3.4 改造点）| 全量回归绿；新增测试：同龄记忆"最近被命中的 boost 满、从未命中的按新半衰期衰减"；⭐ 锁定值仍 no_decay |
| **M2** 冲突检测规则层 | `memory_conflicts` 表 + L1/L2 规则 + 存量 `--scan` + CLI 列表 | 存量扫描跑通（记录耗时）；人工抽样 50 对，准确率 ≥ 80%（低于则先调规则不加层）|
| **M3** 面板生命周期视图 | stale 按建议层级分组 + 冲突队列 + 归档/恢复按钮 | ✅ **M3.1 数据层 / M3.2 HTTP / M3.3 面板均已落地（2026-11-19）**，见 §12–§14；原计划的文档收尾见 [`lifecycle-panel-plan.md`](lifecycle-panel-plan.md) |
| **M4**（可选） | NLI 或 LLM 兜底；自动归档（默认关） | 依据 M2/M3 运行数据再立项 |

M1/M2 相互独立可并行；M3 依赖 M2 的表结构。

---

## 9. 风险与对策

| 风险 | 对策 |
|---|---|
| `recall_hits` 冷启动：老记忆 `last_hit_at` 全空 | 锚点自动回落创建时间（已实现）；stale 报表冷启动≈全量属预期，已写进 CLI 文案 |
| freshness 改动影响既有召回质量 | BOOST_CAP 有界保护不变；用既有召回测试集回归；异常随时可回滚（两处小改动）|
| 冲突规则误报骚扰 | 证据链 + dismissed 留痕 + 规则热改（§4.3）；首期只在 CLI 出报表、不进面板推送 |
| 存量扫描 O(n²) | 已排除：ANN top-10 近邻（每条一次 KNN），批扫一次几分钟量级 |
| 归档后"删了还能搜到"类心智混乱 | 归档条目在面板有显式状态徽章；`include_low_value` 复盘出口文档化 |
| 双库读（index + recall_hits）开销 | ATTACH 一次、候选池单查；`recall_hits.db` 已是 WAL |

---

## 10. 待拍板问题（评审时请逐条表态）

> **2026-11-07 用户已批准按本文默认值实施 M1、M2**，下列问题按默认值执行；
> 其余仍可在 M3 前调整。

1. **衰减参数**：保鲜期 90 天 / 半衰期 180 天 ✅ 已按此实施（M1）
2. **冲突处置动作集**：`superseded / kept_both / dismissed` 三态 ✅ 已实施（M2）
3. **演进对的默认建议**：只标注"新旧"，**不**默认建议归档 ✅ 已按此实施
4. **第一期范围**：M1 + M2（面板缓到 M3）✅ 已按此实施
5. **LLM 兜底**：确认"规则层先跑、看数据再定" ✅ 见 §11.3 实测结论

---

## 11. 实施记录（2026-11-07）

### 11.1 M1：衰减升级（已完成）

| 改动 | 位置 |
|---|---|
| `HALF_LIFE_DAYS` 30 → **180**；新增 `FRESH_OFFSET_DAYS = 90` | `rag/ext.py` |
| `decayed_value()` 加 `offset_days`（默认 0，兼容旧调用方）；`apply_value_boost` 默认传 90 天保鲜期 | `rag/ext.py` |
| 衰减锚点改为 `max(units.time, recall_hits.last_hit_at)` | `rag/search.py`（`_recall_anchors` / `_decay_anchor`）|
| `last_hit_times()` 只读查询（库缺失→空，回落创建时间） | `rag/recall_stats.py` |
| `stale` 报表按 `value × freshness` 升序，输出 `freshness` / `stale_score` | `rag/recall_stats.py` + `cli.py` |

测试守护：半衰期/保鲜期取值、⭐ 锁定值不衰减、命中续命锚点前移、报表排序。
`BOOST_CAP=0.3` 与 `no_decay` 语义**一字未改**——衰减仍只是有界 tie-breaker。

顺带修掉一个真 bug：`record_hits` 未对同批重复 unit 去重（多通道命中/轮次
展开时同一 unit 出现多次），会让 `hit_count` 虚高。

### 11.2 M2：冲突检测规则层（已完成）

新增 `agentmemhub/conflicts.py` + `CLI agentmemhub conflicts`
（`--scan` / `--list` / `--resolve` / `--reset` / `--json`），
索引库新表 `memory_conflicts`，候选生成**直接用库里已有的向量做 KNN**
（纯 SQL，不加载嵌入模型），存量扫描 2173 条记忆约 1 分钟。

**处置完全复用既有能力**：`superseded` = 旧方 `manual_value` 锁 0
（撤出召回面、清除加权即恢复、零新表零新列）；旧方若已有用户手动的其他加权
则**拒绝自动归档**并要求人工处理（用户意志优先）。

### 11.3 ⚠️ 实测教训：规则层的精度是磨出来的（四轮收敛）

这是本文最有价值的一节——**初稿 §4.1 的四层漏斗在真实库上几乎全是误报**：

| 轮次 | 检出对数 | 抽样准确率 | 根因 |
|---|---|---|---|
| 1 | 2823 | 极低 | 数字槽位混桶（"3 分钟" vs "4897 条"）；双投影 `mcp_/dst_` 互相命中 |
| 2 | 2534 | 低 | 加"唯一值"约束后 conflict 1633→657，但 L1 变更词独立触发 |
| 3 | 1633 | 低 | evolution 1557 对：**变更词在技术记忆里太普遍** |
| 4 | 95 | ~8% | 只留版本/端口，但裸版本号在不同主题间毫无可比性 |
| **5** | **0** | **无噪音** | 版本号**绑定主体名**；`model` 与裸版本号全部降级为证据 |

**五条硬结论**（后续改这块必读）：

1. **变更词不能独立触发**。技术记忆几乎每条都在描述变更（"2026-10-07 从 X
   改为 Y"），把"含变更词"当取代证据会产出千级噪音。它只能作 `detail` 证据。
2. **数字差异不能独立触发**。"M1 完成共 106 条" vs "M3 完成共 5 条" 是不同
   里程碑的数量，不是同一配置项的两个候选值。可靠判定数字归属需要语义理解。
3. **`owner/name` 形态不等于模型名**。GitHub 仓库、分支名（`feat/xxx`）、
   参数对（`p1/p2`）、数值对（`0.873/0.659`）全都长这样。
4. **版本号必须绑定主体**。裸 `v1.2.3` 在不同主题的邻居之间必然"不同"，
   只有 `Mobile_App_AutoTest v1.1.0` vs `v1.4.0`（同主体）才是真换代。
5. **双投影必须排除**。`mcp_<h>` 与 `dst_<h>` 是同一内容两份投影，
   sim 恒为 1.000，且会因排序靠前而污染列表首屏。

收敛后的**可用信号只剩两类**：① 同一主体的版本换代（`ver:<主体>`）；
② 唯一端口冲突（`port`，要求两侧都只出现 1 个端口值）。

**代价是漏报**：收敛后首次扫出 **0 对**。但紧接着的复核暴露了更糟的问题——
**规则被收得过头，功能等于失效**：拿三个"明显该抓"的例子去测，全部返回 None：

```
"默认模型 xiaomi/mimo-v2.5"  vs  "已换成 xiaomi/mimo-v2.6-flash"   → None ❌
"半衰期 30 天"               vs  "半衰期改为 180 天"                → None ❌
"做全量 LLM 评分，4900 条"    vs  "不跑全量评分，按需挑选"            → None ⚠️
```

**准确率 100% 但召回率≈0，比有误报更有害**——它让功能静默失效而没人察觉。
于是补回两类真正高价值的判定（都带强前置条件，不是简单放开）：

| 判定 | 前置条件 | 能抓什么 |
|---|---|---|
| **共享参数名词 + 数值不同** | 两条都提到同一参数名词（半衰期/端口/超时/阈值…）**且**新方含变更词 | "半衰期 30 天" → "改为 180 天" |
| **同系列模型换代** | `owner/name` 且两侧**词干相同**（`xiaomi/mimo`） | `mimo-v2.5` → `mimo-v2.6-flash` |

参数名词表的维护原则定为**宁缺毋滥**：真实库实测 `预算`/`衰减`/`并发`/`批次`
这类词几乎总指"某个统计口径"而非"某个配置项"，收进来立刻产生误报
（「预算 8 次」vs「36/5 个片段」）。只收"可量化且唯一"的配置参数。

**最终当前状态（2026-11-07，真实库 2175 条记忆）**：检出 **4 对，全部是
`evolution`（同系列模型换代）**；`conflict`（参数冲突）为 0。

**规则层的天花板已经摸清**——它能可靠覆盖的只有**带结构化特征**的演进：

```
✅ 同主体版本换代（Mobile_App_AutoTest v1.1.0 → v1.4.0）
✅ 同系列模型换代（mimo-v2.5 → mimo-v2.6）
✅ 唯一端口冲突（8086 → 9100）
✅ 共享参数名词的数值变更（半衰期 30 → 180 天）
❌ 纯语义的方向性取代（"做全量评分" → "不跑全量，改按需"）
```

最后一类恰恰是知识库里**最有价值**的（策略/方向的演变），规则永远抓不到，
只能靠 L4（LLM 兜底）。这也是本文最后的结论：**规则层不是"够用"，而是
"先把零成本的部分做到极限"**；要覆盖语义层取代，必须实现 L4。

### 11.4 wiki 路径：解析 L2 已有的语义判断（2026-11-07 实施并实测）

**关键发现**：L2 跨会话聚合时，LLM **本来就在做**矛盾识别与时效择优
（`scripts/wiki_aggregate.py` 的 `_PAGE_RULES` 规则 4/5），并把结论写成正文里的
`> ⚠️ 矛盾：…` / `> ⚠️ 取代关系：…` 引用块。所以不需要另建一套 LLM 判定——
**解析已有产物**即可，零提示词改动、零产出风险。

实现：`conflicts.parse_wiki_annotations()`（纯文本解析，可单测）+
`ingest_wiki_annotations()`（映射 `[mN]` → unit、按记忆时间判定方向、落表）。
CLI：`agentmemhub conflicts --from-wiki [--l2-dir DIR]`。

**真实数据实测（1361 个 L2 页面）**：

| 结果 | 条数 | 占比 |
|---|---|---|
| 结构化标注总数 | 187 | 100% |
| ├ 澄清类（"并非矛盾/实为一致"，跳过） | 13 | 7% |
| ├ **可落表**（恰好 2 个编号 + 两侧都有投影） | **102** | **54.5%** |
| ├ 编号过多待复核（3+ 个，方向不可靠） | 26 | 13.9% |
| └ 无法解析（0/1 个编号、投影缺失等） | 46 | 24.6% |
| 去重后独立冲突对 | **57** | — |

**抽样 10 条核对：8~9 条是真取代**，形态如"早期认为 MCP 应归 preset → 后续更正为
挂宿主层"、"早期断言看不见 → 实测被推翻"、"早期打马赛克 → 改为生成演示数据"。
对比规则层：4 对、准确率低得多。**结论：语义判断交给 wiki，规则层只兜底
从未进 wiki 的记忆。**

**两个实现坑（都已修，别再踩）**：

1. **正则空白必须用 `[ \t]*` 而非 `\s*`** —— `\s` 含换行，会让 `\s*[：:]`
   跨过行尾、把**下一行**引用块内容当成标注正文，编号归属全错
   （实测：标注正文里混进了 `> - 事实：…` 续行）。
2. **3+ 个编号不能按"最早 vs 最晚"判定方向** —— LLM 常写"甲方证据 [a][b] vs
   乙方证据 [c]"，取极值是**武断的**，会把同侧两条证据凑成对立
   （实测把"模型选择倾向"与"默认模型配置"这种不冲突的对判成了冲突）。
   这类计入 `ambiguous` 交人工复核，不自动落表。

**口径澄清**：`index.md` 与页面摘要里出现的"矛盾"是**叙述用词**
（"内部数据矛盾"、"与核心规则自相矛盾"），不是标注——所以解析**只认引用块行首**
的 `⚠️ 矛盾：`。全文匹配会把这些全算进来（实测 179 个含"矛盾"的页面里，
真正的结构化标注只有 187 条中的一部分）。

### 11.5 归档必须两层退场（2026-11-07 修，端到端已验证）

**问题**：最初 `superseded` 只写 `unit_values.manual_value = 0`（召回层退场）。
但 wiki 的编译输入看的是另一处：

```
wiki_manifest.build_inputs()   ← align 基线，早就按 wiki_ignore_at 过滤
wiki_compile.load_memories()   ← 真正取正文编译，居然没读 wiki_ignore_at
```

两者口径不一致，后果是：**归档了记忆，召回层看不见它了，但页面里仍然写着旧结论；
而且就算全量重跑也不会消失**（它 `status` 还是 `new`/`similar`，照样被读进编译输入）。

**修法（三层，缺一不可）**：

| 层 | 改动 |
|---|---|
| ① 编译输入 | `wiki_compile.load_memories()` / `list_sessions()` 加 `AND wiki_ignore_at IS NULL`（与 align 基线对齐；顺带修好了**软删一直没真正生效**的既有缺陷）|
| ② 归档动作 | `superseded` 双写：`manual_value=0`（召回退场）+ `wiki_ignore_at=now`（编译退场）。`mcp_<h>` 与 `dst_<h>` 双投影都能对上同一个 `content_hash` |
| ③ 空会话判据 | `_delete_empty_session_outputs()` 的"清空"判据同样排除软删，否则会话被判成非空、旧页面留着不删 |

**端到端实测（真实库，试点一条后立即恢复）**：

```
归档前：unit#31092 manual_value=None  distilled#4397 wiki_ignore_at=None
superseded 后：manual_value=0.0      wiki_ignore_at=1794020844
align 立刻感知：失去输入 1（真删除 0 / 状态迁移 1），脏会话 8 个
                mcp/direct  +0 ~0 -1
```

这条顺带回答了"归档后旧数据要靠全量重跑才能修正吗"——**不用**：
align 会把它判成 `removed`（状态迁移），下次**增量更新**只重编受影响的
8 个脏会话及其所在域，不是整个 wiki。

**⚠️ 批量处置时踩到的第二个坑：双投影必须一起归档**

真实库批量归档 31 条后做召回验证，发现**归档的记忆仍然出现在结果第一位**。
查下去：同一内容在 `units` 里有两行——

```
unit#31040  mcp_fb7902...  manual=None   ← 未归档，继续被召回
unit#31121  dst_fb7902...  manual=0.0    ← 已归档
```

`mcp_<h>`（Agent 直写落账）与 `dst_<h>`（蒸馏投影）共享同一个
`content_hash`，是同一份内容的两个投影。只锁一行时，**另一行照常参与召回**，
等于没归档。修法：`_archive_unit()` 按 `content_hash` 把两侧投影**全部**锁 0
（`archived_units` 返回实际归档的 unit 列表，便于事后核对）。

存量也已补齐（31 条里 18 条存在配对投影）。**验证方式**：用被归档记忆的
原文去 `rag_bridge.search`，确认它不再返回、而是新结论排在前面。

---

## 12. M3.1 实施记录：数据层（2026-11-19）

把 M1/M2 的数据变成可操作清单的第一步。**只动数据层、不碰前端**，所以可单独上线。
完整计划见 [`lifecycle-panel-plan.md`](lifecycle-panel-plan.md)。

### 12.1 修掉一个真 bug：候选清单混进已归档条目

`stale_memories()` 此前只按「够老 + 零命中」筛，**没看 `unit_values.manual_value`**。
实测 1076 条候选里有 **6 条已经归档**（`manual_value=0`）。后果不是数据错，而是
**让人重复确认一件做过的事**：面板上点归档毫无反应（本来就是 0），用户会以为坏了。

修法：`AND v.manual_value IS NULL` —— 用户表过态的一律不进候选
（`manual_value=0` 是已归档，非 0 是 ⭐ 加权）。修后 **1076 → 1070**。

### 12.2 一个规划假设被实测否掉：`superseded` 旧方不在候选里

原计划把「已被取代的旧结论」当最高优先级证据。真跑发现**恒为 0**：
`resolve("superseded")` 会**立刻归档**旧方（`manual_value=0`），而归档条目已被
12.1 的排除条件滤掉 —— **"已判取代但还没归档"这个中间态根本不存在**。
真实库：`superseded` 31 条，其旧方出现在候选里的 **0 条**。

于是 `tier` 改为 **`conflict_old`**：`status='open'` 的冲突旧方。语义是
"有未处置的冲突，先去队列定夺"，而不是"该归档"。`dismissed` / `kept_both`
是用户已表过态，不算证据。

**教训**：判据要在真实数据上跑一遍再写进设计 —— 否则上线就是空清单。

### 12.3 为什么 `tier` 只分两层

实测 1070 条候选彼此的 `value` 全是 0.3（蒸馏默认分，**中位数 = 最大值**），
`freshness` 最低 0.849（最老记忆 132 天，够不到 §5.2 要求的 270 天）。
**没有任何可计算信号能区分它们**。所以不硬凑阈值，只区分「有未处置冲突」与
「其余」，把判断权交给人。等数据满 270 天、或引入内容特征后再回来加阈值。

### 12.4 新增 `agentmemhub/lifecycle.py`（service 层）

面板（HTTP）与 CLI 共用一份实现，避免"两处各写一遍 SQL 然后悄悄漂移"
（对齐审计踩过这类分裂）。

| 函数 | 用途 |
|---|---|
| `stale_candidates(days, limit)` | 候选清单（已排除归档/锁定）+ `tier` |
| `summary(days)` | 面板概览：候选 / 已归档 / 锁定 / 冲突分状态 |
| `archive_units(ids, by, reason)` | 归档：双层退场 + 双投影；三段式返回 `changed/skipped/errors` |
| `restore_units(ids, by)` | 恢复：清 `manual_value` + `wiki_ignore_at`（双投影两侧） |
| `list_conflicts` / `resolve_conflict` / `scan_conflicts` | 冲突的读与处置 |

`MAX_BATCH = 100`：防一手"误点全选"把半个知识库归档掉 —— 归档会改变 wiki 基线，
一次影响太多条目会让下次增量的重编范围失控。

`conflicts._archive_unit()` 同时提为公共 `archive_unit()`：归档只保留一条底层路径
（`resolve("superseded")` 与 `lifecycle.archive_units()` 都走它）。

### 12.5 补上 M2 欠的日志

`conflicts.py` 此前**一条日志都没有**（实测 grep 0 处）。现在四个事件进
`logs/memory.log`：`conflict_detected`、`lifecycle_archive`、`lifecycle_restore`、
`lifecycle_conflict_resolve`（字段与用途见 [`logging.md`](logging.md) §5.2）。
`logs._memory_msg()` 同步支持 `unit_ids` / `conflict_id` / `by` —— 否则
`agentmemhub memory-log` 里只会剩一个光秃秃的 `lifecycle_archive`，看不出动了什么。

### 12.6 守卫

`tests/test_lifecycle.py`（12 个）：候选排除已归档/已加权、够老才进、
未处置冲突旧方排最前、已处置不算证据、归档双层 + 双投影、归档幂等、
不存在的 id、批量上限、恢复对称、概览数字、归档与恢复都落审计。

---

## 13. M3.2 实施记录：HTTP 接口（2026-11-19）

6 个路由挂在 `/api/lifecycle/*`，全部薄封装 `lifecycle.py`（不写第二份逻辑）：

| 方法 | 路径 |
|---|---|
| `GET` | `/api/lifecycle/summary` |
| `GET` | `/api/lifecycle/stale` |
| `POST` | `/api/lifecycle/archive` |
| `POST` | `/api/lifecycle/restore` |
| `GET` | `/api/lifecycle/conflicts` |
| `POST` | `/api/lifecycle/conflicts/{id}/resolve` |

三条契约：

1. **三段式响应**：归档/恢复返回 `{ok, changed, skipped, errors}` —— 部分失败
   必须能看见（不能只回 `ok: true`）。
2. **错误码有语义**：`ids` 不是数组 / 超过 `MAX_BATCH=100` / `action` 非法 → 400；
   冲突不存在 → 404；索引库不可读 → 503。
3. **不自动触发重编**：归档改 wiki 基线，但重编要花钱 —— 何时付由用户在面板选。

### 13.1 接口测试撞出来的一个真问题：双投影在候选里出现两次

写 `test_restore_returns_item_to_candidates` 时发现：同一内容的
`dst_<h>` 与 `mcp_<h>` 在 `units` 里是**两行**，而 `stale_memories` 只按行统计
—— 归档后恢复，候选从 0 变成 **2**，两条一模一样的记忆。

后果不是数据错，是**视图错**：面板上归档掉一条、另一条还在，用户会以为没生效
（底层 `archive_unit` 其实把两侧一起锁了）。

修法：`_dedup_projections()` 按 `src_id` 的 hash 去重，**保留 `dst_`**（蒸馏正本）。
真实库当前候选 1070 条全是 `dst_`，所以去重后数字不变 —— 但这是**防御性的**：
一旦某条 `mcp_` 行满 90 天且零命中，它就会和 `dst_` 一起进候选。

### 13.2 守卫

`tests/test_lifecycle_api.py`（11 个）：概览数字、候选排除与 tier、`days` 参数、
冲突列表、归档双层+双投影、超上限 400、`ids` 非法 400、恢复后回候选、
`superseded` 归档旧方、非法 action 400、冲突不存在 404。
另有 `test_lifecycle.py::test_候选对双投影只出现一条` 守 13.1 的修复。

---

## 14. M3.3 实施记录：面板视图（2026-11-19）

记忆报表页新增一张 **「生命周期」卡片**（在「记忆库健康」下方），三块：

```
┌─ 生命周期 ───────────────────────────────────────────────┐
│ 候选 1070 │ 已归档 50 │ 冲突待处置 0        [刷新] [归档所选]│
│ ☐ 从未命中  一条很老的记忆…            132 天  [归档]      │
│ ☐ 有未处置冲突  …                      120 天  [归档]      │
├─ 冲突队列  0 ───────────────────────────────────────────┤
│ #12  evolution  规则 model  相似 0.95                    │
│   新：…                     旧：…                        │
│   [归档旧方] [都保留] [误报]                              │
├─ 已归档  50 （点开展开，可恢复）──────────────────────────┤
│ 一条更老的记忆…                        #35489  [恢复]     │
└──────────────────────────────────────────────────────────┘
```

### 14.1 补了一个原计划漏掉的接口

规划 §3.4 画了"已归档（可展开）→ 恢复"，但 §3.3 的接口表里**没有列出已归档的
数据源** —— 恢复按钮没有数据可渲染。实施时补了
`GET /api/lifecycle/archived`（`lifecycle.archived_units()`），并按 `content_hash`
做双投影去重（归档会把两侧一起锁 0，原始查询会返回两条）。

**教训**：面板设计里的每个"列表"都要在接口表里有对应行 —— 否则到前端才发现缺数据。

### 14.2 为什么卡片里没有"建议删除"

因为**判据给不出**。实测 1070 条候选的 `value` 全是 0.3、`freshness` 最低 0.849
（§12.3），没有可计算依据说明"这条该删"。所以卡片只做两件事：
把 `conflict_old` 标出来（提示去冲突队列定夺）、把其余交给人逐条看。
**默认一条都不预选** —— 全选按钮设计成"归档所选（N）"，N 为 0 时禁用。

### 14.3 二次确认文案必须写清代价

三个动作都会改变 wiki 基线，重编要花钱：

| 动作 | 确认框里写的 |
|---|---|
| 归档 | 撤出召回 + 不进 wiki（都可逆）；**下次增量会重编受影响页面，本操作不自动触发** |
| 恢复 | 重新进召回与编译输入；下次增量会当新增输入重编 |
| 处置冲突 | `superseded` 额外说明"旧方会被归档"；另两种说明"只打标记" |

### 14.4 守卫

- `test_web_layout.py::test_生命周期卡片的关键节点齐全`：12 个元素 id（JS 里
  `$('#id')` 拿不到会**静默失败**，只能靠这条钉住）
- `audit_frontend_api.py`：73 路由 / 已用 62（生命周期 7 个接口全部接上）
- 内联 JS 用 `node --check` 过了 4 个 script 块（HTML 里的 JS 没有 lint，这是唯一兜底）

---

## 15. 设计四：TTL 显式过期（P1b，2026-12-13 设计）

> **状态**：P1b-1（数据层）/ P1b-2（退场）/ P1b-3（面板）**全部完成**（2026-12-13，
> 实施记录见 §15.7 表后）。
> 与 §3/§4/§5 平级，是三份设计之后的第四份。

### 15.1 问题：衰减不出局

`memory_save` 写的记忆**永久参与召回**。Agent 经常写临时性结论（本次调试的临时约定、
待验证的猜测、某个 PR 的 TODO），它们与长期事实混在同一个召回池里。M1 的 `freshness`
衰减只能**降价**、不能**出局** —— 一条三个月前的临时猜测仍然会被召回，只是分数低一些。
而「低分但命中」恰恰是最坏的情况：它占掉 top-k 的一位，读起来还像真知识。

### 15.2 与 M1 / M3 的分工

| 机制 | 谁决定 | 强度 | 可逆 |
|---|---|---|---|
| M1 freshness 衰减 | 时间（自动） | 连续打分，**不出局** | 无状态，随时调参 |
| M3 分层淘汰 | 人工（报表驱动） | 退出召回 + wiki（归档） | `restore` 恢复 |
| **TTL 硬过期** | **写入时声明** | 到期退出召回 + wiki | 改 `expires_at` 恢复 |

TTL **不是**「M3 的自动化」：§5 明确"不做自动归档"，TTL 也不自动归档 —— 它只执行
**写入方已经声明过**的到期。决策发生在写入那一刻，系统不去猜哪条该过期。

### 15.3 三条语义（不可破）

1. **到期 ≠ 删除**：`distilled_memories` 行永远在、`status` 不变，可查、可恢复。
2. **到期 = 退出召回面与 wiki 编译输入**：`units` 投影里不再有它，`load_memories()` 过滤掉。
3. **不传 `ttl_days` = 永不过期**：默认路径完全不变，零回归。

### 15.4 为什么过期条目从 `units` 里"移除"，而不是在 SQL 里加条件

召回有六路，其中向量那一路是「先 ANN 拿 id、再回补 `units` 行」。若在 `units` 的共享
`SELECT` 里加 `expires_at > now`：① 向量召回已经消耗了 top-k 位，结果会莫名其妙变少；
② 条件得写进至少两处 SQL（候选池 + 向量表），两处口径迟早漂移。

而 `units` 本来就是**可重建的投影**（`sync` 能重建、`project_pages()` 是全量对齐，
删除投影行是既有动作）。「过期条目不在投影里」是完全合法的状态 —— **一处生效，六路零改动**。

代价：向量表里的残留 id 仍会被 ANN 命中，但回补不到 `units` 行 → 丢弃。过期记忆占比小，可接受。

### 15.5 数据模型与收割

- `distilled_memories.expires_at INTEGER`（epoch 秒；`0` / `NULL` = 永不过期）。`ensure_distill_schema()` 幂等 ALTER。
- `units` **不加列**（理由见 15.4）。
- 收割 `distill.expire_units(idx) -> dict`：把已到期的投影删掉（`units` 双投影 + 向量表），
  写 `event="memory_expired"`。触发点：`sync` 开头（采集关闭也跑）、面板 `GET /api/memories`
  惰性（60 秒缓存）、CLI `memory expire`。
- **`distilled_memories` 永不删行** —— 收割只动投影，重建投影时会被 `_pending_projection`
  的 `expires_at` 过滤挡住，不会再回来。

### 15.6 MCP 契约

`memory_save` 新增可选参数 `ttl_days`（int，缺省 / `0` = 永不过期，上限 3650）。
**返回文本不变** —— 那是 Skill 强依赖的。`source_session_id` 之类的新参数都遵循
「新增可选、返回不变」这条既有纪律。

### 15.7 分期

| 阶段 | 内容 | 风险 |
|---|---|---|
| **P1b-1** 数据层 | 补列 + `save_direct_memory(ttl_days=)` + MCP 参数 + `memory-log` 显示 | 零（读写新列之前行为完全不变） |
| **P1b-2** 退场 | `load_memories` / `_pending_projection` 过滤 + `expire_units` + 三个触发点 + 日志 | 中（影响召回面，要跑召回回归） |
| **P1b-3** 面板 | 过期徽章 + 一键恢复 + 「含过期」过滤开关 | 低 |

**实施记录（P1b-1，2026-12-13 完成）**：`distill.py` 补 `expires_at INTEGER` 列 +
`MAX_TTL_DAYS = 3650` + `save_direct_memory(ttl_days=)`（越界/非整数直接抛）；
MCP `memory_save` 加 `ttl_days`（校验只在 `save_direct_memory` 一处，两处各写会漂移）；
`memory-log` 的写事件显示 `[TTL n 天]`（记**天数**而非到期 epoch，后者只有机器看得懂）；
`tests/test_distill.py` 新增 8 组用例（含「字符串 `"0"` 会立刻过期」这个坑）。
**两处刻意选择**：① 复活时不带 `ttl_days` == **不改**已有 `expires_at`
（`CASE WHEN ? IS NOT NULL THEN ? ELSE expires_at END`），否则"先写 7 天、后写一次不带参"
会静默变成永久；② `ttl_days` **不进** `logs/memory.log` 的独立列，走 `audit_extra`
透传 —— 该 dict 本就专放"只有 Agent 侧拿得到"的入参。

**实施记录（P1b-2，2026-12-13 完成）**：四处「过滤」+ 一处「收割」+ 三个触发点。

- **过滤（不进 wiki / 不进待投影）**——「到期」与「软删」是**同一个口径**（这个记忆该不该
  出现在页面/投影里），所以复用既有入口而不是新开分支：
  · `scripts/wiki_compile._wiki_ignore_clause()` 加 `(expires_at IS NULL OR expires_at = 0 OR expires_at > strftime('%s','now'))`；
  · `agentmemhub/wiki_manifest.snapshot_inputs()` **同步加同一条**（align 基线与编译侧
    必须同一个数，否则"永远待更新"——软删那次事故就是这么来的，`tests/test_distill.py::test_snapshot_inputs_与编译侧同口径` 守着）；
  · `distill._pending_projection()` 排除过期条目（**否则收割完下一轮又补回来，来回拉锯**）。
- **收割** `distill.expire_units(idx, *, now=None) -> {"expired", "removed"}`：
  删 `units` 里 `src_id IN ('dst_'||hash, 'mcp_'||hash)`（**双投影都要删**），
  **不动 `distilled_memories`**（到期 ≠ 删除）。幂等、无过期条目时零写入。
  时间用 SQL 的 `strftime('%s','now')` / 显式 `now` 参数（可注入，便于测试）。
- **三个触发点**：`distill` 的 S3 前（紧挨 `reclaim_stale_projections` —— 同为"该退场但
  投影还留着"）／`mcp_server._save()` 提交后／`run_sync` 的**向量化之后**
  （`_vectorize_stage` 走摄取链路 `run_ingest_multi`，它只认源库、不知道 `expires_at`，
  会把过期条目**重新嵌回** `units` —— 放在它之前收拾等于没收拾）。
- **日志**：`memory.log` 新增第 7 个事件 `expire`（`now` / `expired` / `removed`），
  已登记 `docs/logging.md` §5.2；只在**真有删除**时写，否则每次 `memory_save` 刷噪声。
- **踩坑**：`test_mcp_server.py::test_memory_save_importance_commits` 原来用
  `idx.execute.call_args`（**最后一次**调用）断言 `UPDATE unit_values` —— 写入后顺带
  收割会让最后一次变成 `expire_units` 的 SELECT，于是假失败。改为 `call_args_list` +
  `any(...)`：它想守的是"有没有走 importance 分支"，不是"最后一次是什么"。

**实施记录（P1b-3，2026-12-13 完成）**：面板侧三件事 + 一个**生产库没迁移**的坑。

- **列**：`GET /api/memories` 每条加 `expires_at`（`0` = 永不过期）与派生 `expired`；
  表头「时间」后新增「过期」列（`—` / 日期 / 红色「已过期」），展开行也显示。
- **开关**：筛选栏「含过期」（`includeExpired=1`）默认关。**`stats.expired` 不受它影响**
  —— 否则不勾开关就永远不知道有东西到期了；角标挂在开关上，带红色计数。
- **动作**：`POST /api/memories/{mid}/expire`（`{"action":"clear"|"renew","days":N}`）。
  续期**从当前时刻**算（不叠加旧到期：早过期的按旧时间叠加仍是过去）；取消过期须二次确认；
  响应带 `needs_reproject`（`expire_units` 已删双投影，"声明回去"要等下次增量 / `sync` 补回）。
- **踩坑（真 bug，真实库实测抓到）**：面板对着生产库直接 500
  `sqlite3.OperationalError: no such column: m.expires_at` —— `expires_at` 是 P1b-1 才加的列，
  而生产 `session_rag.db` **从没跑过 `ensure_distill_schema`**；单测 fixture 显式建了列所以全绿。
  只读连接（`mode=ro`）**不能** ALTER，于是三个读点改为 `PRAGMA table_info` 探测
  `has_exp`：报表 / 详情缺列时把 TTL 字段降级成"永不过期"（`0` / `False`），
  `expire` 端点缺列给 **503 + 可执行提示**（"先跑一次增量或 `sync`"）而不是 500。
  守护：`tests/test_memories_api.py::test_memories_ttl_降级_索引库缺列时仍可读`。
  教训：**"新列"要么在读取前确保迁移，要么读取侧必须假设它不存在** —— 只读连接不能自理。

### 15.8 待拍板

1. 到期后是否**同时**退出 `feedback` 加权？建议：是 —— 否则被 👍 过的过期记忆会被正反馈反复续命，
   TTL 就失去意义（与 §3.4「命中只续命不改值」的边界要一起想）。
2. `ttl_days` 上限 3650 天够不够？建议：够 —— 再长等于永不过期，不如不传。
