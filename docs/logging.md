> 覆盖：日志体系与事件字典 · 最后核对：2026-09-27 · 纪律原文见 [AGENTS.md](../AGENTS.md)

# 日志与可观测性

日志纪律的**原文**在 [AGENTS.md](../AGENTS.md)「日志纪律」段（何时写、标准头五项、三流分工不许破）；
本文补的是那份纪律里**没有**的东西：每条日志到底写了哪些字段、每个 `event` 是什么意思、
出问题时该看哪个文件用哪条命令。加新事件必须登记到本文 §5。

## 1. 设计原则

**调用方只写业务字段，标准头由写入口统一补齐。**
`logs.standardize()` 是所有 JSONL 事实流的唯一字段补齐点：调用方传 `{event, ...业务字段}`，
`ts / level / module / line / msg` 五项由它注入（调用方显式给了就以调用方为准，幂等不覆盖）。
理由写在 `agentmemhub/logs.py` 的注释里：写入点散落在 60+ 处
（`mcp_server` / `web/app` / `distill` / `wiki_*` / `scripts/*`），靠"每个人都记得写全"必然漂移 ——
实测 `wiki.log` 早期条目连 `ts` 都没有、`memory.log` 出过一次全 `1970`。

三条事实流分开而不是合并，因为**读者和保留策略不同**，混在一起会让"查一条记忆的来龙去脉"变成考古：

| 流 | 视角 | 回答的问题 |
|---|---|---|
| `logs/mcp.log` | 协议层 | 谁调了什么工具、参数是什么、耗时多少、成功没有 |
| `logs/memory.log` | 数据层 | 哪条记忆被写/读/删、内容是什么、从哪条路径来 |
| `logs/wiki.log` | 流水线层 | 编译跑到哪了、花了多少、哪些失败了、上次断在哪 |

另外三条独立通道：`logs/web.log` / `logs/cli.log`（看板与控制台的操作记录，`logs.record()`）、
`logs/tasks/<id>.log`（看板后台任务的逐行完整输出）、以及应用内 `logging` 的文本日志
（`agentmemhub.log` / `asrag*.log`）。

**全程旁路**：所有日志写入都包在 `try/except` 里静默失败 —— 日志设施绝不能因为磁盘或权限问题把业务写挂
（`_append_line` / `_maybe_archive` / `setup_app_logging` 任一步失败都跳过，下次写入再试）。

## 2. 日志文件与事实流

| 文件 | 谁写（写入口） | 记录什么 | 典型用途 |
|---|---|---|---|
| `logs/mcp.log` | MCP 唯一分发点 `mcp_server._audited()` → `logs.audit_mcp()`（stdio 与 Streamable HTTP 共用） | 协议层：`tool` / `args` / `elapsed_ms` / `ok` / `error`，**每次调用两条**（`phase=call` 与 `phase=result`，用 `call_id` 关联） | 查"Agent 调了什么、失败没有"；`scripts/mcp_log.py` |
| `logs/memory.log` | `distill._audit_memory_write()` → `logs.audit_memory()`，挂在**落表处**（`save_memories` / `save_direct_memory` / 回填） | 数据层：哪条记忆被写/读、**内容全文**、`source`/`type`/`result`，来源路径由 `logs.memory_path()` contextvar 标记 | 查"某条记忆的来龙去脉"；`python -m agentmemhub memory-log` |
| `logs/wiki.log` | `logs.audit_wiki()`：两个 wiki 脚本的 `_wlog()`、`wiki._audit()`、`wiki_triggers._audit()`、`batch_client._audit()` | 流水线层：阶段 / 目标 / 每次 LLM 调用 / token 用量 / 成败 / 触发器判定 / **批量动作** | 长任务"跑到哪、花多少、断在哪" |
| `logs/notify.log` | `logs.audit_notify()`，由 `notify.notify()` 的写入点调用 | 通知事实流：`level` / `category` / `title`（通知**本身**落 SQLite `database/notify.db`，这里留的是"谁在何时发了什么"） | 查"发过哪些通知、落库成没成功"；⚠️ 通知的等级写 `warning`，进本流时映射成 `warn` |
| `logs/feed.log` | `logs.audit_feed()`，由 `feed.service._audit()` 调用（**`depth=4`**：隔了一层包装必须 +1） | 投喂流水线：原件落盘 / 转译 / 发布 / 失败 / 幂等跳过（素材**当前状态**落 SQLite `database/materials.db`，这里留的是"过程"） | 查"这次投喂跑到哪一步、为什么失败、能不能重试"；见 `docs/modules/feed.md` §5 |
| `logs/web.log` | `logs.record(dest="web")`（`web/app.py` 各处） | 看板操作：任务提交 / 开始 / 完成 / 失败、记忆打分、记忆加权、索引清理失败 | 面板留痕；`GET /api/logs` 与内存环形缓冲（`_MAX_RING = 500`） |
| `logs/cli.log` | `logs.record(dest="cli")`：`cli._cli_log()`、`console._action_log()`，以及 `mcp_server` 的两条 `memory_save` 失败提示 | 终端 / 控制台操作的结果摘要 | 查"命令行侧干了什么" |
| `logs/agentmemhub.log` | 命名空间根 logger `agentmemhub` 的兜底 handler（`logs.setup_app_logging()`，由 `_append_line` 顺带挂上） | 应用内 `logging.getLogger("agentmemhub.*")` 的文本日志：LLM 瞬态重试 / 格式修复、蒸馏失败与判重、`store` 提示 | 看应用内部发生了什么；标准库 `RotatingFileHandler`，**5 MB × 3 份** |
| `logs/asrag.log` | 命名空间根 logger `asrag` 的兜底 handler | 没有专属文件的 `asrag.*` logger（如 `asrag.bridge` 的检索记录） | 桥接 / 召回侧文本日志 |
| `logs/asrag-<component>.log` | `rag.logkit.get_logger(component, log_dir)`，并设 `propagate = False` | `ingest` / `eval` / `search` 等组件的文本日志 | 组件级隔离（这些记录不会再进 `asrag.log`） |
| `logs/engine.log` | `engine_api._log_file()` | 引擎门面的历史日志文件（v2.8 起进程内直调，**通常为空**） | 排查引擎层问题优先看 `mcp.log` / `asrag*.log` |
| `logs/tasks/<job_id>.log` | `logs.append_task_line(job_id, line)`（`web/app.py:_logged_task()` 逐行转写） | 看板后台任务的**完整输出**（纯文本，非 JSONL） | 页面关掉 / 进程中断后追溯 |
| `logs/wiki_trigger_state.json` | `wiki_triggers.state_path()`；同目录的 `wiki_update.lock` 走 `lock_path()` | 触发状态（`last_update_at` / `update_started_at` / `last_error` / `fired`）与单飞行锁。两者都**惰性派生自 `logs.log_dir()`**（不是相对 CWD 的 `Path("logs")`，所以跟随 `AGENTMEMHUB_LOG_DIR` 与数据目录迁移） | 不是日志，但排查触发器必须一起看 |

实盘核对（2026-09-27）：`logs/` 下另有 `asrag-eval.log` / `asrag-ingest.log` / `asrag-search.log`；
**没有** `asrag-bridge.log`（`asrag.bridge` 没走 `logkit`，它的记录在 `asrag.log`）；**没有** `logs/archive/`（尚未滚动过）。

