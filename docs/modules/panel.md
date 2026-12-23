> 覆盖模块：`agentmemhub/web/**`、`agentmemhub/mdmini.py` · 最后核对：2026-12-17 ·
> 数据模型见 [data-architecture.md](../data-architecture.md)，接口契约见 [API.md](../API.md)

# 面板后端网关（Web）

## 1. 职责边界

面板是**一个人看的界面**，不是给 Agent 的接口。它的价值在于把已有能力摆到人眼前，
所以"有没有入口"和"能不能跑"是两件事——后端 73 个路由，2026-10-18 之前面板只调了 18 个。

**做什么**

| 职责 | 落点 |
|---|---|
| 只读浏览：会话列表/详情/全文搜索/统计聚合 | `agentmemhub/web/app.py`、`aggregates.py` |
| 受控写入：改会话标题、删会话、记忆加权与 👍/👎 | 同上（真实写库，不是乐观更新） |
| wiki 页面浏览：域 → 页列表 → 渲染正文 | `agentmemhub/web/wiki_pages.py` + `agentmemhub/mdmini.py` |
| wiki 运维：健康概览 / 待更新记忆 / 编译失败补跑 / 触发器热改 / 离线批次 / 快照回滚 | `app.py`（多数复用 `scripts/` 与 `wiki_triggers.py`） |
| 外部投喂的素材管理：路径/链接/上传/正文四种投喂、扫描批量、重转/撤下/删除 | `app.py` + `agentmemhub/feed/**` |
| 配置**可编辑**视图：带原注释、按模块分组、与 `.example` 做键集体检；`PUT /api/config` 写回（2026-12-13 起） | `agentmemhub/config_doc.py` |
| 长任务统一调度与进度上报 | `agentmemhub/web/tasks.py` + `_logged_task`（`app.py:446`） |
| 前端（单文件 `index.html`）：左侧可折叠层级侧栏（数据 / 知识库 / 系统）+ 记忆操作四子页 + 记忆报表五子页 + 知识库三子页 + 浮层 | `agentmemhub/web/static/index.html` |

**不做什么**

| 不做 | 为什么 |
|---|---|
| **不做鉴权** | 只绑定 `127.0.0.1`，且不上传任何数据。要暴露到局域网得自己加反代与认证——代码里没有这层 |
| ~~**不写 `agentmemhub.yaml`**~~（2026-12-13 推翻） | `PUT /api/config` 已落地：**文本级定点替换**只换该行的值段，注释/键顺序/缩进一个字节不动（不是"程序冲掉注释"——丢注释的是 `yaml.safe_dump` 的整篇重排）。三层保护（键白名单 → 类型范围校验 → 落盘前读回自检）+ `.bak` + 原子写，且每次写回都进 `logs/web.log` 的 `config_change` 审计（2026-12-14）。详见 [config.md](config.md) §8.3 与 [config-editable.md](../config-editable.md) |
| **不自己实现编译逻辑** | 运维动作都是"调 `wiki.py` / `wiki_batch.py` / `snapshot.py` 的既有入口"，面板只负责包成长任务 + 写日志 + 报进度。业务逻辑留在原模块，面板薄 |
| **不做页面正文缓存** | 每次请求按需读盘。面板看的是**知识库本身**，"能不能被召回"是投影的事（投影会滞后：实测磁盘 424 页 / 投影 399 行） |
| **不恢复记忆排除 UI** | 后端能力（`memory_exclusions` 表 + 三条 HTTP 路由）保留，但面板自 P3 起下线；CLI/MCP 不提供入口，会话列表只做查看/删除/改标题 |
| **不上传数据 / 不用 CDN** | Tailwind、lucide、Chart.js 全部本地化在 `static/vendor/`，断网可用 |

## 2. 对外入口

### 2.1 启动

```bash
uv pip install -e ".[web]"                     # fastapi + uvicorn 是可选依赖
uv run python -m agentmemhub serve             # 默认 http://127.0.0.1:8086，自动开浏览器
uv run python -m agentmemhub serve --port 9000 --no-open --db D:/path/to/agentmemhub.db
```

交互式接口文档在 `/api/docs`（Swagger UI），每个端点都带 `summary`，关键 Query 参数带
`description`——这部分是给排障用的，别删。

### 2.2 路由分组（79 个）

