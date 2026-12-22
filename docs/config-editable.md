# 可编辑配置：把 YAML 当真相源，只做行内定点替换

> 2026-12-13 实施。**推翻了 2026-10-23 的「设置页只读」判断** —— 那一版的理由
> 是「写 yaml 会丢注释」，但丢注释的是 `yaml.safe_dump` 的**整篇重排**，不是
> 「写」这个动作本身。只要只替换「值那一段」，注释、键顺序、缩进全部留在原地。

## 1. 为什么还是单文件 YAML

| 方案 | 为什么不选 |
| --- | --- |
| `yaml.safe_dump` 整篇重写 | 注释全丢、键顺序变字典序 —— **注释是这份 yaml 的主要价值**（约 280 行里有 120 行是人在解释"为什么这么配、改了会怎样"） |
| `ruamel.yaml` round-trip | 新依赖；它对"保留注释"的保证是"尽量"，实测仍会挪动空行与行尾注释对齐 |
| 拆 `config/` 目录（人写 / 程序写分离） | 拆目录解决的是"多来源合并"，而本项目**已有四种继承形态**（内置默认 < yaml / 集中式细分覆盖 / 就地覆盖 / 三层 `llm → wiki.l2.llm`）。再叠一层文件级合并，"这个键到底哪来的"会彻底失控 —— 排查成本高于收益 |
| 写数据库 | 面板可查但人不可读；`data_dir`/`db_path` 这类键本身就在配置里，鸡生蛋 |
| **行内定点替换（当前）** | 只有一处风险：替换点算错。用「落盘前自检 + 备份 + 原子写」把它兜住 |

## 2. 三层保护

```
PUT /api/config
   │
   ├─ ① 键白名单     config._CONFIG_META：未登记 = 只读（防拼错、防换库/泄密）
   ├─ ② 值校验规范化  config_write.validate_raw：类型/范围/enum，
   │                 且**拒绝 \r \n**（否则一个换行就能往 yaml 插任意键 = 注入）
   └─ ③ 落盘前自检    _self_check：整篇仍可 yaml.safe_load +
                     该键读回来 == 新值 + **行数不变**
                     → 任一不过就**不写**（原文件一个字节没动）
   ↓
   <名>.bak（按字节复制，保住 CRLF） → 临时文件 → os.replace
```

**为什么自检必须查「读回来」**：`set_value` 是文本替换。若替换点算错，文件在语法上
可能完全合法，只是那个键**没变**或**变成了别的值** —— 语法检查查不出这种情况。

**为什么按字节读写**：`Path.read_text()` 走 universal newlines，会把用户的 CRLF
**静默**转成 LF，写回时整篇换行风格变了 —— yaml 语义没变，但 git diff 全红。
配置文件是用户手写的，换行风格属于「用户的字节」。

**读出口也要脱敏（2026-12-17）**：`GET /api/config` 原先只靠前端 `cfgMask()` 在渲染时遮罩，
响应体里仍是真密钥。现在服务端 `_redact_config_view()` 把 `entries[].value_raw`、
`drift.changed[].local_raw/example_raw`、`drift.missing/obsolete[].value_raw`、
`env_overrides[].value` 中敏感路径（按词边界匹配 `api_key` / `token` / `secret` / `password` /
`passwd` / `access_key`；`maxTokens` / `max_tokens` 这类计数键不误伤）的非空值替换成 `***`
并置 `masked=true`。前端照旧渲染。

## 3. 元数据表（`config._CONFIG_META`）

只有登记过的键才出现在 `GET /api/config/schema` 里、才可编辑。