**日志目录在哪、怎么搬**：`logs.log_dir()`（`agentmemhub/logs.py`）按优先级三档 ——
① `AGENTMEMHUB_TEST_LOG_DIR`（**沙箱专用**，由 `tests/conftest` 的 autouse 夹具置位，
逃逸线程与子进程也躲不开）→ ② `AGENTMEMHUB_LOG_DIR`（**生产覆盖**，2026-12 新增，默认不设）
→ ③ `<程序根>/logs`。第 2 档存在的理由：`logs` 配置段**没有 `dir` 键**（只有 `rotate` 与
`files`），而多套数据（如 `database_slim/` 那套精简版，配合 `AGENTMEMHUB_CONFIG` 指向另一份
yaml）必须各有自己的日志目录 —— 共用 `logs/` 会让两边看到**对方的** `wiki_trigger_state.json`，
静默误判"已是最新"而不编译。真实判定在 `resolve_log_dir()`，`log_dir()` 只是薄包装
（测试里 `monkeypatch.setattr` 换掉的就是后者）。

## 3. 标准头五项

`logs.standardize(entry, *, msg="", level="info", depth=3)` 补齐的五个字段：

| 键 | 类型 | 来源 | 含义 |
|---|---|---|---|
| `ts` | float（epoch 秒） | `out.setdefault("ts", round(time.time(), 3))`；调用方显式给了不覆盖 | 事件发生时刻。`audit_*` 的调用点多数显式传 `ts=round(time.time(), 3)`（毫秒 3 位小数）；`record()` 传的是 `time.time()` 原值（微秒级，实测 web.log 形如 `1789656947.075757`） |
| `level` | str，`debug` / `info` / `warn` / `error`（小写，`logs.LEVELS`） | 显式 `level` > `ok=False` / `error` > 错误事件名 > `info` | 等级；非法值回落 `info`（实测 `"VERBOSE"` → `info`） |
| `module` | str，`__name__` | `caller_site(depth)` 用 `sys._getframe` 取**业务调用点**（不是日志模块自己） | 哪个模块打的点 |
| `line` | int | 同上 | 业务调用点的行号 |
| `msg` | str | `audit_*` 各自渲染（`_mcp_msg` / `_memory_msg` / `_wiki_msg`）或调用方显式 `msg` / `message` | **单行可读摘要**，正文仍在业务字段里 |

`depth=3` 是同口径约定：`caller_site(0)` ← `standardize(1)` ← `audit_xxx`/`record(2)` ← 业务代码(3)。
取栈失败一律返回 `("", 0)` —— 日志设施绝不能因为取栈失败把业务写挂。

**level 推断规则**（`logs._level_of()`，按顺序，先命中先用）：

1. 显式 `level` 且在 `LEVELS` 里 → 用它；
2. `entry["ok"] is False`，或 `error` 非空 → `error`；
3. `event` 命中该流的错误事件表，或以 `_error` / `_fail` 结尾 → `error`；
4. 其余 → `info`。

wiki 流的错误事件表是 `_WIKI_ERROR_EVENTS = ("page_fail", "run_aborted", "domain_write_skipped")`。
`mcp.log` / `memory.log` 没有额外错误事件表，只有第 2 条（`ok=False` / `error`）生效。

**`msg` 的截断**（`_clip()`）：换行替换为空格、去首尾空白；超过 `MSG_MAX = 200` 时截断并追加 `…`。
它在 `standardize()` 里对**所有**入口统一生效 —— `audit_mcp` / `audit_memory` / `audit_wiki`
与 `record()` 都要把摘要**经 `msg=` 参数传进去**（调用方可以自己算摘要，但别自己塞进 entry：
`standardize` 见 entry 里已有 `msg` 就认为"给过了"，会跳过 `_clip`）。

> **2026-10-04 体检修正**：`record()` 此前正是"自己塞进 entry"，于是绕开了 `_clip`
> —— 实盘 `web.log` 里躺着带 `\n`、超 200 字（末尾还接 600 字终态文本）的条目。
> 现已统一口径，`test_record的摘要同样截断不换行` 守着它。

**`module` / `line` 的取法**：由调用栈取**业务调用点**（`standardize(depth=3)`）。
`depth` 的语义是 **`caller_site` ← `standardize` ← `audit_xxx` ← 业务代码**；所以
**中间多包一层就必须自己 +1** —— `wiki_triggers._audit()` 没 +1 时，触发器流
（`trigger_check` / `trigger_skip` / `trigger_update_*`）的 `line` 恒为
`wiki_triggers.py:334`，标准头里的"行号"等于作废（2026-10-04 体检修正，
`test_包装层审计不吞调用点行号` 守着它）。`audit_wiki(entry, depth=N)` 因此留了
`depth` 形参给包装层用。

### 文本与 JSONL 两种形态的差异

| | JSONL 事实流（`mcp|memory|wiki|web|cli`.log） | 文本日志（`agentmemhub.log` / `asrag*.log`） | 任务日志（`logs/tasks/<id>.log`） |
|---|---|---|---|---|
| 格式 | 一行一个 JSON 对象 | `%(asctime)s %(levelname)-5s [%(name)s:%(lineno)d] %(message)s` | `YYYY-MM-DD HH:MM:SS INFO [module:line] 内容` |
| 字段来源 | `logs.standardize()` 注入标准头 | 标准库 `logging` 的 formatter | `logs.append_task_line()` 手工拼前缀（`caller_site(2)` 取调用点） |
| 等级 | `level` 字段 | `levelname`（`INFO` / `WARNING` / `ERROR`） | **固定 `INFO`**（逐行透传第三方/子进程文本，没有等级语义） |
| 行号 | `line` 字段 | `%(lineno)d`（Python 自己给的） | `[module:line]` 取的是**转写者**的调用点，不是子进程的 |
| 滚动 | `logs.rotate` 策略（见 §4） | 标准库 `RotatingFileHandler`：5 MB × 3 份（`agentmemhub` / `asrag` 根 handler；`logkit` 同参数） | 一次性文件，按 `keep_days` **直接删**（`prune_task_logs()`） |
| 读取 | `read_mcp_audit` / `read_memory_audit` / `read_wiki_audit`（坏行跳过，不让一行损坏拖垮整个查询） | 直接读文本 | `logs.task_log_tail(job_id, limit=40)` |

两处格式串**必须一致**（代码里各写了一次，注释也说明了这一点）：
`logs._TEXT_FORMAT`（`agentmemhub/logs.py`）与 `rag.logkit._FORMAT`（`agentmemhub/rag/logkit.py`）。

## 4. 滚动、归档与清理

配置读 `agentmemhub.yaml` 的 `logs` 段 → `config.DEFAULT_LOGS`（`agentmemhub/config.py`）。
生效策略由 `logs.rotate_policy(name)` 解析：`{**logs.rotate, **logs.files.<name>}`，单文件里没写的项回落全局。

| 配置键 | 默认值 | 行为 |
|---|---|---|
| `logs.rotate.max_mb` | `5` | `> 0` → 按**大小**滚动；**这是最高优先级**（配了它，`daily` 被忽略） |
| `logs.rotate.daily` | `false` | 无大小规则时为真 → 按**自然日首次写入**滚动（用文件 mtime 的日期判定，不需要额外状态文件） |
| `logs.rotate.keep_days` | `30` | 归档目录保留天数，超期删最旧；`0` = 不限。对 `tasks` 的含义是"按天直接删任务日志" |
| `logs.rotate.compress` | `false` | `false` → 归档保留**原始文件**（`path.rename(dest)` 直接搬走）；`true` → gzip 后删原文件（配置位已预留） |
| `logs.rotate.archive_dir` | `"archive"` | 归档根目录（相对日志目录） |
| `logs.files.<日志名>` | `{}` | 单文件覆盖，代码注释给的例子：`{wiki: {max_mb: 10}, tasks: {daily: true}}` |

**滚动规则二选一**（不会同时命中）：`max_mb > 0` → 按大小；否则 `daily` 为真 → 按自然日；两者都没配 → 不滚动。
时间维度的最低单位是**一个自然日（24 小时）**，没有小时级细粒度。