| 组 | 代表路由 | 说明 |
|---|---|---|
| 会话 | `/api/conversations`（列表+筛选）、`/api/conversations/{source}/{cid}`（详情）、`…/events`（事件流）、`PATCH …/title`（改标题）、`DELETE …/{cid}`（删除）、`/api/stats`、`/api/facets` | 列表分页 + 全文搜索 + 聚合统计；标题修改与删除**不会被后续 ingest 覆盖** |
| 记忆 | `/api/memories`、`/api/memories/{mid}`、`/api/engine/search`、`/api/engine/weight`、`/api/engine/feedback`、`/api/engine/status` | 报表（蒸馏终稿 ∪ MCP 直写）+ 单条详情 + 时间线（`/api/memories?status=all&sort=time`，不是原始轨迹）+ 语义检索 + 加权/反馈；`/api/engine/traces` 面板未调用 |
| 长任务 | `/api/admin/{ingest,push,clean,distill,rebuild,score,exclude,job}` | 全部走 `tasks`，进度条全局可见 |
| wiki 浏览 | `/api/wiki/pages`、`/api/wiki/page` | **磁盘为准**；`origin` 区分蒸馏与投喂 |
| wiki 运维 | `/api/wiki/align`、`/api/wiki/pending`、`/api/wiki/failures`、`/api/wiki/retry`、`/api/wiki/update`、`/api/wiki/triggers`、`/api/wiki/trigger/run`、`/api/wiki/trigger/stop`、`/api/wiki/batch/*` | 对齐审计 / 待更新 / 补跑 / 增量 / 触发器热改 / 手动触发与**阶段边界停止** / 批次 |
| 快照 | `/api/snapshots`、`/api/snapshots/create`、`/api/snapshots/restore` | 列表与创建是同步（秒级），回滚是长任务 |
| 投喂 | `/api/feed/*`（11 个） | 清单/详情/投喂/上传/扫描/批量/重转/撤下/删除/体检/白名单 |
| 配置 | `GET /api/config`、`GET /api/config/schema`、`PUT /api/config` | 视图带 `entries[]`（注释 + 行号 + `value_raw`）、`env_overrides[]`、`drift`、`schema`；**敏感值服务端脱敏**（`***` + `masked=true`）。写入走文本级定点替换（2026-12-13 起） |
| 记忆生命周期 | `/api/lifecycle/{summary,stale,archived,archive,restore,conflicts}`、`/api/lifecycle/conflicts/{id}/resolve`（7 个） | **M3.2 后端 + M3.3 面板均已落地**：候选（排除归档/锁定 + `tier`）/ 归档 / 恢复 / 冲突队列与处置。归档走 `conflicts.archive_unit()`（双层退场 + 双投影），**不复用** `/api/engine/weight` —— 那个退不掉 wiki 编译层 |

对账工具：`python scripts/audit_frontend_api.py`（`--used` 连已用的列、`--json` 给机器读）。
它同时扫 `app.py` 的路由装饰器和 `index.html` 里的 `fetch('/api/...')` 字面量与**字符串拼接**，
2026-12-18 实测 **79 路由 / 已用 65 / 未用 14**（按 `audit_frontend_api.py` 的默认口径，未用不代表废路由）。

### 2.3 长任务契约（最容易踩的地方）

```python
tasks.submit(name: str, fn) -> dict          # fn 必须是 fn(emit, meta) -> str
```

- `fn` 的**签名是两条参数**，返回最终文案（字符串）。传零参 lambda 会在**任务线程里**炸成
  `lambda() takes 0 positional arguments but 2 were given`——HTTP 侧已经返回 200 了，
  错误只出现在任务结果里，所以不看日志就以为"任务在跑"。历史上 16 个 CLI-only 路由
  （`/api/wiki/update`、`/api/wiki/batch/run` 等）全靠前端喂参数，正因为没人调用，
  这个签名错误潜伏了很久。现在有 `tests/test_wiki_long_tasks.py` 守签名（含反向守卫：
  防止有人把好的改坏）。
- **同一时刻只允许一个任务**：`tasks.submit` 在 `_CURRENT["status"] == "running"` 时直接抛错，
  前端拿到 409 类响应。这是全局约束（进度条只有一个），不是每个路由自己的。
- **进度必须自己报**：`tasks.set_progress(job_id, {"done": n, "total": m, "pct": x, "label": "..."})`。
  不调就永远是 0%。`pct` 不给时按 `done/total` 推算。
