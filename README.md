# AgentMemHub

统一提取你电脑上所有 AI Agent Harness 的对话历史 → 归一为**全量事件流**（含工具链、思维链、Shell 执行、代码补丁）→ 本地 SQLite 存储可搜索 → **记忆蒸馏**（LLM 离线提炼为结构化记忆）→ **内置记忆引擎 `agentmemhub.rag`**（向量化 + 混合召回 + 价值评分，进程内直调、无独立服务）→ 面板**左侧层级侧栏**浏览（数据：统一会话 · 记忆报表；知识库：浏览 · 运维 · 投喂；系统：设置——可编辑配置视图）。

**让任何 Agent 的会话经验，变成可检索、可迁移、可复用的统一记忆资产。**

## 界面一览

> 下列截图用**虚构演示数据**生成（[`scripts/make_demo_data.py`](scripts/make_demo_data.py) 造的「星轨笔记」示例库：
> 6 个会话 / 21 条记忆 / 11 篇知识库页 / 2 份投喂素材），**不含任何真实会话与配置**。
> 想自己看：跑该脚本后，用 `AGENTMEMHUB_CONFIG=demo/config.yaml` +
> `AGENTMEMHUB_LOG_DIR=demo/data/logs` 起一个独立端口（8090）。

**① 统一会话 · 会话列表** —— 左侧层级侧栏；Agent 徽章、事件数、更新时间与每行记忆/详情入口

![会话视图](docs/images/panel-conversations.png)

**② 记忆报表 · 记忆列表** —— 蒸馏终稿 ∪ MCP / 手动写入；筛选、排序、溯源、⭐ 加权、👍👎 反馈；侧栏另有检索、写入、健康、生命周期四个子页

![记忆报表](docs/images/panel-memories.png)

**③ 知识库 · 浏览** —— L2 蒸馏产物与外部投喂页面按域分组；侧栏另有运维 / 投喂

![知识库](docs/images/panel-wiki.png)

**④ 设置** —— 统一配置可直接编辑：行内改值写回原文件，保留原注释、做配置体检并标出环境变量覆盖；敏感值在服务端打码

![设置](docs/images/panel-settings.png)