- 归档路径：`<日志目录>/<archive_dir>/<日志名>/<日志名>.<YYYYmmdd_HHMMSS_mmm>`（先按日志名分文件夹）。
  时间戳精确到**毫秒**：秒级精度下，清理腾出的旧名字会被下一次滚动重用，归档名会指向不同内容。
  同一毫秒内第二次滚动时追加 `_1` / `_2`…
- 清理：`_prune_archive(name, pol)` 按 `keep_days` 删归档目录里超期的文件；`keep_days <= 0` 直接返回。
- 触发时机：`_append_line()` 在**每次追加前**调 `_maybe_archive()`；文件不存在或大小为 0 时直接返回。
- 只有经 `_append_line(..., name=...)` 写的日志（`mcp` / `memory` / `wiki` / `web` / `cli`）参与 `logs.rotate`；
  任务日志走 `append_task_line()` → `_append_line()`（不传 `name`，所以不滚动，靠 `prune_task_logs()` 按天删）。
  `agentmemhub.log` / `asrag*.log` 走标准库 handler，**不受 `logs.rotate` 管辖**。

当前 `agentmemhub.yaml` **没有 `logs` 段**（实测：该文件里搜不到 `logs` / `rotate` / `max_mb` / `keep_days`），
因此全部走内置默认值。

## 5. 事件字典

只有 `wiki.log` 与 `memory.log` 的条目带 `event` 字段；`mcp.log` 用 `phase`，`web.log` / `cli.log` 用 `actor` + `msg`
（见 §5.3 / §5.4）。本节的事件名全部来自代码 grep，**不含仅测试文件里出现的值**
（`tests/test_logs_format.py` 用过 `event="note"`、`"x"`、`"a"`、`"b"`，生产代码没有写入点）。

### 5.1 `logs/wiki.log`（38 个事件：23 个流水线 + 15 个离线批处理）

| event | 所属流 | 关键字段 | 含义 | 排查用途 |
|---|---|---|---|---|
| `run_start` | wiki.log | `script`（`wiki_compile` / `wiki_aggregate`）、`out` / `src` / `db`、`sessions` / `skipped` / `todo`、`workers`、`thinking`；聚合侧还有 `stage` / `limit` / `domain` / `batch` | 一轮编译开始 | 确认"这轮到底起来了没有"、并发与处理范围 |
| `progress` | wiki.log | `script="wiki_compile"`、`target="<source>/<cid>"`、`message` | 会话内逐组进度（一个 101 条的会话要几十次 LLM 调用） | **唯一能区分"在正常推进"与"卡死了"的信号**（曾因此误判并杀掉两次正在正常工作的编译） |
| `session_done` | wiki.log | `script`、`source`、`cid`、`memories`、`pages`、`seconds` | 单会话编译成功（全量并发与单会话直调两处都写） | 逐会话进度与产出页数 |
| `session_fail` | wiki.log | `script`、`source`、`cid`、`memories`、`error` | 单会话编译失败（`level=error`） | 断在哪、为什么；失败项同时进 `failures.jsonl` 的 `stage='l1'` |
| `call` | wiki.log | `tag`（归域/细分/编译等）、`ok`、`attempt`、`seconds`、`error`、`usage`（`calls`/`prompt`/`completion`/`reasoning`/`cached_hit`/`cached_miss`/`seconds`） | 第二级**每一次** LLM 调用（成功与失败都记，`usage` 是相对本次调用的**增量**） | 把成本与重试归因到具体步骤；`attempt > 1` 说明脚本层重试兜住了"模型返回空内容"这类不触发内部重试的错误 |
| `domain_planned` | wiki.log | `name`、`pages` | 一个域细分完成、计划出 N 页 | 域级进度；并 `fl.resolve("l2-plan", name)` 销账 |
| `page_done` | wiki.log | `domain`、`title`、`merged`、`truncated` | 一个最终页编译完成 | 页面级进度；`merged` = 合并了几个源页 |
| `page_fail` | wiki.log | `domain`、`title`、`error` | 单个最终页编译失败（`level=error`，属错误事件表） | 哪些页没出来；同时进 `failures.jsonl` 的 `stage='l2-compile'` |
| `domain_write_skipped` | wiki.log | `domain`、`reason`（`page_collapse` / `swap_failed`）、`old_pages`+`new_pages`（崩塌时）、`error`（换入失败时） | 该域**跳过写盘、保留旧产物**（`level=error`，属错误事件表）：`page_collapse` = 页数崩塌保护；`swap_failed` = 整域换入失败（如该域文件被 Obsidian 占着，`rename` 报 WinError 5） | 两类都是**保护生效**而非产物损坏；该域不进新基线 → 下轮自动重试；同时进 `failures.jsonl` 的 `stage='l2-write'`；该域**下轮换入成功后自动销账**（`fl.resolve()`，2026-10-08 起 —— 此前只进不出，会攒"幽灵失败"） |
| `run_aborted` | wiki.log | `script="wiki_aggregate"`、`stage="l2"`、`reason`、`degraded`、`tasks`、`missing`、`domains` | 写盘前的中止闸触发 → **本轮完全不写盘**（`level=error`，属错误事件表）。`reason` 两个取值：`degrade_ratio`（降级页占比超阈值）/ `domain_missing`（全量重建时**有域整域没产出**，见 `_domain_missing_abort`） | 上游 LLM 故障或不完整的判据；旧产物与旧基线都保留，下次写入自动重试 |
| `run_end` | wiki.log | `script`、`ok` / `failed`（L1）或 `domains`（L2）、`pages`、`skipped`、`seconds`、`call_seconds`、`usage` | 一轮结束汇总 | 花了多少 token / 钱；`seconds` 是**墙钟**（机器休眠会撑大）、`call_seconds` 是**累计调用耗时**（真实在等 LLM 的时间），两者并列防误判 |
| `manifest` | wiki.log | `script`、`stage`（`l1` / `l2`）、`n_inputs`、`domains`（L2） | 编译清单（`manifest_l1.json` / `manifest_l2.json`）已写 | 与 `align` 的 diff 锚点；没有它，"库改了什么"无从得知 |
| `link_check` | wiki.log | `ok`、`available`、`unresolved_targets`、`unresolved_links`、`error`、`note` | Obsidian 权威口径的产物链接验收 | `[[…]]` 是否点得开；`available=False` 表示**没法验**（不是失败），`ok=True` 才是唯一通过标准。**未验成时 `error` 留空、原因放 `note`、`ok=True`** —— 否则标准头自动判 `error` 级，每轮更新都刷一条假告警（2026-10-19 修） |
| `linkfix_error` | wiki.log | `ok=false`、`error`（`类型: 消息`）、`mode`（`online` / `offline`） | `wiki_linkfix.run_fix()` **抛异常**（2026-12-17 起兜住） | 页面已写盘、本轮仍刷新 L2 基线（与离线的落盘口径一致）→ 互链可能残留未修；看 `error` 后手跑 `scripts/wiki_linkfix.py --dir <L2目录>` 复查。本事件**不阻断**更新，`update()` 的 `linkfix.error` 与 `hints[]` 也同时可见 |
| `page_index` | wiki.log | `ok`、`seconds`、`pages`、`inserted`、`updated`、`unchanged`、`removed`、`skipped_empty`、`error` | 页面层投影进召回面（L2 知识页 → `units`） | 收尾那段空窗期的判断依据。⚠️ `seconds` 只反映**变化页**的开销（2026-10-20 起只重算变化页；此前是整库重编码，实测 626 页要 188 秒）—— 它变大说明"这轮真的改了很多页"，不是"投影变慢了" |
| `trigger_check` | wiki.log | `hook`（`write` / `manual`）、`should_run`、`reasons[]`、`due_slots[]`、`dirty`、`last_update_at` | 触发器判定结果，**不跑也记** | 回答"某次为什么触发 / 为什么没触发"，不必靠 `fired` 记录反推 |
| `trigger_skip` | wiki.log | `hook`、`message` | 单飞行锁没拿到（可能来自其它进程），本次跳过 | 区分"没触发"与"被跳过"（并发时"本次没跑"此前完全查不到） |
| `trigger_update_start` | wiki.log | `hook`、`reasons[]`、`dirty` | 判定通过、开始跑 `wiki.update()` | 补上从判定到第一次 `run_start` 之间的断档（update 内部还有快照、align、投影） |
| `trigger_update_end` | wiki.log | `hook`、`seconds`、`updated`、`dirty_sessions`、`l1_recompiled`、`l1_failed`、`l2_domains`、`l2_pages`、`l2_aborted`、`l2_skipped[]`、`page_index_seconds`、`hints[]` | 触发驱动的增量更新**成功**汇总 | 一次触发到底做了什么（此前只能去流水线日志里拼） |
| `trigger_update_error` | wiki.log | `hook`、`error`、`seconds`、`reasons[]` | `wiki.update()` 抛异常（`level=error`） | MCP 那条 daemon 路径会丢弃返回值，这条是它**唯一的**留痕 |
| `trigger_fired_skipped` | wiki.log | `hook`、`l1_failed`、`reasons[]` | L1 有会话编译失败 → 不算成功、不消耗当日触发额度 | "部分失败不算成功"的判据；下次写入自然重试 |
| `trigger_error` | wiki.log | `hook`、`error`；MCP 侧另有 `stage="mcp_probe"` | 触发器外层兜底异常 | 连 `on_memories_written()` 都没兜住的情况（正常结果由 `trigger_check` / `trigger_update_*` 覆盖） |
| `stop_requested` | wiki.log | （无额外业务字段；`ts`/`level`/`module`/`line` 为标准头） | 有人通过 `POST /api/wiki/trigger/stop` 或 `wiki_triggers.request_stop()` 请求停止正在进行的 wiki 更新 | 只是**请求**：旗标在 `logs/wiki_update.stop`，`wiki.update()` 到下一个阶段边界才收工（不硬杀线程）。响应 409 表示当时没有在跑的更新、不会写本事件；状态看 `status()["in_progress"]["stop_requested"]` |