- **任务日志**：`_logged_task(name, fn)` 包一层 audit 日志；前端轮询 `GET /api/admin/job` 取状态。
  刷新页面后靠初始化时调一次 `adminPoll()` 重新挂上，否则进度条"消失"。

## 3. 数据流与不变量

### 3.1 一次页面请求的路径

```
浏览器 → FastAPI 路由 → （读采集库 / 索引库 / 磁盘文件）→ JSONResponse
                              ↑
                  读操作一律直读；写操作走 store/rag/feed 的既有函数，不自造 SQL
```

### 3.2 三条硬不变量

1. **磁盘为准，投影为辅**。wiki 浏览读 `out_l1_*` / `out_l2_*` / `out_feed/` 的实际文件，
   不查 `index-pages` 投影表。`wiki_pages.page_roots()` 用 `resolve()` + `relative_to()`
   做**目录包含校验**，防止 `../` 穿越读到库外文件。
2. **先转义再套结构**。`mdmini.render()` 第一步就是 HTML 转义，之后才生成标签；
   链接只放行 `http/https`。所以页面正文里写 `<script>` 只会显示成文本。
   这也是"外部投喂的 PDF/网页"能安全展示的前提。
3. **四视图容器必须挂在 `#app` 之内**。历史事故：设置页整片空白——`#viewSettings`
   被放在 `#app` 闭合标签之后，既不报错也不显示。`tests/test_web_layout.py` 现在用
   **祖先链**断言（不是数 `div` 开闭是否平衡——那件事一直是平衡的）。

### 3.3 左侧导航与信息分层

2026-12-15 改版：顶部四标签 → 左侧可折叠的**层级侧栏**。分组：**数据**（统一会话、
记忆报表）· **知识库**（浏览 / 运维 / 投喂）· **系统**（设置）。宽屏可收成 58px 图标栏
（`#sideCollapseBtn`）；≤900px 是临时抽屉（`#sideMenuBtn` + `#sideScrim`）；分组可折叠，
状态存 `localStorage`（`amh-nav-rail` / `amh-nav-groups`），当前页所在分组若被折叠会
自动展开（否则像"点了没反应"）。

**统一会话**是嵌套的二级分组：`会话列表`（`#/convs`）下另有四个**记忆操作**子页
（`#/ops/ingest|clean|distill|push`）——内部分别是流水线的四步：
1. 提取会话（Agent 会话 → 采集库）：各来源已入库 / 待提取 / 状态，勾选来源批量提取，
   可勾「整源重扫」；
2. 清洗数据（删系统注入事件）：系统注入事件数 / 涉及会话 / 来源分布；
3. 蒸馏记忆（LLM 提炼）：已蒸馏记忆数 / 来源分布 / 最近时间；
4. 写入记忆（向量化）：units / 覆盖率 / 引擎健康。
四页共用顶部步骤条 + 底部「本次操作输出」，数据来自 `GET /api/admin/overview`；
任务仍走 `/api/admin/*` 与全局 `#jobBar`。原「记忆报表」页顶部的操作块已整体搬走；
原统计卡 / 趋势图 / 饼图 / 操作日志块已删除，统一会话页顶部改一行摘要
`#convSummaryLine`，表格列也精简为 Agent / 会话标题 / 事件数 / 更新时间 / 操作。

**记忆报表**（2026-12-15 起）同样是嵌套的二级分组：
`记忆列表`（`#/memories`，可带 `sessionUid`/`conversationId`/`title` 筛选参数）·
`检索记忆`（`#/memories/search`）· `写入记忆`（`#/memories/write`）· `记忆库健康` · `生命周期`
（`#/memories/{list,search,write,health,lifecycle}`）。五个子页各一个 `.mem-pane`
（`#memPaneList` / `#memPaneSearch` / `#memPaneWrite` / `#memPaneHealth` / `#memPaneLifecycle`），
同一时刻只显示一个；`#memFilterBar` 只在记忆列表子页显示；进入子页才拉该页数据
（`initMemTab` 首屏只拉记忆列表回填徽章，`memLoadSub()` 按子页懒加载）。

