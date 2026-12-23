# AgentMemHub 查询示例

数据库（默认 `database/agentmemhub.db`，可用 `agentmemhub.yaml` 的 `data_dir` 覆盖）的三张核心表：
- `conversations` — 会话元数据（`source` / `id` / `title` / `cwd` / `model` / `created_at` / `updated_at` / `event_count` / `roles_json` / `meta_json` / `signature` / `session_key` / `session_uid` / `title_custom`）
- `events` — 全量事件流（`seq` / `role` / `content` / `tool_name` / `tool_input_json` / `tool_output` / `tool_status` / `reasoning` / `patch_file` / `patch_diff` / `shell_cmd` / `shell_output` / `shell_cwd` / `parent_id` / `time` / `model` / `raw_json` / `src_id` / `turn_key` / `is_system`）
- `events_fts` — FTS5 全文索引

下面每个场景给 **CLI / Python / SQL** 三种查询方式（SQL 用 `sqlite3 agentmemhub.db` 或 Python `sqlite3` 模块）。

> **4.0 默认设置**：`ingest.enabled: false`，采集默认关闭，`ingest` / `sync` 只提示并以 0 退出。
> 要查询采集库中的会话，请先在 `agentmemhub.yaml` 设 `ingest.enabled: true` 并启用采集源，再运行
> `uv run python -m agentmemhub sync`（或 `ingest`）；若只用 MCP/面板写入原子记忆，不需要开启采集，
> 但那些记忆在索引库而不在本文的采集库 `conversations/events` 表。

---

## 1. 有哪些 Agent 被纳入了

```bash
# CLI
uv run python -m agentmemhub adapters
```

```python
# Python
from agentmemhub import all_adapters
for a in all_adapters():
    d = a.describe()
    print(d["source"], d["label"], d["path"])
```

```sql
-- SQL：哪些来源有数据
SELECT source, COUNT(*) AS sessions FROM conversations GROUP BY source ORDER BY sessions DESC;
```

---

## 2. 每个 Agent 有多少会话 / 事件

```bash
uv run python -m agentmemhub stats
```

```Python
from agentmemhub.store import Store
s = Store().stats()
print(s)   # {"conversations": 232, "events": 61453, "sources": [...]}
```

```sql
SELECT source, COUNT(*) AS sessions,
       SUM(event_count) AS events
FROM conversations GROUP BY source ORDER BY sessions DESC;
```

---

## 3. 某个 Agent 都有哪些会话

```bash
uv run python -m agentmemhub list --source hermes
```

```python
from agentmemhub.store import Store
store = Store()
for c in store.list_conversations("hermes"):
    print(c["id"], "|", c["title"], "|", c["event_count"], "事件")
```

```sql
SELECT id, title, cwd, event_count FROM conversations WHERE source = 'hermes' ORDER BY updated_at DESC;
```

---

## 4. 某个 Agent 下某个会话的完整聊天内容

```bash
uv run python -m agentmemhub show hermes '<会话ID>'
```

```python
from agentmemhub.store import Store
store = Store()
for e in store.get_events("hermes", "<会话ID>"):
    print(e.seq, e.role, e.content or e.tool_name or "")
```

```sql
-- events 表按 seq 有序，role 区分消息类型
SELECT seq, role, content, tool_name, tool_output
FROM events WHERE source='hermes' AND conversation_id='<会话ID>'
ORDER BY seq;
```

---

## 5. 某文件夹下，不同 Agent 各有多少会话 ⭐

```bash
uv run python -m agentmemhub folders
uv run python -m agentmemhub folders --limit 50
```

```python
# Python：按 cwd 最后一段分组统计
from collections import defaultdict
from agentmemhub.store import Store
groups = defaultdict(lambda: defaultdict(int))
for c in Store().list_conversations():
    ws = (c["cwd"] or "(unknown)").rstrip("\\/").rsplit("\\",1)[-1].rsplit("/",1)[-1]
    groups[ws][c["source"]] += 1
for ws, srcs in sorted(groups.items(), key=lambda x: -sum(x[1].values())):
    print(sum(srcs.values()), ws, dict(srcs))
```

```sql
-- SQL：按文件夹名（cwd 去尾斜杠后取末段）统计
WITH f AS (
  SELECT source, cwd,
         REVERSE(SUBSTR(REVERSE(REPLACE(REPLACE(cwd,'\\','/'),' ','')), 1,
                INSTR(REVERSE(REPLACE(REPLACE(cwd,'\\','/'),' ','')),'/')-1)) AS folder
  FROM conversations
)
SELECT folder, source, COUNT(*) AS sessions
FROM f GROUP BY folder, source ORDER BY folder, sessions DESC;
```

---

## 6. 全文搜索会话内容

```bash
uv run python -m agentmemhub search "登录"                      # 全部来源
uv run python -m agentmemhub search "登录" --source zcode       # 指定来源
uv run python -m agentmemhub search "登录" --role reasoning     # 只搜思维链
```

```python
from agentmemhub.store import Store
for h in Store().search("登录", source="zcode", role="tool", limit=10):
    print(h["conversation_id"], h["role"], h["snippet"])
```

```sql
-- 中文短词走 LIKE 子串（unicode61 FTS5 对「帮我修复登录页面」中的「登录」不能直接命中）
SELECT conversation_id, role, content FROM events
WHERE content LIKE '%登录%'
ORDER BY time DESC;

-- 英文 / 词组走 FTS5
SELECT conversation_id, role, content FROM events_fts
WHERE events_fts MATCH '"login"';
```

---

## 7. 会话内的角色分布（用户/思考/工具/补丁 各多少）

```python
from collections import Counter
from agentmemhub.store import Store
store = Store()
c = store.get_conversation("opencode", "<会话id>")
roles = Counter(e.role for e in store.get_events("opencode", c["id"]))
print(dict(roles))   # {'user': 3, 'reasoning': 8, 'tool': 10, 'assistant': 6}
```

```sql
SELECT role, COUNT(*) FROM events
WHERE source='opencode' AND conversation_id='<会话id>'
GROUP BY role ORDER BY 2 DESC;
```

---

## 8. 导出 / 供程序使用

```bash
uv run python -m agentmemhub export --format jsonl    --out exports/
uv run python -m agentmemhub export --format markdown --out exports_md/
```

```python
from agentmemhub.export import export_jsonl, export_markdown
from agentmemhub.store import Store
store = Store()
export_jsonl(store, "exports/")
```

---

## 常用命令速查

| 想要什么 | 命令 |
|---|---|
| 有哪些 Agent | `adapters` |
| 各 Agent 会话总数 | `stats` |
| 某 Agent 的会话列表 | `list --source x` |
| 某会话聊天全文 | `show <source> <id>` |
| 按文件夹跨 Agent 统计 | `folders [--source] [--limit]` |
| 全文搜索 | `search <词> [--source] [--role]` |
| 导出 JSONL/Markdown | `export --format jsonl\|markdown --out dir` |