**批量任务事件**（6 个，2026-09-29 随 M0 落地，写点在 `agentmemhub/batch_client.py::_audit`）：

| event | 所属流 | 关键字段 | 含义 | 排查用途 |
|---|---|---|---|---|
| `batch_upload` | wiki.log | `file_id`、`bytes`、`seconds` | 批次输入 JSONL 已上传（文件 30 天后过期） | 上传是否成功、文件多大；`file_id` 是后续建任务的凭据 |
| `batch_create` | wiki.log | `batch_id`、`status`、`completion_window`、`n_requests`、`name`、`seconds` | 批量任务已建（成功码 **HTTP 201**，初始 `status=created`） | 花钱的起点；`n_requests` 应与 `batch_retrieve` 的 `counts.total` 一致 |
| `batch_retrieve` | wiki.log | `batch_id`、`status`、`counts{total,completed,failed}`、`seconds` | 查一次任务状态 | 回答"离线任务等了多久、进度几比几"（`counts` 直接来自厂商） |
| `batch_list` | wiki.log | `n`、`seconds` | 列最近任务（**建任务超时后的对账**） | 与 `client.find_batch()` 配合确认"到底建成没"，避免重复提交、重复计费 |
| `batch_cancel` | wiki.log | `batch_id`、`status`（`cancelling` / `cancelled` / `not_found`） | 取消任务（**异步**：先 `cancelling`，再查才 `cancelled`） | 作废回池的依据；`not_found` 表示任务已消失 |
| `batch_download` | wiki.log | `file_id`、`bytes`、`lines`、`seconds` | 下载成功 / 错误结果文件 | 回读了多少条；与 `batch_create` 的 `n_requests` 比对可发现缺失 |
| `offline_submitted` | wiki.log | `batch_id`、`stage`、`n_requests`、`n_domains`、`seconds`；**失败时**带 `ok=False` + `error` | 离线**提交轮**结束：活已交出去、结果还没回来（**不是失败、不阻塞**；本轮不刷 manifest、不跑 linkfix） | 这是"离线模式跑了一轮"的唯一锚点；`ok=False` 表示运行器没抛 `PendingError`（实现有问题，本轮其实什么都没提交） |
| `batch_import` | wiki.log | `n_jobs`、`n_consumed`、`n_voided`、`n_waited` | 一次**回读**的汇总（`agentmemhub/wiki_batch.import_results`） | 回答"离线任务等了多久、这轮取回来多少、作废了几个" |
| `batch_consumed` | wiki.log | `batch_id`、`file_id`、`kind`（`output`/`error`）、`n` | 从某个结果文件取到并解析了 N 条结果 | 成功文件与错误文件**是两份**，`kind` 区分；两边都不为空才算真的消费完 |
| `batch_voided` | wiki.log | `batch_id`、`stage`、`status`、`n_domains` | 任务被**作废**（终局：失败/过期/取消）→ 它覆盖的域回到待更新池 | 这是"这批要重跑"的依据；配合通知一起看（人会收到 `warning`） |
| `batch_expired` | wiki.log | `batch_id`、`stage`、`expire_at` | 任务**过期**（厂商侧 `expired`，等于没在窗口内跑完） | 反复出现说明 `completion_window` 太小或厂商资源紧张；调大窗口后重新提交 |
| `offline_written` | wiki.log | `domains`、`pages`、`degraded` | 离线**落盘轮**完成：编译结果已组装成页面并写盘 | 三段式的终点；`degraded > 0` 说明有页面走了 fail-open 拼接（结果缺失/失败）—— 不丢内容，但质量不如正常编译 |
| `batch_expire_warn` | wiki.log | `batch_id`、`stage`、`hours_left`、`expire_at`、`n_requests` | 任务**即将过期**（距 `completion_window` 不足阈值，默认 6 小时）→ 已发一条 `warning` 通知 | 提前几小时知道，才能决定"调大窗口重提"还是"先忙别的"。**每批只记一次**（靠 `BatchJob.warned_expire` 持久化去重，因为收割是高频事件） |
| `batch_repair` | wiki.log | `ok`、`custom_id`、`error` | 一条坏 JSON 走了 **`repair_model` 兜底**（离线回读时才做） | `ok=False` 说明修复也失败（原文仍保留，下轮可再修或重试）。为什么需要它：实时路一直有这一步，离线路此前缺，同一条输出会在两条路上质量不同 |
| `batch_repair_done` | wiki.log | `tried`、`repaired`、`max_repair` | 一次回读的**修复汇总**（只在本轮真有坏 JSON 时记） | `tried < repaired` 说明部分没救回来；`tried == max_repair` 说明**撞了单轮上限**（`wiki.batch.max_repair`），其余留给下轮 |

### 5.2 `logs/memory.log`（7 个事件）