**检索记忆**（`#/memories/search`）：`GET /api/engine/search` 的界面 —— 输入检索词（回车或
「检索记忆」按钮），命中以列表呈现（层级 / 来源 chip、摘要、分数、可点开原始会话或 wiki 页）。
筛选项：层级（`kind`: page/memory/message）、来源（`source`: 知识库页面 / MCP 写入 / 手动写入 /
各采集源）、来源性质（`origin`: native / external）、条数（20 / 30 / 50）、重置。筛选在召回
候选上**先过滤再截 `top`**（`api_engine_search`），`#engineMeta` 显示 `matched` 总数。
`#engineHits` 由 `engineSearch()` 渲染；`#engineKw` 的 Enter 监听已并入 `bindMemEvents`。

**写入记忆**（`#/memories/write`）：`POST /api/memories` 的界面 —— 两种数据来源：
**MCP 写入**（`source=mcp`，内部调 `mcp_server._save`：写 units + 蒸馏账本 + 投影/去重，
`model` 记 `memory_save(web)`，可设类型 / 重要度 / 主题 / 标签 / TTL，会被 wiki 编译）与
**手动写入**（`source=manual`，只写召回 units：`source='memory'`、列表类型「手动」，
不进蒸馏账本与 wiki）。重复内容 409（幂等去重）；可重试的“写入未生效”回 503 并保留原因，
不再被误报成内容已存在。成功后 toast 并刷新记忆列表/徽章。
**记忆列表的 `allTotal`** 是忽略筛选的活跃未过期全量，侧栏「记忆报表」徽章用它（筛选后
`total` 不再把徽章冲掉；此前归零的 bug 即由它修掉）。

页面状态写进 hash（`syncHash` / `window.hashchange → applyRoute`，`replaceState` 不产生
历史条目）：`#/convs`（可带 `source`/`cid`/`turn`）、`#/memories`（可带
`sessionUid`/`conversationId`/`title`）、`#/memories/{list,search,write,health,lifecycle}`、
`#/ops/{ingest,clean,distill,push}`、`#/wiki/browse|ops|feed`（浏览可带 `path`）、
`#/settings`。前进/后退、刷新、手改地址栏都回到同一页；`#/convs?...&turn=` 先用
`events` 接口的 `turnOffset`（见 [API.md](../API.md)）找到该轮所在页再高亮。

可跳转的动作一律用真 `<a target="_blank" rel="noopener noreferrer">` 新标签页打开
（记忆行「来源会话」、展开区「打开原始会话」、抽屉「该会话记忆」、引擎命中、wiki 引用），
不再在 onclick 里 `location.hash = …`；同页内的行展开/抽屉仍留在当前页。
`tests/test_web_layout.py` 用祖先链守住 `#sideNav` / `#mainCol` / 四视图的容器关系。

| 页面 | 看的是 | 与相邻页的区别 |
|---|---|---|
| 统一会话 | **采集原始**：事件流、思维链、工具调用 | 唯一能看到"原始对话"的地方 |
| 记忆操作 | **流水线四步**：提取会话 / 清洗数据 / 蒸馏记忆 / 写入记忆 | 每页=数据现状 + 该步动作；「统一会话」二级分组下的子页，原在记忆报表顶部 |
| 记忆报表 | **蒸馏终稿**：结构化记忆（∪ MCP 直写）；五个子页：记忆列表 / 检索记忆 / 写入记忆 / 记忆库健康 / 生命周期 | 时间线看的是**原始输入**，两者口径不同，别混 |
| wiki 知识库 | **编译产物**：L2 蒸馏页 + 投喂页 | 与会话零耦合；浏览/运维/投喂三子页 |
| 设置 | **配置视图**：yaml + 键集体检 + 行内编辑（`PUT /api/config`，见 [config.md](config.md) §8.3） | 可编辑，写回后提示需重启 |

> **长标题看不全怎么办**：wiki 浏览页的域栏、以及页面列表的表头列宽**都能拖**
> —— 竖条拖域栏、表头右边缘拖列宽，双击域栏分隔条恢复默认。宽度分别存在
> `localStorage` 的 `wk-domains-w` / `wk-cols`，换浏览器或清缓存就回默认值。
> （2026-10-28 加：L2 页面标题普遍很长，而第一列原是 `max-w-0` + truncate，
> 只能看到前几个字。）

### 3.4 安全边界（"只绑回环"不等于"关起门就安全"）

本地面板**没有鉴权**，前提是只绑 `127.0.0.1`。但那个前提挡不住下面四类，所以
2026-10-26 的审计给每一类都补了闸（`tests/test_guardrails.py` 守着，删了会红）；
2026-12-17 又补了 Host 白名单与三处 wiki 只读端点的路径守卫：