| 键 | 类型 | 约束 | 重启生效 | 说明 |
| --- | --- | --- | --- | --- |
| `ingest.enabled` | bool | — | 是 | 采集总开关。关闭时 `sync`/`ingest` 打印说明并退出 0；**MCP 直写与 wiki 编译不受影响** |
| `web.port` | int | 1024–65535 | 是 | 面板端口；被 `AGENTMEMHUB_PORT` 覆盖时改这里不生效 |
| `llm.endpoint` | str | — | 是 | 顶层接入点；蒸馏/评分/wiki 两级都继承 |
| `llm.model` | str | — | 是 | 子段留空即继承它 |
| `distillation.enabled` | bool | — | 是 | 蒸馏总开关 |
| `wiki.enabled` | bool | — | 是 | wiki 自动编译总闸（`--force` 可绕过；`wiki.update.enabled` 只管触发器） |
| `logs.rotate.max_mb` | float | ≥ 0 | 是 | 按大小滚动；优先级高于 `daily` |
| `llm.api_key` | str | **只读** | — | 密钥：请改 yaml 或设 `AGENTMEMHUB_LLM_API_KEY` |
| `data_dir` | str | **只读** | — | 改了等于换一套数据 |
| `db_path` | str | **只读** | — | 改了等于换库 |

**未登记的键一律只读**（`config_meta()` 返回 `readonly=True`）。这条默认既是防拼错
（`llm.modle` 会被 400 拒掉），也是防写坏 —— 200 多个叶子键大多数从没被任何人从
面板改过，配错的表现往往是「不报错、只是不生效」。

### 怎么加一个新可编辑键

1. 在 `agentmemhub/config.py` 的 `_CONFIG_META` 里登记（`type` 必填，按需给
   `min`/`max`/`enum`/`readonly`/`restart_required`/`desc`）；`desc` 是给用户看的，
   **不要写 markdown**（它会被塞进 `400 detail` 和 `title`，星号会原样显示）。
2. 确认它**真有读取点**（`grep` 到消费它的地方），并跑 `uv run python scripts/check_config_keys.py`。
3. 确认该键在 `agentmemhub.yaml.example` 里存在 —— 否则用户在 example 里看不到它。
4. 类型是 `bool` 时特别注意：**不要靠「非空即真」解析**，`"false"` 就是真值。
   `validate_raw` 与前端 `cfgSave` 都各自做一次显式白名单匹配。

## 4. 生效范围（**不热生效**是事实，不是缺陷）

| 进程 | 改完是否立刻读到 |
| --- | --- |
| 面板自己（`PUT` 的那个进程） | **是** —— 写完调 `config.reset()` 清单例 |
| MCP 服务端（常驻） | 否，需重启（`mcpServers` 由 DSH 拉起，重开会话即重启） |
| CLI（每次新进程） | 是（下一条命令就是新进程） |
| wiki 批次 / 离线批处理 | 否，进程活着就一直用旧值 |

所以 `PUT` 的响应里固定带 `restart_required`，前端保存后必须提示 —— 否则
「改了没生效」会被当成 bug 追一整天。

## 5. 实测记录（2026-12-13）

在隔离轨道 `agentmemhub.slim.yaml` 上跑真 HTTP（`serve --port 18086`）：

| 动作 | 结果 |
| --- | --- |
| `GET /api/config/schema` | `file` 正确指向 slim.yaml（跟随 `AGENTMEMHUB_CONFIG`）；10 个登记键 |
| `PUT {"path":"web.port","value":18087}` | `changed=true`；**`diff` 与 `.bak` 相比只有 1 行** |
| `GET /api/config` | `entries` 里 `web.port` 的 `value_raw=18087`（第 89 行）✓ |
| `PUT llm.api_key` | 400「只读键」 |
| `PUT llm.model = "a\nllm: 1"` | 400「值不能包含换行」 |
| 响应 `config_env` | `["AGENTMEMHUB_PORT"]` —— 正确提示该键当前被环境变量压着 |

**这一步抓到一个真 bug**：`GET /api/config` 原本硬编码读
`PROJECT_ROOT/agentmemhub.yaml`，而 `PUT` 写的是 `Config._file_path` —— 设了
`AGENTMEMHUB_CONFIG` 时面板会**显示 A、写 B**：界面看着没变，磁盘上却已经变了。
现在两者共用 `config_doc.default_config_path()`。