| event | 所属流 | 关键字段 | 含义 | 排查用途 |
|---|---|---|---|---|
| `write` | memory.log | `memory_id`、`content_hash`、`source`、`conversation_id`、`type`、`confidence`、`topic`、`result`（`inserted` / `revived` / `duplicate`）、`slice_key`、`content`（**全文**）、`chars`、`path`；**有来源会话时**追加 `source_session_id`（`dsh:<会话ID>`，空值不写该字段）；Agent 直写经 `audit_extra` 追加 `trace_id` / `importance` / `value` / `tags` / `actor` / `source_session_origin` / `source_project_origin` / `ttl_days`（**只在传了且非 0 时有意义**，记的是原始天数入参而非到期 epoch） | 一条记忆**落表**（`distilled_memories`）的事实；`result` 区分新增、归档条目复活、同内容重复写入尝试；`source_session_origin` 是来源会话的取值来源（`param` 调用方传入 / `inferred` 服务端推断 / `none`），`source_project_origin` 是**项目桶**的取值来源（`param` 显式传入 / `activity` 活动推断 / `workspace` 回退工作区 / `none` 都没有） | 回答"当时到底写进去了什么"；`duplicate` 解释"为什么新增数为 0"；`slice_key`（直写为 `mcp:<hash>`）可溯源到 MCP 的 `trace_id`；**两个 `*_origin` 字段是填充率与推断占比的唯一统计口径**（如 `rg '"source_project_origin": "activity"'` 看活动推断命中率） |
| `read` | memory.log | `path`（`mcp` / `http`）、`actor`（Agent 名 / `panel`）、`query`、`top`、`hits`、`origin_filter` / `kinds{}`、`elapsed_ms` | 一次记忆**检索**；读也留痕 | 区分"没写过"与"写了但没召回"——对比 `write` 的 `content` 与 `read` 的 `query` / `hits` |
| `conflict_detected` | memory.log | `conflict_id`、`unit_new`、`unit_old`、`kind`（`conflict` / `evolution`）、`rule_hit`（命中的规则名）、`similarity` | 规则层判定出**一条新旧矛盾**（M2）；只在真正插入新纪录时写，重复扫描不重复记 | 回答"这条冲突哪来的、按哪条规则判的"；`rule_hit` 分布是调规则精度的唯一依据（§11.3 的四轮收敛就靠它） |
| `lifecycle_archive` | memory.log | `unit_ids`（实际归档的）、`by`（`panel` / `cli`）、`reason`、`requested`、`changed`、`skipped`、`errors`、`ok` | 人工**归档**一批记忆（M3）：召回层 `manual_value=0` + wiki 层 `wiki_ignore_at`，双投影一起锁 | 归档是不可逆动作里**最常做**的那个，必须能回答"谁在什么时候归档了什么"；`skipped` / `errors` 区分"没做"与"做失败" |
| `lifecycle_restore` | memory.log | `unit_ids`、`by`、`requested`、`changed`、`skipped`、`errors`、`ok` | 人工**恢复**归档（M3）：清 `manual_value` 与 `wiki_ignore_at` | 与 `lifecycle_archive` 配对使用，用于回答"这条为什么又出现了"；恢复会让下次增量把受影响页面重编 |
| `lifecycle_conflict_resolve` | memory.log | `conflict_id`、`action`（`superseded` / `kept_both` / `dismissed`）、`by`、`changed` | 人工**处置**一条冲突（M3 起统一经 `lifecycle` 层） | `changed=false` 说明该冲突已被处置过（幂等），不是失败 |
| `expire` | memory.log | `now`（判定用的 epoch）、`expired`（到期条数）、`removed`（实际从 `units` 删掉的投影行数） | **TTL 到期退场**（P1b-2）：把 `expires_at` 已到的记忆从召回投影里移除；**账本一行不删**、`status` 不变 | `expired > 0 但 removed == 0` = 到期条目本来就没投影过（正常）；`removed` 是双投影之和（`dst_` + `mcp_`）。只在**真有删除**时写，否则每次 `memory_save` 都刷一条噪声 |

> **为什么生命周期事件进 `memory.log` 而不是 `web.log`**：归档/恢复改的是**数据结构本身**
> （`unit_values` / `distilled_memories`），与"谁在哪个接口点的"无关 —— 排查时要能和
> `write` / `read` 排在同一条时间线上看。`web.log` 只记接口层动作。

`path` 由 `logs.memory_path()`（contextvar）标记，未标记时为 `unknown`。内容记**全文**是有意的：
蒸馏记忆受 `distill.CONTENT_MAX = 120` 的代码级硬截断（实测没有任何模型稳定遵守提示词，故由代码兜底），
而直写记忆没有这层限制（实测一条 698 字），
所以日志膨胀靠**单文件上限 + 轮转**兜底，而不是靠"记忆一定很短"的假设。

### 5.3 `logs/mcp.log`（无 `event` 字段，靠 `phase` 配对）

每次工具调用写**两条**，用 `call_id` 关联；只记结果的话，"发起了却没有返回"（超时、进程被杀）就完全无迹可寻。

| phase | 所属流 | 关键字段 | 含义 | 排查用途 |
|---|---|---|---|---|
| `call` | mcp.log | `kind="mcp"`、`call_id`、`tool`、`agent`、`ts`、`args` | 工具调用**发起** | 谁·何时·调了什么·参数是什么；Agent 的意图在 `args.note` |
| `result` | mcp.log | `call_id`、`tool`、`agent`、`ok`、`elapsed_ms`、`error`（失败）或 `digest{trace_id, hits}` + `result_head`（成功） | 工具调用**返回** | 成败与耗时；`digest` 从结果文本里轻量提取关键标识 |

`args` 经 `_audit_args()` 处理：`content` 换成 `content_chars` + `content_head`（正文全文已在记忆库，
凭 `trace_id` 可回查，日志里再存一份既冗余也让敏感内容二次落盘）；其余长度 > 300 的字符串截到 300 加 `…`。
`result_head` 上限 `_AUDIT_TEXT_CAP = 400`。

### 5.4 `logs/web.log` 与 `logs/cli.log`（操作记录无 `event` 字段；配置审计例外，见 §5.8）

这两份是 `logs.record(msg, level, actor, dest)` 写的"操作记录"，靠 `actor`（`web` / `cli` / `mcp`）与 `msg` 前缀区分。
按 `msg` 前缀归类（全部来自代码 grep）：

| 前缀 / 形态 | 流 | 关键字段 | 含义 |
|---|---|---|---|
| `提交任务：<名称>（id=<job_id>）` | web.log | `ts` / `level` / `msg` | 面板提交一个后台任务（采集、写入记忆、评分、清洗、排除、蒸馏、补向量、wiki 补跑、wiki 增量更新、回滚快照） |
| `开始：<名称>（id=<job_id>）` | web.log | 同上 | 任务真正进入执行 |
| `完成：<名称>（id=<job_id>）\n<终态文本末尾 600 字>` | web.log | 同上（**带换行、可能超 200 字**） | 任务成功结束，附结果摘要 |
| `失败：<名称>（id=<job_id>）→ <异常>` | web.log | `level="error"` | 任务抛异常（`_logged_task` 包装器写） |
| `记忆打分：trace=<id> <极性\|取消反馈>（状态式=…，幅度 …）` | web.log | `msg` | 面板点赞 / 点踩成功落库（`polarity` 与 `revoke` 都写在 `msg` 里） |
| `记忆加权：trace=<id> → 锁定 <value>\|清除手动设定` | web.log | `msg` | 面板手动加权 |
| `索引清理失败 <source>/<cid> turn=<turn_key>` | web.log | `level="error"` | 删除会话时清理索引失败 |
| `ingest sources=… full=… → N 会话, M 事件`、`sync → …`、`clean(…)`、`rebuild(…) → …`、`score(<mode>) → …`、`distill(<mode>) → …`、`weight <ref> → value=… clear=…`、`vectorize … completed=…` | cli.log | `ts` / `level` / `actor="cli"` / `msg` | CLI 与控制台的 `_cli_log()` 结果摘要（失败时 `level="error"`，`distill` 未执行时 `level="warn"`） |
| `memory_save 写入未生效 id=… imported=0 skipped=…`、`memory_save 蒸馏表同步失败 id=…: …` | cli.log | `actor="mcp"`、`level="error"` | MCP 直写记忆的两条失败提示（写进 cli.log 而不是 web.log：不面板化） |
| `看板启动（控制台）→ PID … 端口 …`、`看板停止（控制台）→ …`、`clean（控制台）→ …` 等 | cli.log | `actor="cli"` | 交互式控制台（`console.py`）的动作 |
| `拒绝请求：Host 不在本机回环白名单（host=… method=… path=…）`、`拒绝跨站请求：Origin 不匹配（host=…）`、`拒绝跨站请求：Sec-Fetch-Site=…`、`拒绝 wiki 产物目录：…`、`拒绝 wiki 对齐 db：…`、`请求停止 wiki 更新（下一个阶段边界收工）` | web.log | `level="warn"`（最后一条为 info） | 2026-12-17 新增的 HTTP 边界日志：Host 白名单 / 同源校验 / wiki 路径守卫拒绝时留痕；停止请求写一条操作记录。排查"为什么 403/400"先看这里 |