| 面 | 闸 | 为什么不能只靠"只绑回环" |
|---|---|---|
| **CSRF** | 非只读方法校验 `Origin` / `Sec-Fetch-Site`，跨站直接 403 | 浏览器里任意网页都能 `<form method=POST action="http://127.0.0.1:8086/…">` 发起**简单请求**（不带预检），副作用照跑 —— 而这里的副作用是覆盖索引库、`rmtree` 产物目录、删投喂素材 |
| **DNS rebinding** | **所有方法**先校验 `Host` 是回环名（`localhost` / `127.0.0.0/8` / `::1`），不是 → 403 | 只校验 `Origin` 时，攻击者域名解析到 127.0.0.1 后 `Origin` 与 `Host` 同为攻击者域名，浏览器视角仍「同源」 |
| **越界写** | `_wiki_out_guard()`：`l1`/`l2` 必须落在配置的 `wiki.out_l1/out_l2` 同根之下；**failures / retry / align 也走 `_wiki_out_guard_any`**，align 的 `db` 另有 `_wiki_db_guard`（限 data_dir / index_db 父目录） | `?l1=C:\Windows` 会被原样透传给 `wiki.update()`；此前只有 `/api/wiki/update` 调了 guard，三个只读端点漏掉 |
| **越界读** | `wiki_pages.page_roots()` / `snapshot._safe_sid()` | 前者挡 `../` 读库外页面；后者挡快照 id 里的 `..` 与盘符（它会拼进备份根参与 `rmtree`） |
| **密钥外泄** | `_redact_config_view()` 在**服务端**把 `entries[].value_raw`、`drift.changed[].local_raw/example_raw`、`drift.obsolete/missing[].value_raw`、`env_overrides[].value` 中敏感路径的非空值置 `***` 并加 `masked=true`（2026-12-17） | 只靠前端打码时，响应体里仍是明文（浏览器插件 / 开发者工具 / 抓包都看得到）。注意这挡的是 HTTP 出口；本机同一用户仍可读配置文件 |

另外两条与"界面"无关、但属同一批加固：`/api/wiki/update` 与触发器**共用互斥**
（面板长任务与外部触发器/CLI 不会同时写同一份产物），`tasks` 全局单任务互斥
—— 但**一次卡死的任务会让后续 409 到底**（已知遗留，见 §5）。

**停止 wiki 更新（2026-12-17）**：自动触发（MCP 写入钩子线程）与手动触发（Web 请求线程）
都不在 `web.tasks` 的单槽里，`/api/admin/job/cancel` 管不到。运维页触发器卡新增
「请求停止更新」按钮（`#opsStopWikiBtn`，只在 `in_progress.running` 时显示）→
`POST /api/wiki/trigger/stop` 写跨进程旗标 `logs/wiki_update.stop`，`wiki.update()`
在下一个阶段边界收工。**不硬杀线程**；已写的页面保留，本轮基线按取消语义不前移
（下轮增量重算）。更新中点过之后，状态里 `in_progress.stop_requested=true`。

## 4. 配置项

| 键 | 默认 | 说明 |
|---|---|---|
| `web.port` | `8086` | `AGENTMEMHUB_PORT` 可覆盖；`--port` 优先级最高 |
| `data_dir` / `db_path` | 项目内 `database/` | `--db` 可指定别的索引库 |
| `AGENTMEMHUB_CONFIG` | `./agentmemhub.yaml` | 指向别的配置文件；设置页会标出这类**环境变量覆盖** |
| `wiki.page_workers` | `3` | 影响运维页"增量更新"的并发（不是面板自己的线程数） |
| `snapshot.keep` | `5` | 运维页快照卡显示的保留上限，超出自动删最旧 |

面板**没有自己的配置文件**：它读的就是 `config()`，所以改 yaml 后要重启 `serve` 进程
（`config()` 是模块级单例，只在构造时读一次）。

## 5. 调试与排障