### 5.1 模型注册表并入（P2d，同日）

`agentmemhub/models.json` 这份**并存的第二注册表**已删除。它当时已无人读
（`load_settings` 走 yaml），但 `scripts/fetch_model.py` 仍在往它写 ——
于是"下载了、注册了、列表里却没有"。现在只有一处：

- 注册表 = `agentmemhub.yaml` 的 `rag.models`（键是模型 id，值是路径/维度/池化等）；
  激活用 `rag.active`。
- `fetch_model.py` 直接写 yaml，靠 `config_doc.insert_subtree` **整段新增**
  （`set_value` 只能换已有叶子的值，注册新模型要插十行），再用
  `config_write._self_check_insert` 校验"读回来确实在 `rag.models.<id>` 下"
  —— 缩进算错会把新段插到隔壁分节，而 yaml 仍然合法、错误却沉默了。
- `agentmemhub/rag/config.py` 的 `_load_rag_section` 也改为跟随
  `config_doc.default_config_path()`（此前它自己 `yaml.safe_load(root/"agentmemhub.yaml")`，
  是同一个"两份文件"缺陷的另一个出口）。

两条限制：`rag.models` 的子键是**动态键**（模型 id 由人和脚本决定），
`check_config_keys.py` 已把它列入 `_DYNAMIC_KEY_PARENTS`；
`rag.models` 仍然是**标量子树**，写回只支持 `path`/`value` 两参的定点替换，
不提供"结构化值"编辑（面板上改模型请直接编辑 yaml 或重跑 `fetch_model.py`）。

## 6. 相关测试

- `tests/test_config_write.py`（18）：定点替换不伤注释 / 行尾注释与对齐保留 /
  CRLF 保持 / 值里的 `#` 不算注释 / 分节与未知键被拒 / 布尔与数字规范化 /
  换行注入被拒 / 只读键与未登记键被拒 / 写回留备份 / 值没变不动文件。
  另有 10 个覆盖**整段新增**：`insert_subtree` 插在分节末尾且不碰别的段 /
  保留 CRLF / 父节点不是分节或找不到时拒绝 / 子项名非法拒绝 /
  `model_entry` 字段顺序与空串加引号 / `add_model` 可解析且既有段不动 /
  重复注册拒写且文件不变 / 非法 id 拒绝 / 目标文件不存在报错。
  再加 8 个覆盖**配置审计**（2026-12-14）：写回成功留 `config_change`（标准头五项齐全、
  `msg` 含 `8086 -> 9090`）/ 值没变留 `config_change_noop` / 被拒留 `config_change_rejected`
  且密钥打码（断言明文密钥不在日志里）/ 自检失败留 `error` 且文件一字节未动 /
  `source="cli"` 只进 `cli.log` / `add_model` 成功与重复注册各一条 /
  **静态回归锁**确认框用的是真实备份名（断言页面里不再有写死的 `agentmemhub.yaml.bak`）。
- `tests/rag/test_rag_config.py`：除原有解析/校验用例外，新增
  `test_rag_section_follows_agentmemhub_config`（`AGENTMEMHUB_CONFIG` 换文件后
  `load_settings()` 必须读到新文件），与 `test_models_json_is_ignored`
  （留着旧 `models.json` 也不能工作 —— 否则正是"两份注册表"）。
- `tests/test_web_config.py`（14）：schema 形状 / PUT 成功只变一行 / GET 反映新值 /
  只读·未知·越界·类型·布尔·注入一律 400 且文件不变 / **跨站 PUT 被 403**（`_same_site_guard`）。

> ⚠️ 所有用例都把 `AGENTMEMHUB_CONFIG` 指到 tmp 文件 —— 这个入口会写用户的
> `agentmemhub.yaml`，漏一次就是「跑测试把真实配置改了」。