> **v4.0.0（2026-12-23）**：4.0 稳定版 —— 采集链路可选、默认关闭
> （`ingest.enabled=false`，MCP 直写与 wiki 编译不受影响）；设置页配置可内联编辑；
> 记忆支持 `topic`、`source_project`、`ttl_days` 与 `supersedes`；面板改为左侧层级侧栏
> 与记忆五子页；同时完成身份列、归档/恢复、快照回滚、单飞行锁与投喂白名单等可靠性加固。
> 功能清单见下文 Roadmap 的 v4.0.0 小节，已知问题与待办见下文「4.0 已知问题与待办」。
>
> **v2.8（2026-10-24）**：MemOS 上游依赖**彻底移除** —— vendored `memOS/` 目录、
> `agentmemhub.memos` 模块、`/api/v1/import` 端点、`memos` 子命令、`memory_backend`
> 与 `memos.*` 配置键全部删除，**不再有回退开关**。
>
> **v2.7（2026-10-23）**：wiki 增量从「整会话重编」改为**页级增量** —— 会话分桶 +
> L2 只重编受影响的页 + 投影只算变化页，12 条新记忆的编译耗时从 ~50 分钟降到 ~4 分钟。
>
> **v2.0（2026-09-10）**：记忆后端从上游 MemOS 引擎切换为**自研内置引擎 `agentmemhub.rag`**
> ——进程内直调，**无独立服务、无端口、无守护进程**，由调用方进程直接加载。
> MCP 五工具与面板契约零改动（2026-10 又新增了 3 个投喂工具，原有五工具的签名与返回
> 一字未改）。召回机制与实测数据见 [docs/recall-fusion.md](docs/recall-fusion.md)。
>
> 更早的逐版变更见文末 [Roadmap](#roadmap)。

## 模型准备（首次使用必读）

记忆索引依赖**嵌入模型**将文本向量化。仓库**自带最轻量模型开箱即用**，更大模型按需下载：

| 模型 | 维度 | 体积 | 说明 |
|---|---|---|---|
| **bge-small-zh-v1.5** | 512 | ~23MB | **随仓库分发**，clone 即可用（默认启用） |
| bge-base-zh-v1.5 | 768 | ~99MB | 精度更高（召回 0.930 vs 0.887），按需下载 |

**下载更大模型**（可选，二选一后改 `agentmemhub.yaml` 的 `rag.active`）：

```bash
# 从 HuggingFace 镜像下载（默认走 hf-mirror）
uv run python scripts/fetch_model.py Xenova/bge-base-zh-v1.5

# 下载后在 agentmemhub.yaml 中把 rag.active 改为 bge-base-zh-v1.5
# （模型目录名即模型 id；下载脚本会自动登记到配置）
```

**换 active 模型的标准流程**（顺序错会出现"记忆搜不到"）：

1. 改 `agentmemhub.yaml` 的 `rag.active`（新模型须先登记进 `rag.models`）；
2. 重建向量：`uv run python -m agentmemhub.rag.cli reembed --model <新模型>`
   （只补缺失用 `uv run python -m agentmemhub rebuild --mode repair`）；
3. **重启常驻进程**（面板 / MCP server）——它们启动时加载配置，不重启将
   继续按旧模型写入，新记忆会落进另一张向量表、在召回侧"隐形"。

嫌换模型麻烦？把 `rag.write.order` 配成多模型（如 small + base），
写入时每个模型各存一份向量，任意 active 都能召回。

模型来源：[Xenova/bge-small-zh-v1.5](https://huggingface.co/Xenova/bge-small-zh-v1.5) ·
[Xenova/bge-base-zh-v1.5](https://huggingface.co/Xenova/bge-base-zh-v1.5)（均为量化 ONNX）。
网络受限时脚本自动回退代理；国内可加 `--base https://hf-mirror.com`。

## LLM 模型选型（记忆蒸馏 / Wiki 编译用）

上面是**嵌入模型**（负责检索）。蒸馏与 wiki 编译还要配一个**生成模型**（`llm` 段），
选型直接决定质量与成本：

| 模型 | 输入 / 输出（USD/百万 token） | 说明 |
|---|---|---|
| **`deepseek/deepseek-v4.1-flash`** ⭐ **当前采用** | 0.15 / 0.60（低谷） | **247 tok/s**（全表最快）；注意**峰谷计价**（国内工作时段翻倍）。2026-11-08 起作为主力：wiki 大批量编译场景实测**单次 8~52 秒**，而 mimo 单次 50~126 秒会撞 Cloudflare 网关的 100 秒上限 → 大面积 HTTP 524、细分降级（页面碎片化）。代价是输出单价高（¥8/M 高峰），一轮 9 域 334 页实测 ≈ **¥18.9** |
| `xiaomi/mimo-v2.6-flash` | 0.14 / 0.28 | 价格最低、输出详实（思维链占 24~37%），**适合蒸馏等单条短任务**；⚠️ **不适合 wiki 大批量编译**——单请求 50~126 秒贴 Cloudflare 超时线，实测细分大面积 524（详见下条"为什么换模型"）。出问题时可用 `repair_model` 补 JSON 遵从性 |
| `xiaomi/mimo-v2.5` | 0.14 / 0.28 | 同价**回退位**（已实测：真实成本≈deepseek 的一半）；新模型出问题时换回 |
| **`meituan/LongCat-2.0:free`** ⭐ **次选** | **免费**（100 请求/天） | 适合**放后台大批量、多次重跑**——同一批目标跑多轮取更优结果，零成本提质量 |
| `z-ai/glm-5.3-flash` | 0.15 / 0.50 | 官网 Intelligence **41.9**（全表最高），付费档质量优先 |
| `zai-org/GLM-5.2-Fast` | 3.00 / 10.25 | ⚠️ **"Fast"是高吞吐定位不是便宜**——比同厂 glm-5.3-flash 贵 20 倍，极易误选 |

> **为什么 2026-11-08 换掉 mimo**（实测记录）：`api.commandcode.ai` 走 Cloudflare，
> 源站 100 秒未响应即返回 **524**。mimo 在 wiki 的"域内细分/页面编译"这类大请求上
> 单次耗时 50~126 秒，正好贴着这条线 —— 结果是细分批次大面积失败、降级成
> "该批成员各自成页"，页面数从 334 涨到 526（聚合度被破坏）。同样的请求换
> deepseek 后 **0 次 524**。判断标准很简单：**长任务（wiki 编译）看单请求耗时是否
> 逼近网关超时线，而不是看单价**。蒸馏按条调用、单次短，仍可继续用 mimo。

免费档还有 `inclusionai/ling-3.0-flash-sante:free`（100 请求/天）与
`poolside/laguna-s-2.1-free`（**唯一无日限**）。**完整对标（含计费模式与三个坑）
见 [docs/model-selection.md](docs/model-selection.md)**。

配置位置：`agentmemhub.yaml` 的 `llm` 段；两级 wiki 编译**刻意不级联**
（`wiki.llm` 与 `wiki.l2.llm` 各自相对顶层覆盖，见 [docs/llm-wiki.md](docs/llm-wiki.md)）。

## 支持的 Agent

| Agent | 数据来源 | 格式 |
|---|---|---|
| **ZCode** | `~/.zcode/cli/db/db.sqlite` | SQLite |
| **OpenCode** | `~/.local/share/opencode/opencode.db` | SQLite |
| **Hermes** | `%LOCALAPPDATA%\hermes\state.db` | SQLite |
| **WorkBuddy** | `~/.workbuddy/workbuddy.db` + audit-log | SQLite + JSONL |
| **Qwen** | `~/.qwen/projects/*/chats/*.jsonl` | JSONL |
| **QoderCN** | `~/.qoder-cn/.../*.jsonl` | JSONL |
| **DSH** | `~/.dsh/sessions/*/session.jsonl.zstd` | zstd JSONL |
| **Trae (CN)** | `%APPDATA%\Trae CN\ModularData\ai-agent\` + `~/.trae-cn/` | Git 快照 + JSON + Markdown |

> **部分支持来源（最小可用）**：WorkBuddy 与 Trae 受源数据封闭限制，目前只能拿到
> **会话清单 + 局部数据**（WorkBuddy：Shell 命令审计；Trae：每轮代码变更 diff + SOLO
> 产物清单 + 项目记忆），**拿不到用户/助手的完整输入输出**——等待官方开放接口后补全。

## 项目架构
```
   ┌───────────────────────────── AgentMemHub（本项目） ─────────────────────────────┐
   │                                                                                 │
   │  采集层                        存储层                 消费层                     │
   │  ┌──────────────┐           ┌────────────┐     ┌────────────────────┐          │
   │  │ adapters/    │  ingest   │ SQLite 会话库│    │ CLI（23 个子命令）      │          │
   │  │ 8 个数据源     │ ────────▶│ (store.py) │     │ 控制台（start.bat）    │          │
   │  │ (sqlite/jsonl)│           │ events+fts │     │ Web 看板（/api/*）    │          │
   │  └──────────────┘           └─────┬──────┘     └────────┬───────────┘          │
   │                                  │                      │                      │
   │   记忆层   ┌──────────────────────┼──────────────────────┘                      │
   │            ▼                      ▼                                             │
   │      统一事件流        向量化 ingest（按长度分桶 + 多模型编排）                      │
   │            │                      │                                             │
   │            │                      ▼                                             │
   │            │             ┌──────────────────────────────────┐                   │
   │            │             │ 内置记忆引擎 agentmemhub/rag      │                   │
   │            └────────────▶│ units + vec_<model> + trigram FTS │                   │
   │          （检索/看板/导出）│ 六路通道 RRF 融合 + 价值评分       │                   │
   │                          └──────────────────────────────────┘                   │
   │                                                                                 │
   │   配置层：agentmemhub.yaml（全路径可配置）＋ 环境变量覆盖                           │
   └─────────────────────────────────────────────────────────────────────────────────┘
```

**目录结构**

```
AgentMemHub/
├── agentmemhub/                  # 核心包（40 个顶层模块 + adapters/ web/ rag/ feed/）
│   ├── cli.py / console.py       # 命令行入口 / 交互式控制台
│   ├── config.py / config_doc.py # 统一配置（YAML + 环境变量）/ 保注释的行扫描读取
│   ├── store.py + schema.sql     # SQLite 会话库（conversations/events/events_fts）
│   ├── watermarks.py             # 增量同步水位/变更集（delta）状态
│   ├── rag/                      # ★ 内置记忆引擎（v2.0）
│   │                             #   config/embedder/ingest/search/memstore/runtime
│   ├── rag_bridge.py             # ★ 引擎接缝：MCP/面板/cli 的统一调用入口
│   ├── distill.py / scoring.py   # 记忆蒸馏 / LLM 三轴评分（策略层）
│   ├── llm.py                    # LLM 接入（重试退避 / 总时长上限 / 沙箱熔断）
│   ├── wiki.py / wiki_index.py   # ★ LLM Wiki 两级编译 + 页面投影进召回面
│   ├── wiki_manifest.py          #   L1 输入清单（脏会话与增量判定的真源）
│   ├── wiki_pending.py           #   待更新记忆：软/硬删除 + 忽略与恢复
│   ├── wiki_triggers.py          #   离线触发器（时点/阈值/总闸，写 overrides 不改 yaml）
│   ├── llm_batch.py              # ★ 离线批处理（Batch API，官方价五折）
│   ├── batch_client.py           #   厂商 Batch 客户端（提交/轮询/取结果）
│   ├── batch_ops.py              #   CLI 与 HTTP 共用的动作层
│   ├── task_queue.py             #   通用惰性收割（开 DSH / 写记忆时顺手推进一次）
│   ├── wiki_batch.py             #   wiki 两级的离线批处理适配
│   ├── snapshot.py               # 快照与回滚（索引库 + wiki 产物目录）
│   ├── health.py                 # 记忆库一致性巡检（面板健康卡片/CLI/测试共用判据）
│   ├── failures.py               # ★ 长任务失败清单（分类/汇总/单独重跑，供 wiki 两级使用）
│   ├── logs.py / notify.py       # 事实流日志 / 通知推送（通道可插拔）
│   ├── mcp_server.py             # MCP 记忆网关（stdio / Streamable HTTP；含调用审计与 feed 投喂工具）
│   ├── mdmini.py                 # 面板用的极简 Markdown 渲染（先转义再套结构）
│   ├── export.py / sanitize.py   # 导出 / 内容脱敏
│   ├── feed/                     # ★ 外部投喂转译层（格式注册表 + 三段物料）
│   ├── adapters/                 # 8 个 Agent 数据源适配器（src_id/turn_key/注入识别）
│   ├── web/                      # FastAPI 记忆面板 + 前端 + /api/* 网关
│   └── engine_api.py           # 引擎运行时门面（/api/v1/* 端点派发到进程内 rag_bridge）
├── models/                       # 嵌入模型（自带 bge-small 开箱即用）
├── agentmemhub.yaml(.example)    # 统一配置（模型/分桶/召回/写入策略/LLM 等；本体 gitignore）
├── database/                     # 数据目录（gitignore）：采集库 + 索引库 + 水位 + 评分状态
├── scripts/                      # 工具脚本（仅列常用）
│   ├── fetch_model.py            #   下载更大嵌入模型并登记到配置
│   ├── check_eval_grounding.py   #   召回评测集落地校验
│   ├── sensitive_scan.py         #   推送前敏感信息扫描
│   ├── audit_frontend_api.py     #   路由 ↔ 前端调用对账（--used / --json）
│   ├── check_config_keys.py      #   僵尸配置键检测（定义了但没人读的键）
│   ├── web_verify.py             #   面板前后端接口联调自检（对运行中的服务）
│   ├── health_check.py           #   记忆库一致性巡检（与面板「记忆库健康」同判据）
│   ├── mcp_log.py                #   MCP 调用审计查询（logs/mcp.log 的读取端）
│   ├── wiki_compile.py           #   LLM Wiki 第一级：逐会话把零散记忆编译成页面
│   ├── wiki_aggregate.py         #   LLM Wiki 第二级：跨会话按主题聚合成实体页
│   ├── wiki_linkfix.py           #   wiki 链接修复（按合并关系重定向失效链接）
│   ├── sync_llm_from_dsh.py      #   从 DSH 配置同步 LLM 接入参数（密钥只写本地 yaml）
│   └── e2e/                      #   浏览器级端到端测试
├── eval/                         # 召回评测示例集（queries.example.yaml；私有集不入库）
├── tests/                        # pytest（1916 项通过 / 1 项条件跳过；112 个 test_*.py 文件）
├── docs/                         # 技术文档（架构全景/蒸馏/召回/wiki/模型选型/接口契约）
├── start.bat                     # 启动控制台（Windows）
├── ClearData.bat / ClearTest.bat # 清空数据 / 恢复干净测试环境
└── AGENTS.md / ARCHITECTURE.md   # 协作约定 / 架构说明
```

**接口文档**：对外接口（HTTP API / MCP 工具 / CLI）的完整契约见
**[docs/API.md](./docs/API.md)**；服务运行时还有交互式文档 `/api/docs`（Swagger UI）
与机器可读的 `/api/openapi.json`。

**数据流（三阶段闭环）**

1. **采集**：`ingest` 从各 Agent 的官方数据位置读取会话（路径可经 `agents.*` 配置覆盖），归一为全量事件流（含工具链/思维链/Shell/补丁，每事件带 `src_id`/`turn_key` 稳定锚与系统注入标记）写入本地 SQLite
2. **消费**：CLI/控制台/Web 看板检索、浏览、导出、管理会话——全部读本地库，不上传任何数据
3. **记忆**：开启采集时由 `sync` 把事件流向量化写入内置索引（按长度分桶批处理、多模型并发、`src_id` 幂等）；也可直接通过 MCP `memory_save` 或面板写入原子记忆 → 对话时经**六路通道**召回（向量 / 全文 / 标识符 / 多词短语 + 页面专属两路）融合命中

**派生层（只读，不改写上面三层）**

4. **编译**：`scripts/wiki_compile.py` 把蒸馏记忆**逐会话**编译成页面
   → `scripts/wiki_aggregate.py` **跨会话**聚合成主题实体页
   → `scripts/wiki_linkfix.py` 按合并关系修链接。
   产物是独立 markdown，**随时可全量重建**；RAG 与用户数据可以影响 wiki，
   **wiki 不会反向影响 RAG**。详见 [docs/llm-wiki.md](docs/llm-wiki.md)。

## 快速开始

> ⚠️ 4.0 起采集链路是**可选能力、默认关闭**（`ingest.enabled: false`）：`ingest` / `sync`
> 会打印提示并退出 0。下面方式 A / B 是「要导入历史会话」时的手动流程；不采集也可以直接
> 注册 MCP，用 `memory_save` 写入，或在面板「记忆报表 → 写入记忆」写入。要跑步骤 1、5
> 需先把 `ingest.enabled` 设为 `true`。

**方式 A — 控制台（推荐，新用户入口）**

```bash
# Windows 双击 start.bat，或命令行无参数直接进入菜单：
uv run python -m agentmemhub
```

菜单涵盖：提取入库 → 清洗数据 → **蒸馏记忆** → 写入记忆（向量化）→ 检索 → 看板启停 → 状态总览。
（自动评分入口已隐藏，见下方「命令行」表格备注）

**方式 B — 命令行**

```bash
# 1. 提取所有 Agent 并入库
uv run python -m agentmemhub ingest

# 2. 搜索（FTS5 英文 + 中文子串）
uv run python -m agentmemhub search "登录"

# 3. 查看某个会话（Markdown，含思维链+工具）
uv run python -m agentmemhub show zcode sess_xxxx

# 4. 导出全量（JSONL 每行一事件 / Markdown 可读）
uv run python -m agentmemhub export --format jsonl --out exports/
uv run python -m agentmemhub export --format markdown --out exports_md/

# 5. 写入记忆：采集 + 向量化（小模型先跑完即可检索，大模型后台并发补齐）
uv run python -m agentmemhub sync

# 6. LLM 批量评分（⚠️ 当前不生效：实测多为 neutral/全跳过；命令保留备查）
uv run python -m agentmemhub score
```

## 查询示例

```bash
# ---- 关键词搜索 ----
# 中文自动走 LIKE 子串匹配，英文/词组走 FTS5 全文索引
python -m agentmemhub search "登录"                        # 全部 8 个来源
python -m agentmemhub search "登录" --source zcode         # 只搜某个来源
python -m agentmemhub search "登录" --role tool            # 只搜工具事件
python -m agentmemhub search "登录" --role reasoning       # 只搜思维链
python -m agentmemhub search "登录" --limit 50             # 条数限制（默认 20）

# ---- 查看单个会话（Markdown，含思维链/工具/补丁渲染）----
python -m agentmemhub show zcode '<会话ID>'
python -m agentmemhub show opencode '<会话ID>'

# ---- 列出会话 ----
python -m agentmemhub list                        # 全部来源
python -m agentmemhub list --source hermes        # 只列某个来源
```

## 导出示例

```bash
# 导出为 JSONL：每个会话一个 <source>__<session_id>.jsonl，每行一个事件
python -m agentmemhub export --format jsonl --out exports/
# → exports/zcode__<会话ID>.jsonl, exports/opencode__<会话ID>.jsonl, ...

# 导出为 Markdown：人类可读，含 👤用户/💭思考/🔧工具/📝修改 渲染
python -m agentmemhub export --format markdown --out exports_md/
# → exports_md/zcode__<会话ID>.md, ...

# 只导出某个来源、指定输出目录
python -m agentmemhub export --format markdown --source zcode --out exports_zcode/

# 写入记忆索引（采集 + 向量化；小模型先跑完即可检索）
python -m agentmemhub sync
```

导出的 JSONL 每行就是一个标准事件：

```jsonc
{"role":"user","content":"帮我修复登录页面","time":1750000001}
{"role":"reasoning","content":"登录按钮没反应，先看代码","time":1750000002}
{"role":"tool","tool_name":"Bash","tool_input":{"command":"npm test"},"tool_output":"FAIL src/login.ts","tool_status":"completed","time":1750000003}
```

## 数据与文件存放位置

| 内容 | 默认位置 | 覆盖方式 |
|---|---|---|
| 数据目录（所有本地状态） | 项目内 `database/` | 环境变量 `AGENTMEM_HUB_DATA_DIR` 或 yaml `data_dir` |
| **采集库**（统一事件流） | `database/agentmemhub.db` | 环境变量 `AGENTMEMHUB_DB` |
| **记忆索引库**（向量 + 全文 + 评分） | `database/session_rag.db` | 随数据目录 |
| **投喂素材库**（原件快照 / 正文 / 发布页登记） | `database/materials.db` | 随数据目录 |
| 通知发送记录 | `database/notify.db` | 随数据目录 |
| 增量水位 / 评分记账 | `database/watermarks.json` · `scored_traces.json` | 随数据目录 |
| **wiki 产物**（L1 / L2 页面 + 逐页 json） | `exports/wiki_work/out_l1_mimo` · `out_l2_mimo` · `out_feed` | yaml `wiki.out_l1` / `wiki.out_l2` |
| 嵌入模型 | `models/` | 自带 bge-small；`scripts/fetch_model.py` 下载更多 |
| 导出目录 | `exports/` | `--out` 参数 |

> **默认数据已收进项目内 `database/`**（已 gitignore，随项目走，备份/整机迁移只需带走项目目录）。
> **从旧版 `~/.agentmemhub` 迁移**：把旧目录内容整体复制到 `database/` 即可
> （`agentmemhub.db` 连同 `-wal/-shm`、`scored_traces.json`、`config.json`）；
> 不迁移则视为全新环境，由增量 ingest 从各 Agent 源自动重建。

数据库三张核心表：

- `conversations` — 会话元数据（source / id / title / cwd / model / 时间）
- `events` — 全量事件流（role / content / tool / reasoning / patch / shell，含 `raw_json` 原始保底）
- `events_fts` — FTS5 全文索引（英文检索）

**记忆索引库**（`database/session_rag.db`，由内置引擎管理）：

- `units` — 记忆单元（消息级文本，模型无关；含 `turn_key` 轮次锚、`legacy_id` 旧系统别名与 `tags` 标签）
- `vec_<model>` — 每模型独立的向量表（sqlite-vec，维度建表时固定）
- `units_fts` — trigram 全文索引（中文友好，与标题列联合）
- `unit_values` / `unit_feedback` — 价值评分与反馈明细（引擎存值，打分策略在 Hub 侧）
- `memory_exclusions` — 位于采集库：记录哪些会话/轮次**不写入记忆**

> `exports/` 已加入 `.gitignore`，含真实对话的导出不会进入仓库。

## 编程访问（Python）

核心存储层可直接编程调用：

```python
from agentmemhub.store import Store

store = Store()                                  # 默认 <项目根>/database/agentmemhub.db
convs = store.list_conversations("zcode")        # 列出 zcode 的会话
events = store.get_events("zcode", "<session-id>")  # 读取某会话事件流
hits = store.search("登录", role="tool")          # 搜索工具事件
```

## 统一事件流（全量保留）

不丢弃工具链、思维链、Shell 执行、代码补丁——每行一个 JSON 事件：

```jsonc
{"role":"user","content":"帮我修复登录页面","time":1750000001}
{"role":"reasoning","content":"登录按钮没反应，先看代码","time":1750000002}
{"role":"tool","tool_name":"Bash","tool_input":{"command":"npm test"},"tool_output":"FAIL src/login.ts","tool_status":"completed","time":1750000003}
{"role":"assistant","content":"是事件监听器问题","model":"claude-x","time":1750000004}
{"role":"patch","patch_file":"src/login.ts","patch_diff":"@@ -12,3 +12,5 @@","time":1750000005}
```

每个事件保留 `raw_json`（各 Agent 原始 JSON）实现**无损保底**。

## 命令行

入口：`uv run python -m agentmemhub [--config-dir DIR] <命令> [参数]`；每个子命令都可加 `--help`。
全局 `--config-dir` 指定含 `agentmemhub.yaml` 的目录（等价 `AGENTMEMHUB_CONFIG_DIR`；优先级低于 `AGENTMEMHUB_CONFIG`、高于项目根默认配置）。
4.0 默认 `ingest.enabled: false`：只有要导入历史会话时才需开启采集；直接通过 MCP `memory_save` / 面板写入记忆不需要采集。

| 命令 | 说明 |
|---|---|
| `ingest [--source X] [--signature SIG] [--full]` | 提取全部/指定 adapter 并入库（默认按会话增量，`--full` 整源重建）。**默认关闭**：未设 `ingest.enabled: true` 时打印提示并退出 0 |
| `list [--source X]` | 列出会话 |
| `show <source> <id>` | 查看会话（Markdown，含思维链/工具/补丁） |
| `search <query> [--source X] [--role ROLE] [--limit N]` | 搜索事件正文（默认 20 条） |
| `export [--format jsonl\|markdown] [--source X] [--out DIR]` | 导出会话（默认 jsonl、`exports/`） |
| `stats` / `adapters` | 采集库统计 / 查看各 adapter 是否找到数据源 |
| `folders [--source X] [--limit N]` | 按文件夹统计各 Agent 会话数（默认 20） |
| `serve [--port P] [--db PATH] [--open\|--no-open]` | 启动本地 Web 面板（默认端口取 `web.port`，再退 8086；默认自动开浏览器） |
| `mcp [--http] [--bind HOST] [--port P]` | MCP 记忆网关：默认 stdio（Agent 拉起）；`--http` 为 Streamable HTTP 常驻（默认 127.0.0.1:9100；对外绑定须自行访问控制） |
| `sync [--source X] [--skip-vectorize] [--full]` | 可选采集链路：增量 ingest → 清洗 → 向量化入记忆索引。**默认关闭**：`ingest.enabled=false` 时打印提示并退出 0；默认增量只自动清**变更会话**；`--full`（以及 delta 缺失/超限回退）不自动清洗、`--skip-vectorize` 采集后立即返回，这两种情况需另跑 `clean --apply` |
| `clean [--source X] [--apply]` | 删除采集事件中的系统注入内容（默认只预览；`--apply` 重建 FTS/计数） |
| `score [--pending] [--limit N] [--dry-run] [--workers N] [--ids ID1,ID2] [--unscored-count] [--sync-episodes]` | LLM 批量评分（入口已从控制台/面板隐藏，命令保留备查；日常价值由蒸馏置信度、面板 👍/👎 与按需 `memory_score` 决定） |
| `rebuild [--mode repair]` | 给 `rag.write.order` 中每个模型补齐缺失向量；仅支持 `repair`。全量重嵌用 `uv run python -m agentmemhub.rag.cli reembed --model <模型id>` |
| `weight <ref> [--value V] [--clear]` | 查看/设置/清除手动加权（`ref` 为单条 `mcp_*` / `dst_*` / `unit:N`；`V` 须在 `(0,1]`，`0` 会被拒绝并提示走生命周期归档；`--clear` 清除） |
| `distill [--source X] [--only source:cid,...] [--limit N] [--dry-run]` | 把采集的会话蒸馏为结构化记忆（需 LLM；增量幂等，`--dry-run` 只预览） |
| `stale [--days 90] [--limit 200] [--json]` | 低价值记忆报表：创建满 N 天且最近 N 天零召回命中的记忆（只报告不删除；已归档/已加权不列出） |
| `conflicts [--from-wiki] [--scan] [--list] [--resolve ID --action superseded\|kept_both\|dismissed] [--reason 说明] [--status open\|superseded\|kept_both\|dismissed] [--limit N] [--reset] [--json]` | 冲突识别与处置：`--from-wiki` 解析页面标注，`--scan` 规则兜底；`--l2-dir DIR` 可覆盖 L2 目录。详见 [docs/memory-lifecycle.md](docs/memory-lifecycle.md) |
| `snapshot [--snapshot-action create\|list\|restore] [--reason R] [--snapshot-id ID] [--wiki-only\|--db-only]` | 索引库 + wiki 产物快照。`create/list/restore`，回滚必须指定现存 `--snapshot-id`；不再有 `force` 选项，由在线 backup 协调写入 |
| `memory-log [--limit N] [--event write\|read\|expire\|conflict_detected\|lifecycle_archive\|lifecycle_restore\|lifecycle_conflict_resolve] [--path mcp\|http\|distill\|cli\|unknown] [--grep 词] [--json]` | 查记忆操作事实流（默认 50 条，`--limit 0` 全部） |
| `llm-config [--json]` | 查看蒸馏/评分/Wiki 一级/二级最终生效的 LLM 配置与继承/覆盖来源 |
| `feed --action add\|list\|show\|retry\|retract\|forget\|lint\|formats\|scan\|batch [参数]` | 外部投喂转译层（与自有 wiki 并列，不进记忆）；`add` 支持路径或 `--stdin`，`scan`/`batch` 支持目录；`formats --set-formats .pdf,.docx` 改白名单。详见 [docs/modules/feed.md](docs/modules/feed.md) |
| `wiki --action failures\|retry --out DIR [--stage l1\|l2] [--src DIR_L1] [--workers N]` | 查看失败清单 / 定向补跑失败项（`retry --stage l2` 需 `--src`） |
| `wiki --action pending\|ignored\|drop\|restore [--ids a,b] [--mode soft\|hard] [--confirm] [--limit N]` | 待更新记忆的查看/软删/硬删/恢复；`drop --mode hard` 必须 `--confirm` |
| `wiki --action triggers [--set-batch on\|off]` / `trigger [--force]` / `align [--out DIR\|--l1 DIR --l2 DIR] [--db PATH]` / `update --l1 DIR --l2 DIR [--db PATH] [--workers N]` | 触发器状态与热改 / 手动检测 / 对齐审计（只读，可按单个目录或两级配置） / 增量更新（`--l1`、`--l2` 两个目录均必填） |
| `wiki --action backfill-manual` / `index-pages` | 历史 Agent 直写记忆回填蒸馏表（幂等） / 把 L2 页面投影进召回面 |
| `wiki --action full-run [--offline]` | 全量重跑：重新归域 + 全部域重编 + 覆盖写盘；`--offline` 临时走离线批次。耗时长且有成本，先确认产物和预算 |
| `wiki --action batch-status\|batch-run\|batch-cancel\|batch-resubmit [--deadline SEC]` | 离线批处理状态/推进/取消/重提；`batch-run` 默认不限等待（`--deadline 0`），自动收割另在常见入口触发。详见 [docs/modules/batch-offline.md](docs/modules/batch-offline.md) |

> 更完整的代码与 SQL 示例（按 Agent 查询、按文件夹跨 Agent 统计、会话角色分布、直连数据库等）见 **[docs/EXAMPLES.md](./docs/EXAMPLES.md)**。

## 增量同步架构

提取入库、清洗、推送、评分不再全量扫描——整条链路围绕一个**变更集（delta）**运转：

```text
adapter.list_sessions(轻量清单) ──对比──▶ 库内 updated_at
        │ 只重读变化会话（load(only_ids)）
        ▼
store.upsert_sessions（会话级 upsert，单事务，源端已删会话保留=历史保全）
        │ 变更集写入 <data_dir>/watermarks.json
        ▼
clean（只清变更会话的注入事件） → push（只构建/推送变更会话的 traces）
        │ 推送成功的 trace id 入 pending_score 队列
        ▼
score（增量优先：队列非空只评队列·定点读引擎库，队列空才全量筛未评——零无谓全表枚举）
```

**适配器三级增量策略**（新 adapter 按数据源能力自选层级，见 `adapters/base.py`）：

| 层级 | 机制 | 适用 |
|---|---|---|
| 会话级清单 | `list_sessions()` 只读 id/时间（单 SELECT / rglob+stat / 首行 peek），精确对比逐会话 | zcode、opencode、hermes、workbuddy(表)、qwen、qodercn、dsh(peek 首行) |
| 源级新鲜度 | `source_freshness()` 最大 mtime > 上次水位 → 整源重扫（force upsert），兜底清单看不见的变更 | workbuddy 审计日志追加 |
| 整源重扫 | 无轻量清单 → 整源 load，upsert 按 updated_at 幂等对比 | trae（快照 git 仓库，量小） |

**watermarks.json**（`<data_dir>/`，version 化，扩展点：新流水线阶段读 delta、登记自己的 `consumed` 时间戳即可接入）：

- `last_ingest.sources` — 每源上次同步水位（新鲜度信号对比基准）
- `delta.conversations` — 变更会话集 `[{source, id, status}]`；连续两次 ingest 之间下游未消费时自动合并防丢；超 `cap`(5000) 标记 `oversized`，下游该轮回退全量扫描（正确性优先）
- `pending_score` — 待评分 trace id 队列（评分入口**增量优先**消费：面板/控制台/`score`/`score --pending` 队列非空即只定点评这批，成功后出队、有失败整队列保留下次重试）。⚠️ **只有 `sync` 推送成功才会入队** —— 采集关闭（`ingest.enabled=false`）时它永远是空的，`score --pending` 因而无事可做、直接返回 0（这不是失败）。
- `consumed` — 各阶段消费水位；推送有失败批次时不标记，下次 sync 重试

水位文件缺失/损坏 = 无状态，下一次 ingest 仍可运行（对比基准是库本身），下游回退全量——**任何时候 `ingest --full` 都是逃生口**。

### 数据默认存放在项目内（database/）

可写数据（SQLite 库、watermarks、评分状态、托管 pid）默认落 `<项目根>/database/`
——随项目走，备份/整机迁移只需带走项目目录；`database/` 已 gitignore，严禁入库。
环境变量 `AGENTMEM_HUB_DATA_DIR` 或 yaml `data_dir` 仍可覆盖（测试隔离/自定义位置，
测试套件由 conftest 强制指向临时目录）。
`ClearData.bat Y` 一键清空应用数据重新开始（不动引擎与 Agent 源数据）；
旧版数据在 `~/.agentmemhub`，整体复制进 `database/` 即完成迁移。

## Agent 协作配置（装完必做）

记忆能力要真正用起来，需要三步配置。**只配 MCP 不配另两项，记忆不会自动沉淀**——
Agent 不会自觉保存，必须靠规则约束。

### 步骤 1：注册 MCP server（能力）

见下节「MCP 记忆网关 → 注册配置」。配好后 Agent 才能调用 `memory_save` / `memory_search`。

### 步骤 2：安装 save-memory Skill（流程）

```bash
git clone https://github.com/MerlinShieh/Agent-skill-save-memory.git   ~/.zcode/skills/save-memory          # ZCode；其他 Harness 放对应 skills 目录
```

Skill 定义**何时保存**（写入即完成，不自动评分——价值分由真实使用演化）。它不含存储实现，
强绑定本项目的 MCP 工具，无降级路径。

### 步骤 3：把记忆纪律写进 AGENTS.md（触发保障）⚠️ 最容易漏

Skill 的触发依赖模型自觉，长对话/高负载下**会漏触发**。必须把下面这条硬规则
加入**当前项目的 `AGENTS.md`** 或 **Harness 的全局指令文件**
（如 `~/.zcode/AGENTS.md`、`~/.config/opencode/AGENTS.md`、`~/.qwen/QWEN.md`）：

<!-- 下面这段复制到你的 AGENTS.md（标题层级按需调整） -->
    ## 记忆保存纪律（硬性规则）

    长期记忆存在本地记忆索引（AgentMemHub 内置引擎 agentmemhub.rag），
    通过 agentmemhub MCP 工具读写。任务收尾时自查：本次是否产出了可复用结论
    （问题解决步骤 / 踩坑解法 / 架构决策 / 关键配置变更）？命中必须：

    1. memory_stats 探活——不可用时告知用户检查索引与模型；直接 memory_save 会自动
       初始化新索引；要从历史会话建索引，需先把 agentmemhub.yaml 的 ingest.enabled
       设为 true 再运行 uv run python -m agentmemhub sync（内置引擎无守护进程），不硬写；
    2. memory_save 写入自包含结论（背景一句话 + 结论/做法）；
    3. 写入后不自动评分——价值分由真实使用演化（面板 👍/👎，或按需 memory_score）。

    ⚠️ 只写 Agent 自己的本地会话记忆不算完成——必须落到记忆索引。
    需要历史经验时主动 memory_search，与保存流程互相独立。

> **本项目仓库内已含 `AGENTS.md`**（见根目录），可直接参考；跨项目使用时把上面这段
> 复制到你自己的项目或全局指令文件。
>
> **为什么必须做这步**：没有这条规则，Skill 只是"能力"而非"义务"，
> 会在最需要它的时候被遗忘——这是实践中反复验证的结论。

## MCP 记忆网关（实时记忆读写）

把内置记忆引擎（`agentmemhub.rag`）的语义检索/写入包装成 **MCP server**，挂在 ZCode / OpenCode /
Claude Code 等支持 MCP 的 Agent harness 上——模型在会话进行中即可检索历史记忆、
主动保存值得长期保留的结论。与可选的离线采集/蒸馏链路互补：MCP 直写不依赖采集开关。
**⚠️ 本网关必须与 [save-memory Skill](https://github.com/MerlinShieh/Agent-skill-save-memory)
配套安装**（触发纪律所在，见下文「必装组件」），只配 MCP 不装 Skill 不算接入完成。

| 工具 | 说明 |
|---|---|
| `memory_search(query, topK?, origin?, note?)` | 语义检索历史记忆（六路通道融合），返回命中条目（带**层级与来源**标注）+ 注入上下文 |
| `memory_recent(limit?, note?)` | 最近写入的记忆时间线，快速了解近期积累（`limit` 默认 8、最大 30） |
| `memory_stats(note?)` | 记忆引擎可用性 / 记忆总量 / 嵌入模型与 LLM 评分可用性 |
| `memory_save(content, importance?, tags?, type?, topic?, supersedes?, source_session_id?, source_project?, ttl_days?, note?)` | 写一条记忆。`importance` 为可选档位（`high`/`normal`/`low` → 初始价值 0.8/0.6/0.4，**不传即 normal**），由 Agent 用当前推理直接判断，**无需外挂评分模型**；`tags` 为可选标签数组（面板筛选/溯源用，引擎纯透传）；`type` 为可选记忆类型（`decision`/`fact`/`preference`/`lesson`，**不传即 fact**）；`topic` 为可选主题（≤32 字）；`supersedes` 为被取代旧记忆的数字 id（写入后落成 `agent_declared` 冲突）；`ttl_days` 为可选过期天数（0=永不过期；到期退出召回与 wiki 编译输入，账本不删，可续期/取消）；`source_session_id` 为可选**来源会话**（`dsh:<会话ID>`，也接受裸 ID 自动补 `dsh:` 前缀，其它 harness 用 `<harness>:<id>`），**只做溯源、不参与分组与召回**——不传时服务端自动推断（扫 `~/.dsh/sessions/*/` 取最近活跃会话），推断不出就留空，**留空完全正常**；⚠️ **不要为了让 Agent 填它专门多跑一次 shell**（DSH 单次 shell 约 3.3 秒，而 `memory_save` 本身中位才 5.9 秒）。`source_project` 为可选**项目**（决定记忆归入哪个桶 = wiki L1 的编译单位），可给工作目录路径 / `--D-…--` 编码 / 逻辑名；不传先推断当前工作区、再回退按日分桶。即时入库并补向量，写后验证 imported，失败明确报错不伪装 |
| `memory_score(trace_id, polarity, note?)` | 按需对任意一条记忆打分（反馈 → 引擎即时重算 value/priority；**写后即评流程已废除**，仅用户明确要求评分/加权时使用）|
| `feed_add(input?, value, filename?, encoding?, kind?, force?, dry_run?, note?)` | 投喂外部素材为知识库页面（`path`/`url`/`data`/`text` 四形态；不依赖记忆引擎） |
| `feed_list(status?, low_quality?, limit?, note?)` | 列出已投喂素材（可按状态/低质量筛，默认 20、最大 200） |
| `feed_status(doc_id?, note?)` | 投喂素材库健康快照；给 `doc_id` 查看单条详情 |

> 表中 `note?` 是这八个工具共有的**可选**参数：写一句话**操作意图**（例：`note="排查用户说的召回异常"`）。
> 它只进审计日志 `logs/mcp.log`，不参与检索与存储——调用本身由服务端自动记录，`note` 补充的是"**为什么**"。
> 查询日志：`python scripts/mcp_log.py [--tool X] [--failed] [--grep 词]`。

```bash
# 0. 新环境无需先采集：首次 memory_save 会初始化索引并写入。
#    若要导入历史会话，先在 agentmemhub.yaml 设 ingest.enabled: true，再运行：
uv run python -m agentmemhub sync

# 用法一：本地个人（stdio，Agent 拉起子进程）——见下方「注册配置」
# 用法二：团队共享（Streamable HTTP，一台机器常驻网关）：
uv run python -m agentmemhub mcp --http --bind 0.0.0.0 --port 9100

# 验证：在 Agent 会话里调用 memory_stats / memory_search
```

### 注册配置（两种传输的 MCP 配置直接贴这里）

> ⚠️ **记得把下方 `<项目根>` 替换为你机器上的实际路径**（例如 `D:/path/to/AgentMemHub`）。
> 不要用 `uv run python`——MCP 子进程在项目目录之外启动时会解析到错误的 python（No module named agentmemhub）。
> `command` 按平台取 venv 解释器：Windows 是 `<项目根>/.venv/Scripts/python.exe`，
> macOS / Linux 是 `<项目根>/.venv/bin/python`（下面 JSON 以 Windows 为例）。
> ZCode 写在 `mcp.json` 的 `mcpServers` 段；OpenCode 写在 `opencode.json` 的 `mcp` 段（模板另见 [docs/mcp-register.example.json](./docs/mcp-register.example.json)）。

**A. 本地个人（stdio）**

```json
{
  "mcpServers": {
    "agentmemhub": {
      "type": "stdio",
      "command": "<项目根>/.venv/Scripts/python.exe",
      "args": ["-m", "agentmemhub", "mcp"],
      "env": {}
    }
  }
}
```

OpenCode 对应写法（含裸命令备选：`pip install -e .` 后把 `.venv/Scripts` 加入 PATH，command 直接用 `agentmemhub-mcp`）：

```json
{
  "mcp": {
    "agentmemhub": {
      "type": "stdio",
      "command": "<项目根>/.venv/Scripts/python.exe",
      "args": ["-m", "agentmemhub", "mcp"],
      "enabled": true
    }
  }
}
```

**B. 团队共享（Streamable HTTP）**

服务端先常驻：`python -m agentmemhub mcp --http --bind 0.0.0.0 --port 9100`（默认只监听 127.0.0.1，开放局域网需显式 `--bind 0.0.0.0` 并自行做好访问控制）。客户端注册：

```json
{
  "mcpServers": {
    "agentmemhub": {
      "type": "http",
      "url": "http://<服务器IP或hostname>:9100/mcp"
    }
  }
}
```

> 两种传输的工具完全一致：五个记忆工具（`memory_search` / `memory_recent` / `memory_stats` / `memory_save` / `memory_score`）+ 三个投喂工具（`feed_add` / `feed_list` / `feed_status`），按场景选一种即可。

### ⚠️ 必装组件：save-memory Skill（与本项目强绑定）

MCP 网关只提供「做得到」（执行层工具），**不解决「何时必须做」**——Agent 主动保存记忆的
触发纪律（写入即完成、不自动评分；价值分由真实使用演化）由独立 Skill 仓库承载：

> **https://github.com/MerlinShieh/Agent-skill-save-memory**

该 Skill 是本记忆链路的**必装组件**（不装则模型保存记忆行为不可靠：会漏掉应当保存的长期结论，
本项目实测踩过）。完整启用需要三件套，缺一不可：

1. **MCP 服务**（执行层，本仓库）——按下方「注册配置」接入 harness；
2. **save-memory Skill**（行为协议层）——克隆到当前 harness 的 skills 目录：
   ```bash
   # ZCode
   git clone https://github.com/MerlinShieh/Agent-skill-save-memory ~/.zcode/skills/save-memory
   # OpenCode（或 ~/.agents/skills/）
   git clone https://github.com/MerlinShieh/Agent-skill-save-memory ~/.config/opencode/skills/save-memory
   ```
3. **AGENTS.md 硬规则**（触发保障）——把 SKILL.md「生效前提」中的规则原文粘贴进项目
   `AGENTS.md` 或 harness 全局指令文件（如 `~/.zcode/AGENTS.md`）。

三层边界：**AGENTS.md 管「必须做」、SKILL.md 管「怎么做」、MCP 管「做得到」**。
Skill 与 MCP 强绑定、无降级路径——MCP 不可用时 Skill 会明确提醒配置而非改用别的方式保存。

设计要点：

- **引擎由调用方进程加载**（v2.0 起进程内直调，无独立服务、无端口、无鉴权）；
  调用方经进程内门面访问 `rag_bridge`，不需要启动或登录任何引擎进程；索引/模型不可用时返回明确错误
- **协议层与传输层分离**：stdio 零新依赖；Streamable HTTP 复用 web 依赖
  （fastapi/uvicorn），`POST /mcp` 单端点（GET 405、DELETE 结束会话），
  兼容 MCP 2024-11-05 / 2025-06-18
- 记忆写入直接落本地索引库与蒸馏账本（`memory_save`）；不经过独立 HTTP 服务，也没有账号密码

## 数据模型

**采集库**（`database/agentmemhub.db`）：

- **conversations**：会话元数据（source/id/title/cwd/model/时间/signature，另含
  `session_uid` 全局递增会话 ID 与 `title_custom` 用户改标题标记）
- **events**：全量事件流（role/content/tool/reasoning/patch/shell/raw_json）
- **events_fts**：FTS5 全文索引（英文走 FTS，中文子串走 LIKE 兜底）
- **memory_exclusions**：会话/轮次级「不写入记忆」标记（仅 HTTP API 可用；CLI/MCP 不提供入口）
- **deleted_conversations**：删除墓碑（防 ingest 回灌，保住 uid 与标题资产）

**索引库**（`database/session_rag.db`）：

- **units**：原子记忆文本（模型无关）。`src_id` 前缀区分来源：`dst_<hash>` = 蒸馏投影、
  `mcp_<hash>` = Agent 直写、`wiki_<hash>` = 知识页投影；`memory_hash` 是跨双投影的
  规范内容身份（归档/恢复/TTL 按它匹配，不再靠前缀猜）
- **vec_<model> / units_fts**：**每个模型一张向量表**（`sqlite-vec`，换模型不互相污染，
  表名由模型 id 推出）+ trigram 全文索引
- **unit_values / unit_feedback**：价值分（`manual_value` = 用户 ⭐ 锁定值）与反馈记录
- **distilled_memories**：蒸馏终稿（type/topic/content/confidence/status + 完整溯源 +
  `expires_at` 到期时刻）；`memory_conflicts` 记录冲突与取代处置
- **distill_hashes**：蒸馏幂等锚（切片/合并级内容哈希 + 提示词版本）

详见 [ARCHITECTURE.md](./ARCHITECTURE.md) 与 [docs/memory-distillation.md](docs/memory-distillation.md)。

## 记忆引擎管理（内置 agentmemhub.rag）

**v2.0 起记忆引擎内置于本项目**（`agentmemhub/rag/`），进程内直调：
**无独立服务、无端口、无守护进程、无鉴权**。启动面板即可使用；新环境首次 `memory_save` 会初始化索引。
`sync` 只负责在开启采集后导入历史会话，默认关闭时不会建立索引。

```
AgentMemHub/
├── agentmemhub/
│   ├── rag/                     ← 内置记忆引擎（向量化 / 混合召回 / 价值评分）
│   └── rag_bridge.py            ← 引擎接缝：以原 MemOS 端点语义实现进程内调用
├── database/                    ← 采集库 agentmemhub.db + 索引库 session_rag.db
├── models/                      ← 嵌入模型（自带 bge-small；更大模型按需下载）
└── agentmemhub.yaml             ← 统一配置（模型/分桶/召回/写入策略/LLM 等）
```

常用操作（4.0 默认不采集；下面 `sync` 只用于已开启 `ingest.enabled: true` 的历史会话导入）：

```bash
uv run python -m agentmemhub serve       # 启动记忆面板 http://127.0.0.1:8086（默认自动开浏览器）
uv run python -m agentmemhub score       # LLM 批量评分（⚠️ 当前不生效，见命令行表格备注）
uv run python -m agentmemhub stats       # 采集库的会话/事件总数（来自 agentmemhub.db，不是向量索引）
```

要点：

- **"启动引擎"这个概念没有了**：内置引擎由调用方进程加载，不需要也不能"启停服务"。
  新环境直接 `memory_save` 就会初始化并写入索引；要把历史会话批量导入时才开启
  `ingest.enabled: true` 再跑 `sync`。面板/CLI/MCP 各自在进程内加载引擎。
- **多模型写入**：`agentmemhub.yaml` 的 `rag.write.order` 支持多模型。
  默认策略是**小模型先跑完即可检索**（bge-small 约 3 分钟完成全量），
  高精度模型在后台子进程并发补齐，完成后自动生效。
- **性能优化**：批量嵌入按**文本长度分桶**，避免短文本被长文本 padding 拖累
  （实测 bge-base 从 5.26 → 26 条/秒，全量 51 分钟 → 11.6 分钟）。
- **没有回退开关了**：MemOS 上游已于 2026-10-24 彻底移除（vendored 目录、模块、
  导入端点、`memos` 子命令、`memory_backend` 配置键全删）。`agentmemhub/engine_api.py`
  名字保留，但它现在只是**进程内引擎的运行时门面**（把 MemOS 时代的 `/api/v1/*`
  端点语义派发到 `rag_bridge`），没有守护进程可启停。

## 记忆蒸馏（把会话提炼为结构化记忆）

离线把原始会话**去噪提炼**为结构化记忆（决策 decision / 事实 fact / 偏好 preference /
教训 lesson），是检索质量的来源。四个使用入口：

| 入口 | 方式 |
|---|---|
| Python | `from agentmemhub.distill import run_distill; run_distill(settings)` |
| CLI | `uv run python -m agentmemhub distill [--source X] [--limit N] [--dry-run]` |
| 控制台 | `start.bat` → `[3] 蒸馏记忆` |
| 面板 | 「统一会话 → 蒸馏记忆」子页 →「开始蒸馏」按钮（后台任务 + 进度条，跨页可见） |

流程（五阶段，全本地）：

```
S0 切片      固定轮数窗口（默认 16 轮）+ 话题边界细化 —— 追加新对话时
             已满窗口的历史切片逐字不变（增量稳定，不反复重蒸）
S1 段级蒸馏  LLM 逐片提炼 → 结构化 JSON（脱敏；丢弃寒暄与过程叙述）
S2 合并沉淀  同会话多片再合并去重（层级合并，批次化防超上下文）
S3 跨会话去重 与既有记忆向量近邻 → 三档标记 new / similar / duplicate
S4 投影      新/相似条目写入 units（role='distilled'）→ 立即可被召回
```

要点：

- **幂等**：切片级与合并级都按「内容哈希 + 提示词版本」判重，重复执行自动跳过；
  已蒸馏会话追加新内容时只蒸新增切片，再与历史终稿重新合并
- **脱敏**：prompt 层要求忽略凭据类内容 + 正则兜底（`agentmemhub/sanitize.py`）
- **fail-open**：单切片失败只计数不中断、不登记哈希，重跑自动补齐
- **结果隔离**：蒸馏产物只存在于索引库（`distilled_memories` + 投影 units），
  不影响采集库原文；排除（`memory_exclusions`）与删除会同步作用于投影
- **权重**：蒸馏来源初始分 0.3（Agent 主动写入 0.6），可被 👍👎 反馈与
  ⭐ 手动加权（锁定后不衰减）覆盖

LLM 接入（`agentmemhub.yaml` 的 `llm` 段；也可用 `scripts/sync_llm_from_zcode.py`
从 ZCode 客户端配置一键同步，密钥只写入 gitignore 的本地配置）：

```yaml
llm:
  endpoint: "https://api.deepseek.com/chat/completions"   # OpenAI 兼容端点
  api_key: ""                    # 只写入 agentmemhub.yaml（已 gitignore），不入库
  model: "deepseek-v4-flash"
  headers:                       # 可选：provider 特定请求头
    User-Agent: "AgentMemHub/1.0"
```

## LLM Wiki（把碎片记忆编译成可读知识库）

RAG 之外的第二条路径。RAG 在查询时从原始碎片检索，**每次重新推导、无累积**，
优化的是「能不能捞到」；LLM Wiki 把已经沉淀的结论**编译**成结构化、互相链接的
markdown 页面，人和 Agent 都能直接读，优化的是「有没有结构」。

两层是**单向**关系：原始记忆可以影响 wiki，**wiki 不会反向影响 RAG**。

```
N 条蒸馏记忆
      │
      ├─ 第一级  scripts/wiki_compile.py    逐会话编译   → 每会话若干页（json + md）
      │                                      压缩比约 1.7:1
      └─ 第二级  scripts/wiki_aggregate.py  跨会话聚合   → 主题实体页
```

两级都**只读运行**：打开索引库副本、产出独立 markdown、不写任何数据表。

### 第一级：会话内编译

```bash
uv run python scripts/wiki_compile.py --list                    # 列出候选会话
uv run python scripts/wiki_compile.py --all --out DIR \
    --index-db database/session_rag.db --workers 8              # 全量
uv run python scripts/wiki_compile.py --source X --conversation-id Y --out DIR
```

先让 LLM 把会话内的记忆**按主题分组**（没有现成的分组键可用：`topic` 几乎唯一、
`slice_key` 是会话级的），再逐组编译成页面。长会话强制走两段式——推理模型的
**思维链计入 `max_tokens`**，一次喂 45 条记忆会在 32K 上限处被截断。

支撑断点续跑：已有产出的会话自动跳过，失败不中断整批。

### 第二级：跨会话聚合

```bash
# 只归域（便宜，先看域表质量）
uv run python scripts/wiki_aggregate.py --src 一级产出目录 --out DIR \
    --db database/session_rag.db --stage domains
# 单域试跑
uv run python scripts/wiki_aggregate.py --src ... --out DIR --db ... --domain DSH
```

三阶段：**归域**（几百个标题 → 主题域）→ **域内细分**（决定哪几页合并成一页）→
**重新编译**（把同一主题散在多个会话里的页面重写成一篇，不是拼接）。

第一级的页面按**会话**切，所以同一主题会散成好几页（`AgentMemHub` 一个实体就散在
十几个会话、几十个标题里）；第二级按**主题**合回来，这才是真正的收敛点。

> 第二级会把正文里的会话内序号引用提升成**全局记忆编号** `[m123]`——
> 聚合后编号不冲突，且直接可追溯回 `distilled_memories`。

详见 [docs/llm-wiki.md](docs/llm-wiki.md)。

### 配置：两级刻意不级联

```yaml
wiki:
  llm:                    # 第一级（继承顶层 llm，只覆盖差异）
    thinking: "disabled"  # DeepSeek 官方支持彻底关推理
  l2:
    llm:                  # 第二级：**同样继承顶层 llm**，刻意跳过 wiki.llm
      reasoning_effort: "low"
      timeout: 900        # 默认 60s 对"输入几万字符"的调用必然读超时
      max_total_seconds: 600   # 单次调用"总时长"硬上限 —— socket 超时管不住
                               # "一直有数据在来但整体极慢"（实测有人 975 秒才返回）
```

级联继承会让第一级换 provider 时连带改掉第二级——实测踩过：第一级切到
DeepSeek 官方关推理后，第二级因此丢掉了 Command Code 的凭据。

## 统一配置

所有路径/端口默认采用官方默认；需要覆盖时创建 `agentmemhub.yaml`（模板见 `agentmemhub.yaml.example`）。优先级：环境变量 > 配置文件 > 内置默认。

```yaml
data_dir: database                    # 本地状态根目录（采集库/索引/水位/评分）
db_path: ""                           # 采集库 SQLite（留空 = <data_dir>/agentmemhub.db）
ingest:
  enabled: false                      # 4.0 默认关闭采集；需要导入历史会话时改 true

rag:
  active: bge-small-zh-v1.5           # 检索用模型（随仓库分发，开箱即用）
  write:
    # 多模型写入（真正生效）：逐模型各存一份向量——换 active 后旧记忆不会
    # 因向量在另一张表而在召回侧隐形；代价是写入耗时随模型数增加
    order: [bge-small-zh-v1.5]        # 向量化顺序；可加更多模型
    fast_first: true                  # 首个模型完成即返回可检索，其余后台并发
    background_hint: "高精度模型正在后台向量化，稍后自动生效"
  embed:
    batch_size: 32
    bucketing: true                   # 按文本长度分桶批处理（性能关键）
    bucket_caps: [64, 128, 256, 384]  # 分桶边界（字符）
  retrieval:
    # 多模型召回融合（真正生效，2026-09-11 起）：逐模型向量路 + RRF；
    # 同门模型重叠度高，扩展前先评测
    models: [bge-small-zh-v1.5]
    # 召回严格度档位 1~5（1 最严格 … 5 最宽松，默认 3「均衡」）。
    # **一条刻度统一给出**：候选宽度 / 相对阈值 / 终审阈值 / 页面席位 /
    # 字面兜底席 / 证据门槛线 —— 不要再分别去配 candidate_k / threshold_floor
    # 那些单项（它们已由档位决定，见 docs/data-architecture.md §4.3/§13）。
    recall_level: 3
    # 按调用方细分档位（与 logs.files 同一模式：不配则回落上面的全局值）：
    #   mcp=Agent 自动召回（求"少而准"）/ panel=面板查询（求"不遗漏"）
    #   cli=命令行 / eval=召回评测
    # callers:
    #   mcp: 3
    #   panel: 4
  models:                             # 模型注册表（新增模型在此登记）
    bge-small-zh-v1.5:
      path: models/bge-small-zh-v1.5
      dim: 512
      pooling: cls
      quantized: true
      maxTokens: 512

agents:
  zcode: ""                           # 各 harness 会话位置；留空=官方默认自动发现
  hermes: ""
web:
  port: 8086

llm:                                  # 蒸馏与评分共用（OpenAI 兼容端点；按实际服务商填写）
  endpoint: ""                        # 例：https://api.deepseek.com/chat/completions
  api_key: ""                         # 只写入本地 agentmemhub.yaml（gitignore）
  model: ""                           # 填服务商实际模型 id，如 deepseek-v4.1-flash
  headers: {}                         # 可选：provider 特定请求头

distillation:                         # 记忆蒸馏全部可调（不硬编码）
  enabled: true
  prompt_ver: null                    # 留空=跟随代码内版本（改提示词自动重蒸）
  direct_bucket: daily                # 无法识别 source_project 时的兜底：按天分桶；
                                      # 识别到项目则优先归入项目桶（见 docs/project-buckets.md）
  slice: {max_turns: 16, max_chars: 24000, topic_boundary: true}
  merge: {enabled: true, max_chars: 8000, max_rounds: 6}
  dedup: {cosine_duplicate: 0.92, cosine_similar: 0.80}
  sanitize: {enabled: true}
  runtime: {max_concurrent: 4, timeout: 60}
  # llm: {}                           # 可选：蒸馏单独覆盖顶层 llm（继承+合并）
```

相对路径相对项目根解析，`~` 展开为用户目录。

### 配置的「继承」有四种形态（改配置前必读）

同一个键可能**被上层决定**，也可能**覆盖**上层 —— 机制不止一种，不弄清容易写出
"配了不生效"或"覆盖范围超出预期"的配置。完整说明（含检查清单）见
[docs/data-architecture.md §13](docs/data-architecture.md)。

| 机制 | 例子 | 覆盖项写在哪 |
|---|---|---|
| **内置默认 < 配置文件** | `DEFAULT_WIKI` → `wiki` 段 | —（不配即用默认） |
| **集中式细分覆盖** | `logs.rotate` < `logs.files.<日志名>` | 集中在同名键下 |
| | `rag.retrieval.recall_level` < `rag.retrieval.callers.<调用方>` | 同上 |
| **就地覆盖** | `llm` < `wiki.llm` / `distillation.llm` / `wiki.l2.llm` | 分散在各使用段 |
| **三层**（仅页面策略） | 内置默认 < **档位** < `rag.retrieval.page.*` | — |

**"某个调用方到底在用哪份 LLM 配置"看不出来时**：

```bash
uv run python -m agentmemhub llm-config          # 生效配置 + 继承/覆盖标注
uv run python -m agentmemhub llm-config --json   # 机器读
```

**加/改配置键之后**跑一次 `uv run python scripts/check_config_keys.py` —— 查"定义了
却没有任何读取点"的**僵尸键**（本项目踩过三次：`wiki.single_shot_max`、
`wiki.workers`、`wiki.l2.*`，共同特征是**配置值恰好等于代码里硬编码的默认值**，
所以既不报错、也不让测试变红）。

> ⚠️ 该脚本是**启发式**：按"键名在代码里出现过"判定，**不保证真的从 yaml 读**。
> 例：`rag.retrieval.candidate_k` 在代码里出现过（档位展开的 profile 有同名字段），
> 但 yaml 里配它**不生效** —— 那类要人工复核（见 §13 检查清单）。

## 技术文档

按"想知道什么"索引（架构细节一律以第一份为准）：

| 文档 | 内容 |
|---|---|
| **[docs/data-architecture.md](docs/data-architecture.md)** | **架构全景（权威）**：三层数据模型、表矩阵、ID 锚体系、六路召回与准入、价值体系、快照回滚、运维速查、演进时间线 |
| [docs/branch-milestones.md](docs/branch-milestones.md) | **分支里程碑时间线**：四个大里程碑做了什么 + 即将做的事（Roadmap） |
| [docs/memory-deletion.md](docs/memory-deletion.md) | **记忆软删除与 wiki 引用状态（设计基准）**：数据模型、接口、召回行为、环境安全（**待实施**） |
| [ARCHITECTURE.md](./ARCHITECTURE.md) | 代码结构与模块职责（速览） |
| [docs/recall-fusion.md](docs/recall-fusion.md) | 多路召回融合的机制、算法与评测数据 |
| [docs/memory-distillation.md](docs/memory-distillation.md) | 记忆蒸馏：切片 / 合并 / 去重 / 投影全流程 |
| [docs/llm-wiki.md](docs/llm-wiki.md) | LLM Wiki 两级编译、增量更新、触发器、失败兜底与格式修复 |
| [docs/batch-offline-plan.md](docs/batch-offline-plan.md) | **离线批处理（Batch API）接入计划**：决策记录 D1–D6、三段式流水线状态机、里程碑追踪与风险清单（**M0–M6 全部完成**，2026-10-04 收尾：真凭据四轮实测、假 uploader e2e 已固化、`repair_model` 兜底已接） |
| [docs/model-selection.md](docs/model-selection.md) | LLM 模型选型与定价（含免费档与跑批注意事项） |
| [docs/API.md](docs/API.md) | 对外契约：HTTP / MCP / CLI（含错误语义与长任务约定） |
| [docs/project-buckets.md](docs/project-buckets.md) | **项目分桶**：MCP 记忆为何按「项目」而非「按日」归组、DSH 编码规则、历史迁移做法与踩坑 |
| [docs/EXAMPLES.md](docs/EXAMPLES.md) | SQL / CLI / Python 查询示例 |
| [docs/branch-divergence.md](docs/branch-divergence.md) | **历史归档**：`feat/llm-wiki` 相对 `main` 的差异记录（该分支已于 2026-10-23 删除，内容全部并入 `feat/kb-ui`，删除前打了 tag `llm-wiki-done` = `d5dd4f4`） |

服务运行时另有交互式接口文档 `/api/docs`（Swagger UI）。

## 模块地图（改代码用）

上面的技术文档按"想知道什么"索引；这里是按**职责域**的代码地图，
每份固定六小节（职责边界 / 对外入口 / 数据流与不变量 / 配置项 / 调试与排障 / 测试在哪）。
**不逐文件写 README**（几十份必然与实现漂移），按域合并。

| 职责域 | 代码 | 模块文档 | 状态 |
|---|---|---|---|
| LLM Wiki 编译链 | `wiki.py`、`wiki_index.py`、`wiki_manifest.py`、`wiki_pending.py`、`wiki_triggers.py`、`scripts/wiki_*.py`、`obsidian.py` | [docs/modules/wiki.md](docs/modules/wiki.md) | 已写 |
| 配置体系 | `config.py`、`config_doc.py`、`scripts/check_config_keys.py`、`scripts/sync_llm_*.py` | [docs/modules/config.md](docs/modules/config.md) | 已写 |
| 日志与可观测性 | `logs.py`、`failures.py`、`snapshot.py`、`notify.py` | [docs/logging.md](docs/logging.md)（**事件字典 + 排查剧本**） | 已写 |
| 离线批处理（Batch API） | `llm_batch.py`、`batch_client.py`、`wiki_batch.py`、`task_queue.py`（通用惰性收割）、`batch_ops.py`（CLI/HTTP 共用动作层） | [docs/modules/batch-offline.md](docs/modules/batch-offline.md) | 已落地（M0–M3 + M4/M5 核心；剩 M6 收尾，见 [计划](docs/batch-offline-plan.md)） |
| 通知与推送 | `notify.py`（**通道可插拔**）、`logs.py`（`audit_notify`） | [docs/modules/notify.md](docs/modules/notify.md) | 已写（2026-10-04） |
| 外部投喂转译层 | `agentmemhub/feed/**`（转换器注册表 + 三段物料）、`cli.py`（`feed` 子命令）、`mcp_server.py`（`feed_add`/`feed_list`/`feed_status`） | [docs/modules/feed.md](docs/modules/feed.md) | **常用文档已适配**：md/txt · 网页（含本地另存）· 公众号 · **PDF** · **DOCX** · **PPTX** · **XLSX** · **XMIND** · **CSV/TSV**；MCP 三个投喂工具与通知已接（M5 ✅）；**面板投喂视图已落地**（清单/四形态投喂/扫描批量/重转/撤下/删除/体检/格式白名单，2026-10-22）；剩 T4 图片 OCR（见 [计划](docs/feed-adapter-plan.md)） |
| 记忆引擎（内置 rag） | `agentmemhub/rag/**` | [docs/modules/memory-engine.md](docs/modules/memory-engine.md) | 已写（2026-10-23） |
| 记忆生命周期 | `lifecycle.py`（service 层）、`conflicts.py`、`rag/recall_stats.py` | [docs/memory-lifecycle.md](docs/memory-lifecycle.md)（设计 + 实施记录）、[docs/lifecycle-panel-plan.md](docs/lifecycle-panel-plan.md)（M3 计划） | M1 衰减 ✅ / M2 冲突 ✅ / M3.1 数据层 ✅ + M3.2 HTTP ✅ + M3.3 面板 ✅ + M3.4 文档收尾 ✅ |
| 面板后端网关 | `agentmemhub/web/**`、`mdmini.py` | [docs/modules/panel.md](docs/modules/panel.md) | 已写（2026-10-23） |
| 采集与适配 | `agentmemhub/adapters/**`、`store.py`、`models.py`、`watermarks.py` | [docs/modules/ingest-adapters.md](docs/modules/ingest-adapters.md) | 已写（2026-10-23） |
| 蒸馏与 LLM 接入 | `distill.py`、`scoring.py`、`llm.py`、`export.py` | [docs/modules/distill-llm.md](docs/modules/distill-llm.md) | 已写（2026-10-23） |
| 三层对外入口 | `mcp_server.py`、`cli.py`、`console.py`、`health.py` | [docs/modules/interfaces.md](docs/modules/interfaces.md) | 已写（2026-10-23） |

## 需求

- **Python 3.10+**（推荐用 [uv](https://docs.astral.sh/uv/) 管理：`uv sync` 即可装齐依赖）
- 核心依赖：`onnxruntime`（嵌入推理）、`tokenizers`、`numpy`、`sqlite-vec`（向量检索）、
  `pyyaml`（配置）、`zstandard`（DSH 数据源解压）
- Web 面板另需：`fastapi`、`uvicorn`（`uv sync --extra web`）
- 内存/磁盘：嵌入模型 23MB 起（自带 bge-small）；索引库随会话量增长
  （约 18k 记忆单元 ≈ 150MB，含向量）

## Web 页面（可选）

不想敲命令行？启动本地 Web 仪表盘，在浏览器里浏览/搜索/管理所有 Agent 会话：

```bash
# 首次：安装 web 可选依赖（fastapi + uvicorn）
uv pip install -e ".[web]"

# 启动（默认 http://127.0.0.1:8086，--open 自动打开浏览器）
uv run python -m agentmemhub serve
uv run python -m agentmemhub serve --port 9000 --no-open --db D:/path/to/agentmemhub.db
```

功能：**左侧可折叠的层级侧栏**（2026-12-15 改版，替换原四标签页）——分组：**数据**（统一会话、
记忆报表）· **知识库**（浏览 / 运维 / 投喂）· **系统**（设置）。宽屏可收成 58px 图标栏，分组可
折叠；页面状态写进 hash（`#/convs`、`#/memories`、`#/wiki/*`、`#/ops/*`、`#/settings`），
刷新/回退/手改地址栏都能复原；可跳转的动作在新标签页打开。

**统一会话 → 会话列表**：Agent/工作空间多选筛选 · 服务端分页列表 · 全文搜索（FTS5+LIKE）·
会话详情抽屉（用户消息/思维链/工具调用/代码补丁 全渲染，按记忆轮次分组）· 标题编辑与会话删除（真实写库）。
每行「🧠 查看该会话记忆」直达记忆报表并自动筛选该会话；标题修改与删除**不会被后续 ingest 覆盖**
（全局递增 `session_uid` + 用户修改保护 + 删除墓碑）。

**统一会话 → 记忆操作**（四个子页，`#/ops/{ingest,clean,distill,push}`）：**提取会话 → 清洗数据 →
蒸馏记忆 → 写入记忆**的流水线四步；每页展示这步对应的数据现状（`GET /api/admin/overview`）
并给该步动作；提取支持多选来源 + 整源重扫；全部为后台任务，共用全局进度条
（同一时刻只允许一个任务）。自动评分按钮已隐藏（蒸馏置信度 + 👍/👎 已覆盖质量把关）。

**记忆报表**（2026-12-15 起是五个二级子页）：**记忆列表**（`#/memories`，默认）· **检索记忆** ·
**写入记忆** · **记忆库健康** · **生命周期**（`#/memories/{list,search,write,health,lifecycle}`）；
同一时刻只显示一个子页，进页才取数（首屏只拉记忆列表回填徽章）。侧栏「记忆报表」徽章
用接口的 `allTotal`（全量活跃数），筛选/搜索不会把它冲成筛选后的条数

**记忆列表**：展示目前存放的全部记忆（蒸馏终稿 ∪ Agent 手动写入，每条带来源会话与轮次锚）。
- **状态下拉**（默认「活跃」= 新型+相似，可勾选已合并/重复）+ **来源下拉**（含 **MCP** 写入项，
  与采集来源同列多选，全选/全不选）+ 类型/置信 chips + 关键字 **即时生效**
- **表头点击排序**：类型 / 置信 / 状态 / 来源 / 来源会话 / 时间 / 分数，升降序切换；
  置信按「高→低」、状态按「新型→重复」的语义序（非字典序）；「来源会话」按采集库
  标题排（跨库 ATTACH 只读，失败自动降级回时间序）。分页 20/50/100，带**首页 / 末页**跳转
- 点击任意行**展开全文与溯源**（类型/主题/置信/状态/来源/蒸馏模型/召回单元/会话UID/轮次锚），
  可一键跳回原始会话并定位到该轮
- 每行 ⭐ **手动加权**（两态：加权 1.0 ↔ 取消；锁定后不衰减）+
  👍/👎 **状态式反馈**（当前态高亮，再点同极性即取消、干净回退来源初始分）。
  两种操作都为**就地更新**（不重拉列表、不丢滚动与筛选位置）且带防连点。
  反馈语义与 MCP `memory_score` 的"历史累加"分开：面板是**当前表态**（一 unit 一条），
  累加均值会越点越钝、且无法取消，不适合人工按钮
- **记忆库健康**（独立子页，`#/memories/health`）：把"是否正常"变成可断言的不变量——`units.updated_at` 覆盖率、
  蒸馏投影一致性（投影数须等于有投影的活跃记忆数）、FTS 与向量索引一致性。
  异常时列出**可执行**的处置建议，并提供一键「回收滞留投影」（幂等，与蒸馏流程
  自动执行的是同一个函数）。同一套判据也能从命令行跑：`scripts/health_check.py`
  （退出码 0/1，可挂 CI）。
- **生命周期**（独立子页，`#/memories/lifecycle`，M3.3）：候选归档（过期的「从未命中」记忆）·
  冲突待处置 · 已归档恢复；归档 = 召回层 + wiki 层双层退场，所有处置二次确认
- 来源列区分 **`MCP`**（Agent 主动写入的原子记忆，无原始会话、会话列不可点）与采集来源；
  每行标注「召回单元」与「有无原始会话」，避免误点失效链接
- **检索记忆**（独立子页，`#/memories/search`）：输入检索词（回车或按钮），向量+全文混合评分召回，
  命中列表标注层级（知识页 / 记忆 / 会话消息）与来源；结果可再筛选：**层级**（全部 / 知识页 /
  记忆 / 会话消息）、**来源**（全部 / 知识库页面 / MCP 写入 / 手动写入 / 各采集来源）、**来源性质**
  （全部 / 自有沉淀 / 外部投喂）、**条数**（20 / 30 / 50）。筛选是先在召回候选里过滤再截条数，
  不会"先截断再看不到想要的层"；命中可点开原始会话/知识页（新标签页）
- **写入记忆**（独立子页，`#/memories/write`）：网页直接写一条记忆（`POST /api/memories`），
  不用先去 CLI/MCP。两种方式：**MCP 写入** = 与 MCP `memory_save` 同一条直写路径（units +
  蒸馏账本 + 投影/去重，可设类型 / 重要度 / 主题 / 标签 / TTL，可被 wiki 编译，model 记
  `memory_save(web)`）；**手动写入** = 只写召回 units（source=memory，列表里显示「手动」），
  不进蒸馏账本、不参与 wiki 编译。重复内容返回 409（幂等去重）并提示，不会重复写；
  MCP 写入的可重试“记忆写入未生效”返回 503 并保留原因，不冒充重复；手动写入底层异常返回 502
- **记忆时间线**（2026-10-23；2026-12-18 校正）：表头的「时间线」按钮弹出明细层，**按天分组倒序**展示
  **记忆记录**（类型、来源、内容摘要、分值、归并状态），滚到底自动加载下一页，点条目看详情。
  数据来自 `GET /api/memories?status=all&sort=time`，**不是原始对话轨迹**；要看原始输入去「统一会话」
- 原「记忆操作」工具栏已搬到 **统一会话 → 记忆操作**（四个子页，见上）；全局进度条跨页可见

> 记忆排除（会话级/轮次级「不写入记忆」）的**后端能力保留**（`memory_exclusions` 表与
> `/api/*/memory-exclusion` HTTP 接口）；面板 UI 自 P3 起下线，CLI/MCP 也不提供入口——
> 会话列表只做查看/删除/改标题。需要排除时直接调用 HTTP 接口。

**wiki知识库页**（2026-10-18 新增）：展示**页面产物** —— L2 蒸馏知识库 + 外部投喂交付物。
它与「统一会话」**零耦合**（页面不是会话），后期会话页降级或隐藏都不影响它。

- **左栏 = 域列表**（域与每域页数按实际产物生成；来源用 `origin` 区分蒸馏 / 投喂）
- **右栏 = 页面列表**（标题 · 域 · 类型 · 来源 · 编译时间），点标题即在右栏内打开**渲染后的正文**
- 顶部：来源切换（全部 / 蒸馏 L2 / 外部投喂）· 标题搜索 · 分页
- 数据**以磁盘为准**（不查投影表）：投影（`index-pages`）是运维动作、会滞后 ——
  两者行数**从不保证相等**（曾实测磁盘 424 页 / 投影 399 行）；面板要看的是
  **知识库本身**，"能否被召回"是另一件事
- 正文渲染走 `agentmemhub/mdmini.py`（**先转义再套结构**：内容里的 `<script>` 只会显示成文本，
  链接只放行 http/https）
- **溯源可点**（2026-10-23）：正文里的 `[m3236]` 就是 `distilled_memories.id`，渲染成可点徽章；
  点开是速览浮层（正文 / 类型 / 置信 / 来源会话 / 轮次锚 / 去重链），可一键跳到**记忆报表**或
  **原始会话**。采集库已无该会话时**不给回跳按钮**（给了就是死链）

**运维（知识库下的二级页面，2026-10-18；2026-12-15 起为侧栏入口）**：知识库分 `浏览 / 运维 / 投喂` 三个侧栏子页，运维页六块 ——

- **健康概览**：两级一致性（`l1_ahead` 时直接提示更新）、覆盖率、死链、待更新/失败计数、
  触发器状态；**卡住的更新锁**会单独告警（`in_progress` 长期不变 ⇒ 上轮异常退出，
  并给出处置路径）
- **待更新记忆**：明细（id / 类型 / 来源 / 置信 / 摘要）+ 勾选后**软删除**
  （不进 wiki、仍可被召回）或**硬删除**（真删，二次确认）+ 「已忽略」视图与恢复
- **编译失败**：清单（stage / target / kind / attempts / error）+ **定向补跑**（只跑失败的）
- **触发器规则**：启用 / 时点 / 脏记忆阈值 / 每日首次 —— **写运行时覆盖，不改 yaml**
- **离线批处理**：在飞状态 + 推进一段 / 取消 / 重提 + 检测流水
- **快照与回滚**（2026-10-23）：现有快照列表（时间 / 原因 / 大小）· 立即快照 ·
  分范围回滚（全部 / 只 wiki 产物 / 只数据库；回滚前自动存保护快照）。超过保留上限时自动删最旧

⚠️ 运维页里的长任务（增量更新 / 补跑 / 批次推进）复用**全局进度条**（`/api/admin/job`），
任务结束后自动刷新本页；**所有有副作用的动作都走二次确认**。

**投喂视图（2026-10-22）**：素材**登记层**的写入与管理。它与「浏览」是**两层东西** ——
浏览看"转换后的知识页"，投喂看"转换前的素材"，混在一起就分不清"页面有问题"还是"源有问题"。

- 清单（状态 / 格式 / 质量 / 告警，可只看低质量）+ 详情（三段路径 / 转换器 / 失败原因）
- **四形态投喂**：本地路径 / 网页链接 / 上传文件（可多选）/ 直接正文
- **扫目录批量**：先 `scan` **只读预览**（可投喂 N / 被格式挡掉 M + 按后缀分布 + 被挡原因），
  人确认后再跑
- 素材级操作：重转 / 撤下（`retract`）/ 删除（可勾选 `purge` 连原件一起删）
- 体检（P0/P1 分级）与**格式白名单热改**
- ⚠️ **面板可以删素材，MCP 侧仍然不给删除** —— 那是给 Agent 的接口约束（只给写入与查看），
  人工勾选 + 二次确认是另一回事，别拿 MCP 的约束去砍面板的能力

**设置页**：`agentmemhub.yaml` 的**可编辑**视图（2026-12-13 起，此前只读）—— 按模块分组、
带原注释、可搜索，并标出哪些键正被环境变量覆盖（`AGENTMEMHUB_CONFIG` 等）。

- 数据源是 `agentmemhub/config_doc.py`（**行扫描**，不是 `yaml.safe_load`）：保留每个键自己的注释，
  `value_raw` 保留 yaml 原文（`'8000'` 的引号、`[...]` 行内列表都不改写）
- **写回走 `PUT /api/config`**：只替换该行**值那一段**（`config_doc.set_value`），注释 / 键顺序 /
  缩进不动；经 `config._CONFIG_META` 白名单 → `config_write.validate_raw`（类型/范围/enum，
  拒绝换行）→ 落盘前自检 + `.bak` + 原子写；`config_change` 审计写 `logs/web.log`；
  响应带 `restart_required`（面板自己 `config.reset()` 立即生效，MCP / wiki 批次需重启）
- 仍然**不拆 `config/` 目录** —— 代价与收益见 [`docs/config-editable.md`](docs/config-editable.md)

设计要点：

- **大库友好**：事件流不预载——只有点开某条会话的抽屉时才从后端按需加载该会话的事件；
  超长会话自动截断（前 88 + 后 12 条）并标注；统计聚合下推 SQL 且带 TTL 缓存
- **离线可用**：Tailwind / lucide / Chart.js 已本地化到 `agentmemhub/web/static/vendor/`
- **只绑定 127.0.0.1**，不上传任何数据；Swagger 文档在 `/api/docs`
- 前端由 `WebsiteDesign` 设计稿改造而来，接口契约见 `docs/` 与 `/api/docs`

## 隐私与脱敏

本项目**本地运行、不上传任何数据**。推送到公开仓库的部分严格脱敏：

- 代码用 `Path.home()` / 环境变量在运行时发现路径，**不硬编码真实用户名或绝对路径**
- 敏感配置用示例文件给出：`.env.example`（环境变量占位）、`scripts/sensitive_scan.py`（敏感扫描）
- 真实会话导出默认为 `exports/`（已在 `.gitignore`，勿强制推送）
- 内部审计、验证与阶段性实施报告不入库（`AUDIT-*.md`、`docs/audit-*`、`docs/slim-4.0-plan.md` 仅留本地）
- 详细规则见 [SECURITY.md](./SECURITY.md)

## 4.0 已知问题与待办

> 截至 **v4.0.0（2026-12-23）**，全量自动化测试为 **1916 passed / 1 skipped**。
> 以下是当前版本已确认、但尚未完成或明确暂缓的事项，按优先级排列；修复后请同步更新本节与相关模块文档。

### 待解决（功能与运行可靠性）

- [ ] **检索评分口径**：跨通道融合的分数量纲尚未统一校准；会话级评分与人工评分的口径仍需收敛。
- [ ] **全量重建的多模型一体化**：全量重建尚未把多模型向量重算并入同一条流水线，换模型或补向量仍需分步执行。
- [ ] **投喂安全加固**：网页图片总量限制、ZIP/PDF 解压膨胀上限、上传大小与异步阻塞治理尚未完成；撤下素材后的重投影仍在请求前台执行，批量投喂还未落完整任务日志。
- [ ] **增量与导入健壮性**：分阶段水位合并、非 UTF-8 附件与异常 frontmatter 处理、其余固定 `.tmp` 的原子写、混合域缺 `from_files` 的补齐仍需处理；排除/删除会话目前默认只退出召回，账本清理语义待明确。
- [ ] **CLI 失败语义**：`sync` 在向量化失败时仍需统一返回非零退出码。
- [ ] **已进 wiki 记忆的删除**：[docs/memory-deletion.md](docs/memory-deletion.md) 的软删除与引用状态设计尚未实施；当前仅支持删除尚未进入 wiki 的待更新记忆。
- [ ] **投喂图片 OCR**：图片识别（T4）尚未实现，其余常见文档格式已支持。
- [ ] **其余 P2 级健壮性项**：按后续批次排期，优先处理会影响数据安全或静默失效的条目。

### 已知限制（低风险，不阻塞 4.0 发布）

- **快照恢复边界**：`wiki_only` 恢复仍会校验同快照里的 DB 备份，数据库备份损坏会挡住仅恢复 wiki 的请求；“live DB 原本存在 + wiki 换名失败 → 保护快照回写 DB”尚缺专门回归。
- **格式白名单**：无后缀输入始终放行，显式空名单或坏状态文件 fail-closed 返回空名单时仍不会拦无后缀文件/URL；当前语义按“后缀禁止”理解。
- **身份回填探测**：每次建立索引连接仍执行一次 `memory_hash IS NULL` 的 `LIMIT 1` 探测；数据量增大后高频写入可能有毫秒级可见开销。
- **投喂细枝末节**：带 query 的 URL 在部分提示文案里后缀展示不够干净；`ingest_text(source_ref=URL)` 仍受后缀白名单约束，`--stdin --source-ref <URL>` 暂不能直接按 URL 推断格式。
- **极端脏数据提示**：手工构造或异常遗留为 `invalidated` 的冲突若再次声明取代，当前兜底仍可能显示“待人工处理”，不会自动恢复或删除数据。

### 验证与运维边界

- 面板的**删除 / 恢复 / 清空**等破坏性动作只做了后端与流程测试，尚未做完整浏览器点击回归；浏览器手工验证覆盖了读路、筛选与配置写回双方向。
- 真实库升级前请先停掉旧面板 / MCP / CLI 进程并备份；`units.memory_hash` 回填幂等，但旧进程不会写新列。历史 manifest 若曾由旧逻辑写成假基线，需要先做覆盖诊断，再决定是否重编。

## Roadmap

- [x] 统一事件模型 + SQLite 存储（FTS5）
- [x] 8 个 Agent Adapter（含 src_id/turn_key 稳定锚与系统注入识别）
- [x] Trae 适配器（最小可用：会话清单 + 每轮快照 diff + 项目记忆；对话正文等官方开放接口）
- [x] 全量检索 + JSONL/Markdown 导出
- [x] ~~MemOS bundle 桥接~~（v2.0 起退役；v2.8 起**代码与配置全部移除**）
- [x] Web 仪表盘（FastAPI + 原生 JS，服务端分页、事件按需加载、真删改）
- [x] 交互式控制台入口（start.bat / 无参数菜单）
- [x] ~~记忆引擎一体化管理（MemOS 平移）~~（v2.0 起改为内置引擎；v2.8 移除上游）
- [x] 统一配置体系（agentmemhub.yaml：全路径可配置）
- [x] MCP 记忆网关（stdio / Streamable HTTP 双传输，供 ZCode/OpenCode 等 harness 检索/写入记忆）
- [x] 记忆清洗（clean：删除系统注入事件，预览→执行并重建 FTS/计数）
- [x] ~~LLM 批量自动评分~~（score：三轴评估写价值分——**入口已隐藏**：实测多为 neutral/全跳过，质量把关改由蒸馏置信度 + 面板 👍/👎 承担；命令保留备查）
- [x] 统一日志（`<程序根>/logs/`：web/cli/mcp/engine/tasks 分文件，面板可查历史；`mcp.log` 为 MCP 调用审计）
- [x] ~~MCP 写后即评~~（2026-09-11 起废除：写入即完成、不自动评分；`memory_score` 保留为按需工具，save-memory Skill 独立仓承载保存纪律）
- [x] 导入数据质量（meta 幽灵轮剔除、纯工具轮标题兜底、恢复环境整源丢失修复）
- [x] 增量同步架构（会话级清单对比 → upsert → watermarks 变更集贯通 clean/push；评分增量优先·定点读零全量枚举；cap 超限回退全量；默认数据目录收进项目内 database/）

### v4.0.0（2026-12-23）4.0 稳定版：瘦身、可编辑配置、TTL 与面板重构

- [x] **采集可选、默认关闭**：`ingest.enabled` 默认 `false`，`sync` 给出提示并以 0 退出；采集代码保留，可按配置重新开启，MCP 直写、记忆召回与 wiki 编译不受影响。
- [x] **配置可内联编辑**：设置页按模块分组展示原注释与体检结果；新增 `GET /api/config/schema` 与 `PUT /api/config`，文本级定点写回原 yaml，经白名单、类型校验、落盘回读自检、`.bak` 与原子写保护；保存后提示是否需要重启。
- [x] **记忆生命周期增强**：`memory_save` 支持 `topic`（≤32 字）、`supersedes`（声明式取代并归档旧方）、`ttl_days`（到期退出召回与 wiki 编译输入，账本不删）；面板支持过期列、含过期筛选、取消/续期；重复提交与面板 409/503 错误分类已收敛。
- [x] **项目桶与来源**：支持 `source_project`（显式路径 / 编码 / 逻辑名，或按会话活动推断）与 `source_session_id`（仅溯源）；项目桶成为 wiki L1 的编译单位，历史数据可通过迁移脚本分桶。
- [x] **面板信息架构重构**：顶部标签改为可折叠左侧层级侧栏；统一会话瘦身并新增「记忆操作」四子页（提取/清洗/蒸馏/写入）；记忆报表拆为列表、检索、写入、健康、生命周期五子页；知识库保留浏览、运维、投喂三视图。
- [x] **可靠性与数据安全加固**：`units.memory_hash` 稳定身份与回填；归档/恢复/TTL 双投影一致；快照改为在线备份与原子替换并带 wiki 目录回退；wiki 单飞行改为跨进程字节锁；移除 `force` 死接口；投喂格式白名单前移到读取/出网前。
- [x] **版本与文档同步**：包、MCP Server、Web API 与 `uv.lock` 统一为 `4.0.0`；README、`docs/API.md` 与各模块文档同步；内部审计/验证报告只留本地，不进入公开仓库。

### v2.0（2026-09-10）记忆引擎自研内核

- [x] 内置记忆引擎 `agentmemhub.rag`（向量化 / 六路通道融合召回 / 价值评分，进程内直调、无独立服务）
- [x] 引擎接缝 `rag_bridge`：原 MemOS 端点语义的进程内实现，MCP 五工具与面板契约零改动
- [x] ~~一行配置回退 MemOS~~（**v2.8 已移除**：不可能再回退，见模块文档）
- [x] 存量零丢失迁移（MemOS 2286 traces / 3836 feedback → 新索引）
- [x] 记忆写入控制：会话级 + 轮次级排除（后端能力保留；面板 UI 自 P3 起下线，改用双标签页报表）
- [x] 面板改造为「AgentMemHub 记忆面板」：**双标签页（统一会话 / 记忆报表）**、记忆报表（筛选·展开溯源·⭐加权·反馈·语义检索）、会话↔记忆双向跳转、标题修改与删除防 ingest 覆盖
- [x] 批量嵌入性能优化：按文本长度分桶（bge-base 5.26 → 26 条/秒，全量 51 → 11.6 分钟）
- [x] 多模型写入编排：小模型先跑完即可检索，高精度模型后台子进程并发补齐
- [x] 统一配置 `agentmemhub.yaml`（模型注册/分桶/召回/写入策略单文件）
- [x] 记忆蒸馏（离线，四入口：Python/CLI/start.bat 控制台/面板）：S0 窗口化切片 → S1 段级蒸馏 → S2 同会话合并 → S3 跨会话去重 → S4 投影为可召回 unit；幂等增量、脱敏、失败可重跑
- [x] 权重体系：来源初始分 → 反馈演化（状态式可撤销）→ 手动加权（⭐ 两态锁定不衰减，有界 boost）
- [x] **MCP 调用审计**：每次调用（记忆：save / search / recent / stats / score；投喂：feed_add / feed_list / feed_status）由服务端在**唯一分发点**自动留痕到 `logs/mcp.log`（每次两条 `call`/`result` + `call_id`，含参数摘要、耗时、成败），**不依赖 Agent 记得写**；Agent 可用可选参数 `note` 补充意图（为什么）；查询走 `scripts/mcp_log.py`
- [x] 带标签的版本锚点（`v0-pre-rag` 回滚点 / `v1-rag-backend-only` / v2.0）

### v2.1（2026-09-18）LLM Wiki 两级编译 + 调用兜底

**LLM Wiki（碎片 → 可读知识库）**：在 RAG 之外增加一条**派生**路径——把已沉淀的
蒸馏记忆编译成结构化、互相链接、人和 Agent 都能直接读的 markdown 页面。
RAG 优化「能不能捞到」，wiki 优化「有没有结构」；**wiki 不会反向改写记忆**。

- [x] 第一级 `scripts/wiki_compile.py`：逐会话把零散记忆归纳成页面（先分组再编译，两段式）
- [x] 第二级 `scripts/wiki_aggregate.py`：跨会话按主题聚合成实体页（归域 → 域内细分 → 重新编译）
- [x] `scripts/wiki_linkfix.py`：按「被合并页 → 合并后页」重定向，死链 **92.6% → 0%**
- [x] 溯源提升：正文引用从**会话内序号** `[n]` 提升为**全局记忆号** `[m<id>]`，可直接追回 `distilled_memories`
- [x] 实测：223 会话 / 1562 条记忆 → 第一级 **660 页** → 第二级 **20 域 / 233 页**（压缩比 2.8:1）

**调用兜底（长任务可运维性）**：

- [x] 长任务日志 `logs/wiki.log`：每次 LLM 调用（阶段/目标/重试/耗时/**token 增量**）、
      每会话与每页成败、运行汇总——跑几十分钟的任务必须能从日志回答
      "跑到哪了、哪些失败了、花了多少、上次断在哪"
- [x] 失败清单 `agentmemhub/failures.py`：JSONL 落盘、**跨次累积**、按原因分类；
      `quota`/`auth`/`model` 三类**醒目提示"重试与继续跑都无意义"**
- [x] **补跑服务接口**（`agentmemhub/wiki.py`）——补跑不能只靠人敲脚本：
      CLI `python -m agentmemhub wiki --action failures|retry`、
      HTTP `GET /api/wiki/failures` + `POST /api/wiki/retry`（后台任务）、
      以及 Python `wiki.retry_failed() / retry_all()`；**CLI 与面板共用同一份实现**
- [x] **格式修复模型**（`llm.repair_model`）：主模型返回了内容但 JSON 解析失败时，
      把**原始输出**交给 JSON 遵从性更好的模型转格式——**救回被截断的内容**，
      而不是丢弃或退化成拼接
- [x] 记忆内容硬截断：`CONTENT_MAX=120` 从"提示词软约束"改为**代码级兜底**
      （实测没有任何模型稳定遵守，超标率 38–53%）

**成本优化**：

- [x] LLM 接入切换为 `xiaomi/mimo-v2.5`（实测思维链仅 24–37%，
      算上推理 token 的真实成本约为 deepseek 的一半）
- [x] **2026-09-22 随上游上架切换到 `xiaomi/mimo-v2.6-flash`**（价格与 V2.5 持平，
      同价优先新模型；ID 经实测探测确认，`mimo-v2.6` / `mimo-v2.5-flash` 均不支持）
- [x] `thinking` / `reasoning_effort` 开关 + 用量与成本统计（`usage_snapshot` / `estimate_cost`）
- [x] 两级 wiki **各自相对顶层 `llm` 覆盖**，互不牵连
      （级联会让第一级换 provider 时连带改掉第二级，已实测踩过）

### v2.2（2026-09-20）Wiki 页面进召回面 + 召回调优

**页面层进召回面**：L2 知识页整页投影为 `wiki_<crc32>` 单元，走**页面专属两条
通道**（子集向量 + 子集全文），与消息层/记忆层**同池融合**——知识库与记忆本质是
同一种数据，一次检索同时拿到"聚合答案"（page）与"具体结论"（memory）。

- [x] 页面层投影（`agentmemhub/wiki_index.py`：全量对齐、幂等收敛）
- [x] 召回结果带**层级与来源**标注（`kind` = page/memory/message × `origin` = native/external）
- [x] **页面准入策略**：高分优先 + 低分字面兜底 + 席位。三轮实测迭代——
      "分数不能当门槛" → "证据也不能当门槛" → "证据等级绝对优先仍不行"，
      每次都靠真实查询证伪（详见 `docs/data-architecture.md` §4.2）
- [x] **召回严格度档位** `rag.retrieval.recall_level`（1 最严格 … 5 最宽松，**默认 3**）：
      把候选宽度 / 相对阈值 / 终审阈值 / 页面席位收成**一条单调刻度**，带单调性测试守卫
- [x] **短语精确匹配通道**：`command code`、`api key` 这类**多词英文专名**——
      此前 12 个含 "Command Code" 的单元有 11 个连候选池都进不去（§4.4）
- [x] 两处链路级修复：页面**豁免**通用相对阈值；页面保位用**替换**而非追加
      （否则会被下游"取前 N 条"截断切掉，§4.0）
- [x] **快照保留份数配置化**（`snapshot.keep`，默认 5，非法值回退默认）+ 补一份全量统一版本快照
- [x] 文档：新增 **`docs/data-architecture.md`（架构全景·权威）**、
      `docs/model-selection.md`（模型选型与定价）；六路通道表述同步进 README / ARCHITECTURE / API

### v2.3（2026-09-21）可观测性：三个事实流

**按视角拆日志**——"这条记忆到底写进去没有""这次 wiki 为什么跑 / 为什么没跑"
此前只能靠翻库和反推代码：

- [x] `logs/mcp.log` **协议层**：谁调了什么工具、参数、耗时、成败（服务端唯一分发点自动写）
- [x] `logs/memory.log` **数据层**：哪条记忆被写/读、**内容全文**、来自 `mcp`/`http`/`distill`/`cli` 哪条路径
- [x] `logs/wiki.log` **流水线层**：编译跑到哪、花了多少、断在哪；新增**触发判定留痕**
      （`trigger_check` 记下 `should_run` / `reasons` / `dirty`）
- [x] **日志滚动与归档**由 `logs` 配置段统一控制：全局默认 + 单文件覆盖（空则回落）；
      滚动规则**二选一**（`max_mb > 0` 按大小**优先**，否则按**自然日**首次写入）；
      归档进 `logs/archive/<日志名>/`，`keep_days` 默认 30
- [x] 写入点一律"建目录 + 追加打开"：**手工删掉日志文件甚至整个 `logs/` 也能自动重建续记**
- [x] 同日暴露并修复 wiki **静默落后于记忆却一直显示健康**（三处叠加缺陷 + 一个观测盲区 +
      一个配置漏配，详见 v2.4 与 `docs/llm-wiki.md`）

### v2.4（2026-09-22）编译可靠性 + 待更新记忆可运维

**把"能跑"钉死成"跑得住、失败也不骗人"**：

- [x] **组级并发**（`wiki.page_workers`，默认 3）+ **结果按组序重排**（完成顺序不确定，
      直接 append 会让页序漂移、产物不可复现）；实测 **32 组约 48 分钟 → 约 12 分钟**
- [x] **分组分批**（`wiki.plan_batch_max`，默认 40）：分组是"输出规模随输入线性增长"的调用
- [x] **429 进程级共享闸门**：撞限就推后"下次允许发请求的时间"，**所有线程一起等**
      （避免多 worker 各自退避造成的"退避共振"）+ 尊重 `Retry-After`（上限 300s）
- [x] **`HTTPException` 纳入瞬态重试**：`IncompleteRead`/`RemoteDisconnected` 继承自它
      而非 `OSError`，旧捕获会漏掉 → "切网丢一组、一次都不重试"
- [x] **组级失败剔除新基线**：单组失败不影响整会话（对），但会话仍算成功 →
      那几组记忆照样进新基线、被永久掩盖（实测 23 组失败 3 组、**20 条记忆**差点静默丢弃）
- [x] **跨进程单飞行锁**（`O_CREAT|O_EXCL` 原子创建 + PID/时间戳 + 陈旧抢占）：
      `threading.Lock` 只管进程内、`msvcrt.locking` 跨进程无效、不依赖 `psutil`
- [x] **计时双口径**：墙钟 `seconds` + 累计调用耗时 `call_seconds`
      （机器休眠会把墙钟撑大，实测一次 L2 显示 9.2 小时而实际约 1 小时）
- [x] **待更新记忆的查看与删除**：`wiki --action pending|ignored|drop|restore`
      （HTTP 同步四路由）。**软删除** = 打 `wiki_ignore_at`，记忆仍可召回、只是不进 wiki、
      可恢复、**不触发重编**；**硬删除** = 真删（蒸馏行 + 投影 + 向量）需 `confirm`，
      删完**重建 manifest**。**边界**：只处理**尚未进 wiki** 的记忆（删除不产生死链），
      已进 wiki 的删除属 `docs/memory-deletion.md` 范畴，`drop()` 会拒绝
- [x] 主模型切换 `xiaomi/mimo-v2.6-flash`（同价优先新模型，V2.5 留作回退位）

### v2.5（2026-10-15 ~ 10-22）外部文档投喂

**知识来源从"对话"扩到"文档"**：

- [x] **素材登记层**（`materials.db`）+ 三段物料（原件快照 / 转换后正文 / 发布页），
      与自有 wiki **并列**而非从属：不参与蒸馏、不参与 L1/L2 编译，产物落旁路根 `out_feed/`
- [x] **格式覆盖**：md/txt · 网页（含本地另存）· 公众号 · PDF · DOCX · PPTX · **XLSX** ·
      **XMIND** · **CSV/TSV**（表格转 markdown 有行列/单元格上限，超限截断并标注）
- [x] **11 个 HTTP 接口 + 3 个 MCP 工具**（`feed_add` / `feed_list` / `feed_status`）——
      MCP **只给写入与查看、不给删除**（无人值守约束）；面板人工勾选 + 二次确认，可以删
- [x] **幂等**（内容哈希判重，重复投喂答"已投喂过"）+ 后缀白名单热改
- [x] **面板投喂视图**：清单 / 四形态投喂（路径·链接·上传·正文）/ 扫描批量（先只读预览）/
      重转·撤下·删除 / 体检（P0/P1）/ 白名单

### v2.6（2026-10-18 ~ 10-23）面板 UI 统一重做

**把"后端做完了但没入口"补齐**（62 个路由只调了 18 个 → 64 个路由调了 53 个）：

- [x] **四标签页**：「统一会话」/「记忆报表」/「wiki知识库」/「设置」，各管一层、互不混排
- [x] **知识库三子视图**：**浏览**（磁盘为准、不查投影）/ **运维**（健康·待更新·失败补跑·
      触发器热改·离线批次·快照回滚六块）/ **投喂**
- [x] **记忆溯源可点**：正文里的 `[m3236]` 即 `distilled_memories.id`，点开浮层看
      类型/置信/来源会话/去重链（`GET /api/memories/{mid}`），可一跳报表、一跳原始会话
      （采集库已无该会话时**不给回跳按钮**，避免死链）
- [x] **记忆时间线**：按天分组的原始输入轨迹，与报表的"蒸馏终稿"口径分开
- [x] **设置页（只读）**：`config_doc.py` 行扫描保留每个键的原注释 + 与
      `agentmemhub.yaml.example` 做键集体检（缺失/多余/取值不同）；**刻意不提供写接口**
- [x] **守护**：`scripts/audit_frontend_api.py`（路由↔前端对账）、
      `tests/test_web_layout.py`（四个视图容器必须挂在 `#app` 之内——
      **div 数量平衡 ≠ 嵌套正确**，设置页整片空白就是这么来的）

### v2.7（2026-10-23）wiki 增量：从「整会话重编」到「页级重编」

**让"12 条新记忆"不再等于"重编 270 页"** —— 这一轮修的是**放大倍数**，不是功能：

- [x] **直写记忆按日分桶**：`mcp/direct` 原本是**唯一的巨型虚拟会话** —— Agent 经 MCP
      直写的记忆全部落在同一个 `conversation_id` 上（当时 210 条记忆 / 84 个 L1 页），
      任何一条新增都会把整会话判脏。改为按天分桶（`distillation.direct_bucket: daily`），
      脏单位自然降到"新增那一段"；`none` 可退回旧行为
- [x] **L2 页级重编**：每页 json 的 `from_files` 记录了它由哪些 L1 页合成，增量时只重算
      **受影响页**、其余页原样保留（合并写盘、空闲序号、崩塌判据都按范围算）。
      实测 12 条新记忆的 L2 重编范围从 270 页降到 **4 页**
- [x] **页面投影只重算变化页**：`project_pages()` 原先把整库（当时 626 页）重新 encode
      并全量 UPDATE —— 每轮固定 188 秒；改为「新页 / 内容或元数据变 / 向量缺失」三判据后
      **188 秒 → 0.4 秒**（元数据必须一起比：`doc_id` 变而正文没变时也要更新，否则溯源链断）
- [x] **LLM 调用加总时长上限**：`wiki.l2.llm.max_total_seconds`（默认 600）。socket 超时
      管不住"一直有数据在来、但整体极慢"的调用（实测有一条 975 秒才返回、且 `ok=True`、
      `attempt=1`）；改用**工作线程 + `join(上限)`** 硬收口（Windows 上 `socket.shutdown()`
      中断不了阻塞中的 `recv`，实测无效）。同时消除 `call_json(tries=3)` ×
      `complete_json(max_retries=2)` 的**重试叠乘**（最坏 9 次）
- [x] **陈旧「更新进行中」判为异常退出**：`update_started_at` 只是面板展示标记、**不是锁**；
      真正的互斥是 `logs/wiki_update.lock` 上的操作系统字节锁（进程退出自动释放，不按时间猜过期）
      —— 早先把它当成锁告警过一次，是**假告警**
- [x] **日志与进度口径**：`pages` 报「本轮编译页数」而非「域总页数」（否则会以为编了 200 页
      实际只编了 2 页）；面板进度条接上 `[N/M]` 百分比，并把细分/域规划/LLM 调用事件一并转出

### v2.8（2026-10-24）彻底移除 MemOS 上游依赖

**让"上游"这个词从项目里消失** —— 不是换个依赖，是把四层不同的东西一层层剥掉：

- [x] **物理实体**：`memOS/` vendored 目录（**931.6 MB / 10856 文件**，一直靠
      `.gitignore` 挡在库外）
- [x] **代码链路**：`agentmemhub/memos.py` 整个删除；`rag_bridge.import_bundle`
      换成单条写入口 `save_memory_trace()`；MCP `memory_save` 不再走 HTTP 推送，
      改为进程内直写 —— 顺带消掉「写在另一个库、再靠侧车对齐」那条路径
- [x] **配置面**：`memory.backend` / `memos.*` 全部删除，**没有回退开关**；
      `/api/engine/*` 保留但语义改为"内置引擎运行时状态"（`memos_daemon` → `engine_api`）
- [x] **语义锚不动**：`source='memory'` + `conversation_id='mcp'` 这一对历史锚**保留**
      —— 它在索引库里标记"Agent 直写"的行，与 MemOS 无关；改名要迁移历史数据，不值

判据：`git grep -i memos` 只剩 `engine_api.py` 头部的来历说明与台账文档里的历史叙述。

- [ ] 更多 Agent（Claude Code / Cursor / Gemini CLI / CodeBuddy）
- [ ] 记忆折叠压缩（超长会话压缩、相邻轮折叠）
- [ ] 存储扩展（单库增长的按 source 分片/归档；data_root 已参数化，见 watermarks 扩展点设计）