### 5.5 `logs/tasks/<job_id>.log`

无 `event` 字段，纯文本行：`YYYY-MM-DD HH:MM:SS INFO [module:line] 内容`。
`module` / `line` 取的是 `append_task_line()` 的**调用点**（`web/app.py` 的 `emit_full`），
所以它是"哪个组件在转写这些行"，不是子进程自己的位置。等级固定 `INFO`。

（待核实：现存 `logs/tasks/*.log` 实盘是旧格式 `[HH:MM:SS] 内容`，没有日期/等级/模块/行号 ——
应属格式变更前的历史遗留文件，只是按 `keep_days` 还没被清掉；未逐个核对每个文件的写入时刻。）

### 5.6 `logs/notify.log`（1 个事件）

| event | 所属流 | 关键字段 | 含义 | 排查用途 |
|---|---|---|---|---|
| `notify_write` | notify.log | `ok`（落库成功否）、`level`、`category`、`title` | 发了一条通知。**通知本身**落 SQLite `database/notify.db`（有已读态、可筛选）；这条是"谁在何时发了什么、落库成没成功"的**事实流水** | `ok=False` 说明走的是**降级路径**（落库失败，正文在 `logs/notify_fallback.jsonl`）——此时通知查不到，只能从降级文件里捞 |
| `notify_write`（`deduped: true`） | notify.log | 同上 + `deduped` | **去重命中**：同一 `(category, title)` 在 `notify.dedup_window_s`（默认 300 秒）内已发过 → 不再落库、不再推送 | 排查"为什么少了一条通知"时看它；返回 `True` 表示"这条已被代表"，**不是失败** |
| `notify_push` | notify.log | `ok`（推成功否）、`channel`（目前恒为 `pushplus`）、`level`、`category`、`title`、`error` | 把通知**推到微信**（Pushplus）的结果 | `ok=False` 时看 `error`：`disabled`/`no_token` 是没配，`circuit_open` 是**失败熔断**（同一渠道连续真实失败 3 次后冷却 600 秒、期间不调通道）、其余是网络或 token 问题。⚠️ **推送失败不影响落库** —— 通知仍在 `database/notify.db` 里查得到 |

⚠️ **等级写法两条流不同**：通知 API 用 `warning`（更标准），写进本流时由
`logs.audit_notify()` 映射成日志流的 `warn`。**映射必须在进 `standardize` 之前做** ——
它的规则是"`entry["level"]` 优先于传参的 `level`"，而 `warning` 不在日志流的
`LEVELS`（`debug/info/warn/error`）里，不先改写就会被静默回落成 `info`（实测踩过）。

### 5.7 `logs/feed.log`（8 个事件，2026-10-12 随 M1/M2 落地；2026-10-15 补 `feed_batch`）

投喂是**长流程**（原件落盘 → 转译 → 发布），每一步都可能失败；`database/materials.db`
记的是**当前状态**，本流记的是**过程** —— 排障要过程、查询要状态，两者互补。

| event | 关键字段 | 含义 | 排查要点 |
|---|---|---|---|
| `feed_received` | `doc_id` `ref` `raw_path` `bytes` `sha256` | 原件已入 `raw/`（内容寻址） | **这一步之后原件就保住了** —— 即使后续全败，也能换转换器重转 |
| `feed_converted` | `converter`（`名字@版本`）`title` `chars` `quality` `warnings` | 转译完成 | `converter` 是**重转判据**；`warnings` 非空说明质量存疑（别只看 `quality`） |
| `feed_published` | `kb_path` `quality` `low_quality` | 最终 md 已写进 kb 目录 | `low_quality=true` ⇒ 建议人工复核（`feed list --low-quality`） |
| `feed_failed` | `error` `error_kind` `retryable`（`level=error`） | 任一步失败 | **`error_kind` 决定处置**（全表见 `docs/modules/feed.md` §9）：`unsupported`/`encrypted` 换输入（重试无用）、`needs_ocr`/`needs_renderer` 是**能力缺口**（原件都在，接上通路可 `feed retry`）、`convert` 可重试、`empty` 不可重试、`registry`/`crash` 是代码 bug |
| `feed_skipped` | `reason="duplicate"` | 同字节已投喂过（幂等命中） | **不是失败** —— 内容没变就复用既有产物 |
| `feed_retracted` | `doc_id` `kb_removed` `raw_kept=true` | 撤下投喂内容（可恢复） | 交付物删了、**原件仍在** ⇒ `feed retry` 能把同一份重新发布出来 |
| `feed_forgot` | `doc_id` `kb_removed` `raw_removed` | 彻底清除登记 | ⚠️ `raw_removed=true` 表示**原件已被删**（不可恢复）—— 只有显式 `--purge` 才会 |
| `feed_batch` | `total` `ok` `skipped` `failed` `dry_run` | **批量投喂的汇总**（一批一条，不是每份一条） | 单份的过程在各自的 `feed_*` 事件里；这条回答"这批投了多少、失败几份"。批量的**通知**也只发这一条汇总（逐条推会刷爆手机） |

⚠️ **`depth` 必须算对**：`feed.service._audit()` 是包装层，所以传 `depth=4`。
不 +1 会让本流**所有事件的 `line` 恒等**、字段作废 —— 同一坑 2026-10-04 在 wiki 流
踩过（commit `78a6e02`），2026-10-12 在 feed 流又犯一次，已补守护测试
（`tests/test_feed_text.py::test_日志_事件行号不是恒等值`）。

### 5.8 配置审计（`config_change` 家族，2026-12-14）

`logs/web.log`（面板 `PUT /api/config`）与 `logs/cli.log`（`agentmemhub config set`、
`scripts/fetch_model.py`）里**唯一带 `event` 字段**的一组，由 `logs.audit_config()` 写。
调用点是 `config_write._audit()` 传 `depth=4` —— 不 +1 的话标准头的 `module`/`line`
会落在 `_audit` 自己那行（恒等值），对排查毫无意义；+1 后指向 `write_key` / `add_model`
里的审计调用行（这与 §5.7 末尾 feed 流踩过的 `depth` 坑是同一个）。

| event | 关键字段 | 含义 |
|---|---|---|
| `config_change` | `path` `old_raw` `new_raw` `file` `backup` `restart_required` `config_env` | 写回成功（info） |
| `config_change_noop` | 同上（无 `backup`） | 值本来就一样，**文件未动** |
| `config_change_rejected` | `path` `raw` `error` | 被拒（warn）：只读 / 未登记 / 类型 / 范围 / 换行注入；**密钥类键的 `raw` 打码成 `***`** |
| `config_change_failed` | `path` `error` | 自检、备份或原子写失败（error）——文件按约定未动 |
| `config_model_added` | `path` `rows` `fields` | `add_model` 往 `rag.models.<id>` 整段新增 |
| `config_model_rejected` | `path` `error` | 模型注册被拒（warn）：非法 id / 空 rows / 已存在 / 文件不存在 |

**为什么要单列这一组**：A2 验收的五个问题里第 ⑤ 问「配置被谁改成了什么」原先没有任何答案
—— 面板改完配置**零痕迹**，只剩一个会被下一次写回覆盖的 `.bak`（实测 2026-12-14：
`fix-config-write` 之前 `config_write.py` 全文 grep 不到一次 log 调用）。`config_change`
这个名字**早在 2026-10 就登记在 §8 的计划表里**，实现时沿用而不是另起新名。
面板确认框会显示**实际**备份名（`config_change.backup` 的 basename），不再是写死的
`agentmemhub.yaml.bak` —— 设了 `AGENTMEMHUB_CONFIG` 时两者不是同一个文件。