| 现象 | 根因 | 处置 |
|---|---|---|
| 任务一直在跑、输出 0 行 | `wiki.update(on_progress=...)` 这个回调**从来没被调用过**（签名收了但没实现） | 面板改为 **tail `logs/wiki.log`**：`_tail_wiki_log(emit, stop)` 把 `[N/M]`、`call`、`page_done` 等事件转成任务输出 |
| 进度条永远 0% | 没人调 `tasks.set_progress` | 从 wiki.log 的 `[N/M]` 正则解析出 done/total，再喂给 `set_progress` |
| `lambda() takes 0 positional arguments but 2 were given` | `tasks.submit` 要求 `fn(emit, meta)` | 写显式 `def _run(emit, _meta)`；已有测试守这条契约 |
| 刷新页面后进度条没了 | 前端只在内网轮询、刷新就丢 | `init()` 里调 `adminPoll()` 重新挂上 |
| 某标签页整片空白 | 视图容器落在 `#app` 之外 | `test_web_layout.py` 的祖先链断言；改 HTML 时先跑它 |
| 运维页数字是"更新前"的 | 长任务还没结束，页面拿的是旧快照 | `opsSyncJob()` 在任务结束时重载；期间按钮置灰并显示"数据是更新前快照" |
| 任务卡住、后续任务全 409 | `tasks` 是**单槽**：旧任务不出终态，新任务就进不来；而线程卡在 LLM 调用或 SQLite 锁上不会自己退 | 运维页点「请求取消」→ `POST /api/admin/job/cancel`。它只置 `cancelRequested` 旗标，任务在**阶段边界**收工（`wiki.update` 的四个检查点）；单槽等线程真正退出才释放，这是刻意的 —— 否则"取消一个还在写的任务 + 立刻提交新任务"= 两个线程写同一份产物。超时看门狗同理：只标 `timedOut`，不杀线程 |
| **自动触发**跑太久停不下来 | 它不在 `web.tasks` 单槽里，`/api/admin/job/cancel` 返回「没有正在运行的任务」 | 运维页点「请求停止更新」→ `POST /api/wiki/trigger/stop`（或 CLI/代码调 `wiki_triggers.request_stop()`）。跨进程旗标 `logs/wiki_update.stop`，阶段边界生效；返回 409 说明当前 `in_progress.running` 为假 |
| 面板改了 yaml 不生效 | `config()` 单例、进程内缓存 | 重启 `serve`（MCP 常驻进程同理） |

**日志位置**：`logs/web_stdout.log` / `logs/web_stderr.log`（启动时重定向）、
`logs/wiki.log`（编译事件流，运维页的进度来源）、`logs/mcp.log`。

## 6. 测试在哪

| 文件 | 守住什么 |
|---|---|
| `tests/test_web_layout.py` | 视图容器必须在 `#app` 内（**祖先链**，不是 div 计数）；侧栏入口与视图 id 一一对应；`#viewOps` 的 `data-ops` 四子页、`#viewMemories` 的 `data-msub` 五子页（`memPane*`）与路由片段都在 |
| `tests/test_wiki_pages.py` | 磁盘扫描（不查投影）、`origin` 判定、`page_roots` 目录包含校验（`../` 穿越必须被拒）、分页与搜索 |
| `tests/test_mdmini.py` | **先转义再套结构**：`<script>` 变文本、链接只放行 http/https、`[m3236]` 出 `data-mid`、中英文混排的斜体正则不误伤 |
| `tests/test_wiki_long_tasks.py` | 长任务签名 `fn(emit, meta)`（含反向守卫）、任务真的 emit 出行、`_tail_wiki_log` 能把进度转成 output |
| `tests/test_audit_frontend_api.py` | 对账脚本本身：字面量路由、**`'/api/feed/show/' + encodeURIComponent(id)` 这类拼接**、以及"别把已用的报成未用" |
| `tests/test_batch_api.py` | 离线批处理 HTTP 层：在飞状态、推进、取消、重提 |
| `tests/test_config_doc.py` | 设置页数据源：点分路径、注释归属、`value_raw` 原样、与 `yaml.safe_load` 叶子键一一对上 |

**改前端后的最小自检**（不依赖浏览器）：

```powershell
node --check agentmemhub\web\static\index.html 的 <script> 段   # 或把 JS 抽出来检查语法
python scripts/audit_frontend_api.py                            # 路由↔前端对账
python -m pytest tests/test_web_layout.py -q                    # 容器嵌套
```

浏览器端到端在本机不可靠（headless 的 `--dump-dom` / `--screenshot` 出过空结果），
所以真要看效果就手动开一次 `http://127.0.0.1:8086`。