## 6. 排查剧本

### ① 这轮 wiki 编译跑到哪了、断在哪

| 步骤 | 命令 / 位置 | 关注字段 |
|---|---|---|
| 这轮起来了没、范围多大 | `rg '"event": "run_start"' logs/wiki.log`（取最后一条） | `script`（区分 L1 `wiki_compile` 与 L2 `wiki_aggregate`）、`todo` / `sessions`、`workers` |
| 是否在推进 | `rg '"event": "progress"' logs/wiki.log` | `target`（会话）、`message`（组级进度）；**没有新 `progress` 才是真卡住** |
| 断在哪个会话 / 哪一页 | `rg '"event": "(session_fail\|page_fail)"' logs/wiki.log` | `source` / `cid` / `domain` / `title`、`error` |
| 是"保护生效"还是真坏了 | `rg '"event": "(run_aborted\|domain_write_skipped)"' logs/wiki.log` | `reason`（`degrade_ratio` / `page_collapse`）、`old_pages` → `new_pages`；这两类**不是产物损坏**，旧产物已保留 |
| 上一轮断在哪（跨进程） | `python -m agentmemhub wiki --action failures --out <产出目录> [--stage l1\|l2]`（读 `<out>/failures.jsonl`，不是 wiki.log） | `by_kind`、`fatal`、`needs_manual`；`quota` / `auth` / `model` 类**停止补跑**，先解决再重试 |
| 触发器这条路 | `logs/wiki.log` 里的链：`trigger_check` → `trigger_update_start` → `run_start` → `run_end` → `trigger_update_end`；再看 `python -m agentmemhub wiki --action triggers` | `reasons[]`、`due_slots[]`、`dirty`、`update_started_at`（"更新进行中"）、`page_index_seconds` |

注意 `run_end` 之后还有一段**页面层投影**（`page_index`，实测 4.5 分钟），期间 wiki.log 会短暂安静 —— 别当成卡死。

### ② 花了多少 token / 多少钱

| 步骤 | 位置 | 关注字段 |
|---|---|---|
| 每轮总量 | `logs/wiki.log` 的 `run_end` | `usage`：`calls` / `prompt` / `completion` / `reasoning` / `cached_hit` / `cached_miss` / `seconds` |
| 真实耗时 vs 墙钟 | 同上 | `call_seconds`（累计调用耗时）对比 `seconds`（墙钟）；实测墙钟曾显示 9.2 小时而实际约 1 小时（机器休眠） |
| 钱 | 同字段 | 由 `agentmemhub/llm.py` 的 `estimate_cost(usage)` 换算：默认 ¥2/M 未命中输入、¥0.04/M 缓存命中、¥8/M 输出（DeepSeek **高峰价**；空闲时段为半价，把三个单价除以 2）。`usage` 里没有价格字段，价格是**换算参数**不是记下来的事实 |
| 单步归因 | `logs/wiki.log` 的 `call` | `tag`（归域 / 细分 / 编译）、`usage`（本次调用的增量）、`attempt`、`ok` |
| 人可读报告 | 脚本控制台（`scripts/wiki_compile.py:_usage_report()`，`wiki_aggregate.py` 复用） | "用量统计"块：调用次数、调用耗时、输入 tokens（缓存命中/未命中）、输出 tokens（含思维链占比）、估算花费 |

`usage_*` 的累计口径在 `agentmemhub/llm.py`：`usage_snapshot()` 读、`usage_reset()` 清零（批量任务开始前）。
累计是**进程级**的，脚本退出即丢 —— 想知道历史某轮花了多少，只能回查那轮的 `run_end.usage`。

### ③ 哪些记忆被写入 / 读取过

| 步骤 | 命令 | 关注字段 |
|---|---|---|
| 全量时间线 | `python -m agentmemhub memory-log --limit 50` | 每行已渲染成 `[写·<path>] id=… source/type 内容摘要 ← result (N 字) [会话 …]` 或 `[读·<path>] q='…' 命中 N 条 {层级分布}`；行尾 `[会话 …]` 是**真实来源会话**（`dsh:<id>`，括号内标 `param` / `inferred`；历史记忆无此前缀）|
| 只看写入 / 读取 | 加 `--event write` / `--event read`；生命周期动作用 `--event lifecycle_archive` 等（事件全集见 §5.2） | — |
| 只看某条路径 | 加 `--path mcp\|http\|distill\|cli\|unknown` | `path` 是协议层用 contextvar 标记的来源 |
| 关键词 | 加 `--grep <关键词>`，或 `--json` 后自己筛 | `content`、`query`、`trace_id`、`slice_key` |
| 溯源到协议层 | 用 `write.trace_id`（直写）/ `slice_key` 去 `logs/mcp.log` 找同一个 `call_id` 的 `phase=call` | Agent 的 `args.note`（意图） |

`write` 的 `result` 三态：`inserted`（新增）、`revived`（归档条目复活）、`duplicate`（同内容已存在，也算一条事实）。
`read` 的 `hits` 是**引擎实际返回条数**，`top` 是回给 Agent 的条数，两者不等是正常的（curate 只做相关度截断）。

### ④ 某次 MCP 工具调用为什么失败

| 步骤 | 命令 | 关注字段 |
|---|---|---|
| 全部失败与无响应 | `python scripts/mcp_log.py --failed` | 只有 `phase=call` 没有 `phase=result` → 渲染为"无响应 ← 只见 call 不见 result（超时/中断？）" |
| 按工具筛 | `--tool memory_save` | — |
| 看某次全貌 | `--call <call_id>`（支持前缀） | `phase=call` 的 `args`（含 `note`）与 `phase=result` 的 `error` / `elapsed_ms` |
| 搜参数或结果 | `--grep <关键词>` | 匹配整条记录（参数 / 结果 / 意图） |
| 机器可读 | `--json` | 按 `call_id` 配对后的对象；未配对的保留 `pending=True` |
| 覆盖日志路径 | `--path <文件或目录>` | 默认 `logs/mcp.log` |

旁证：`logs/cli.log` 里的 `memory_save 写入未生效 …` / `memory_save 蒸馏表同步失败 …`（都是 `actor=mcp`、`level=error`）；
`logs/agentmemhub.log` 里的 LLM 瞬态重试与格式修复（`[agentmemhub.llm:行号]`）。

### ⑤ 面板操作留下了什么记录

| 步骤 | 命令 / 位置 | 关注字段 |
|---|---|---|
| 近期操作 | `GET /api/logs?limit=100`（上限 500）→ `logs.recent()` | `actor`（`web` / `mcp` / `cli`）、`level`、`msg` |
| 直接读文件 | `logs/web.log`（JSONL） | 同上；`recent()` 优先读文件，文件为空才回落内存环形缓冲（`_MAX_RING = 500`） |
| 任务的完整输出 | `logs/tasks/<job_id>.log`（`<job_id>` 从 `提交任务：…（id=…）` 里取） | 每行 `YYYY-MM-DD HH:MM:SS INFO [模块:行号] 内容`；面板 `GET /api/admin/job` 只给当前任务的内存态 |
| 任务链条 | `提交任务：<名>（id=…）` → `开始：…` → 逐行落盘 → `完成：…` / `失败：…` | `完成` 那条的 `msg` 带终态文本末尾 600 字；`失败` 是 `level=error` |
| 记忆相关的面板动作 | `logs/memory.log` 的 `read` 且 `path=http` / `actor=panel` | 面板检索同样进事实流 |

`web.log` 与 `cli.log` 都**没有** `event` 字段，只能按 `msg` 前缀筛（`rg '提交任务' logs/web.log`）。
（待核实：实盘 `logs/web.log`（末次写入 2026-09-17）与 `logs/cli.log`（末次写入 2026-09-28 19:33）的**全部**条目都不含
`module` / `line` 两项，与 `record()` 的代码契约和守护测试 `tests/test_logs_format.py::test_cli与web记录带标准头`
不一致 —— 怀疑是常驻旧进程或另一份安装副本写入的；需要重启相关进程后再复验一次。）

## 7. 常用查询命令

项目内两种调用形态都有既有用例，按当前环境选一种：`uv run python -m agentmemhub …`（[AGENTS.md](../AGENTS.md) 的写法）
或 `.venv\Scripts\python.exe …`（`scripts/mcp_log.py` docstring 的写法）。

| 命令 | 参数 | 输出形态 |
|---|---|---|
| `python -m agentmemhub memory-log` | `--limit N`（默认 50，`0` = 全部）、`--event write\|read\|expire\|conflict_detected\|lifecycle_archive\|lifecycle_restore\|lifecycle_conflict_resolve`、`--path mcp\|http\|distill\|cli\|unknown`、`--grep <关键词>`、`--json` | 逐行 `MM-DD HH:MM:SS [写·<path>] id=… …` / `[读·<path>] q='…' 命中 N 条 {…}` / `[lifecycle_archive] lifecycle_archive ids=1,2 by=panel`；写入行有来源会话时末尾追加 `[会话 dsh:…（param\|inferred）]`，设了 TTL 时再追加 `[TTL n 天]`（`--json` 输出完整未截断值）；末行 `共 N 条（<memory.log 路径>）`；无匹配时打印"无匹配的记忆操作记录（…）" |
| `python scripts/mcp_log.py` | `--limit N`（默认 20）、`--tool <名>`、`--failed`、`--grep <关键词>`、`--call <call_id 前缀>`、`--json`、`--path <文件或目录>` | 每条 5~6 行：`[MM-DD HH:MM:SS] <tool> <OK\|失败\|无响应> <耗时ms \| 错误>` + `意图:` + `参数:` + `标识:` + `结果:` + `call_id:`；空结果时给出"MCP server 仍是旧进程"之类的提示 |
| `python -m agentmemhub wiki --action failures` | `--out <产出目录>`（必需）、`--stage l1\|l2\|留空` | 失败清单路径、未解决条数、按原因分类（`quota` / `auth` / `model` 标"需人工处理"）、按阶段计数、致命类提示 |
| `python -m agentmemhub wiki --action align` | `--out <目录>`，或 `--l1 <L1> --l2 <L2>`（两级一起给才能看同步性）、`--db <索引库>` | 各级 manifest 的 `generated_at` / `n_inputs`、新增/变更/失去输入、脏会话清单、引用有效性与正向覆盖率、两级同步判词 |
| `python -m agentmemhub wiki --action triggers` | — | `wiki_triggers.status()` 的 JSON：规则配置、`fired` 记录、`update_started_at`（"更新进行中"）、目标目录 |
| `python -m agentmemhub wiki --action trigger` | `--force` | 手动跑一次判定（`--force` 绕过规则直接跑 update） |
| `python -m agentmemhub wiki --action retry` | `--out`、`--stage`、`--src`（L2 必需）、`--workers` | 定向补跑失败项（只跑失败清单里未解决的） |
| `python -m agentmemhub wiki --action pending\|ignored` | `--out`、`--limit N` | 待 wiki 更新（新增/变更）或已软删除的记忆明细，各条带 `id` / `source` / `type` / 字数 / 时间 / 摘要 |
| `GET /api/logs` | `limit`（默认 100，上限 500） | `{"logs": [...]}`，`logs.recent()` 的结果（新 → 旧） |

按事件筛 JSONL（两份日志都是行式 JSON，`rg` / `Select-String` 直接可用）：

```bash
rg '"event": "run_aborted"' logs/wiki.log          # 整轮中止
rg '"event": "domain_write_skipped"' logs/wiki.log # 页数崩塌跳过写盘
rg '"event": "trigger_check"' logs/wiki.log        # 触发器判定（含不跑）
rg '"event": "write"' logs/memory.log              # 全部记忆写入
rg '"phase": "call"' logs/mcp.log                  # 所有 MCP 调用发起
```

## 8. A2 事件落实追踪（现已全部转正）

这里原本是 A2（离线批处理 · MiMo Batch API）**待实现**事件的登记表；来源：
[batch-offline-plan.md](batch-offline-plan.md) §17.4「日志落实」。**截至 2026-12-14 已无待实现项**。

> 已转正的：**批量动作的 6 个事件**（M0）、**`notify_write`**（M1，见 §5.6）、
> **`offline_submitted`**（M2b-1）与 **`batch_import` / `batch_consumed` /
> `batch_voided` / `batch_expired`**（M2b-2 回读，见 §5.1 末尾「批量任务事件」表）。
> 其中 `batch_list` 是探测时才发现厂商有列表接口、后补的第 6 个。

**`config_change` 也已转正（2026-12-14，见 §5.8）** —— 它当时是这张表的最后一行，
同时也是 A2 验收第 ⑤ 问「配置被谁改成了什么」的唯一依赖。**至此 §8 没有待实现的事件**。

A2 的验收要求是**这五个问题必须能被日志回答**：① 这轮 wiki 跑到哪了、断在哪 ② 花了多少 token / 多少钱
③ 离线任务等了多久、进度几比几、卡在哪个域 ④ 哪些域失败了、为什么 ⑤ 配置被谁改成了什么。
其中 ①② 由既有流水线事件覆盖、③ 由 M0 的批量事件覆盖（`batch_create` 记 `n_requests`、
`batch_retrieve` 记厂商 `counts`）、④ 部分覆盖（`domain_write_skipped` / `page_fail` / `run_aborted`）、
⑤ 由 §5.8 的 `config_change` 家族覆盖。

另：A2 计划把 `docs/logging.md` 本身纳入验收门槛（事件字典覆盖 A2 全部新事件），
并在 `docs/modules/*.md` 之外单独评估一份 `observability.md`（覆盖 `logs.py` / `failures.py` / `notify.py` / `snapshot.py`，
Phase 2，事件字典先行）。

---

**核对范围说明**：本文所有事件名与字段名来自对 `agentmemhub/`、`scripts/` 的 grep 与逐点阅读，
未从测试文件推断生产行为。已知的缺口（怀疑存在但代码里找不到写入点，故未登记为事件）：

- **记忆删除**：`wiki_pending.drop()` / `restore()` 没有任何审计写入 —— 硬删会清蒸馏表与召回投影
  （返回值里的 `projections_removed`，CLI 只打印一行结果）；CLI 侧 `cmd_wiki` 与 `cmd_snapshot` 也没走 `_cli_log()`，
  因此"谁在命令行删了哪条记忆""谁回滚了快照"目前只能靠终端回滚缓冲区。
- **快照**：`snapshot.py` 全文没有日志调用；面板路径由 `_logged_task` 记 `提交任务/开始/完成`（在 web.log），CLI 路径无痕。
- **`wiki.update()` 自身的起止**：没有 `update_start` / `update_end` 事件；
  非触发路径（CLI `--action update`、面板增量更新）只有内部脚本的 `run_start` / `run_end`，
  没有 `trigger_update_end` 那样的汇总行。
- **蒸馏批次汇总**：蒸馏只逐条写 `memory.log` 的 `write`，批次级汇总（处理了多少会话、花多少 token）只在 CLI/控制台输出与 `agentmemhub.log` 文本里。
- **向量化 / embedder**：没有 JSONL 事件，只在 `asrag-*.log` 文本日志里。
- **`snapshot.py` / `health.py` / `obsidian.py` / `export.py`**：确认无 `logs.*` 调用（`obsidian.py` 的验收结果由 `wiki.py` 的 `link_check` 事件承载）。
