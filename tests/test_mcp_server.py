"""MCP 记忆网关单元测试。

覆盖：JSON-RPC 握手/错误、tools/list 契约、四个工具在引擎离线/在线
（mock engine API）下的行为。引擎调用一律 mock，不依赖真实引擎。
"""
from __future__ import annotations

import io
import json
import sys
from unittest import mock

import pytest

from agentmemhub import engine_api
from agentmemhub.logs import read_mcp_audit as _audit_lines
from agentmemhub.mcp_server import MCPHandler, _engine_hint, run_stdio
from agentmemhub.rag.memstore import AGENT_IMPORTANCE_VALUES, BASE_VALUE_AGENT_WRITE


def _handler() -> tuple[MCPHandler, io.StringIO]:
    out = io.StringIO()
    h = MCPHandler(stdin=io.StringIO(), stdout=out)
    return h, out


def _saved_trace(mock_fn) -> dict:
    """把 save_memory_trace 的调用参数还原成旧的 trace 形状，让断言改动最小。"""
    a, k = mock_fn.call_args
    return {"id": k["tid"], "userText": a[0],
            "value": k["value"], "priority": k["priority"],
            "tags": k["tags"] or []}


def _call(h: MCPHandler, line: str) -> dict | None:
    return h._dispatch(line)


def _req(method: str, params: dict | None = None, mid: int = 1) -> str:
    msg: dict = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 协议层
# ---------------------------------------------------------------------------

def test_initialize_echoes_client_version():
    h, _ = _handler()
    r = _call(h, _req("initialize", {"protocolVersion": "2025-06-18",
                                     "capabilities": {},
                                     "clientInfo": {"name": "opencode", "version": "0.1"}}))
    assert r is not None and "result" in r
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert r["result"]["capabilities"] == {"tools": {}}
    assert r["result"]["serverInfo"]["name"] == "agentmemhub-mcp"


def test_initialize_default_version():
    h, _ = _handler()
    r = _call(h, _req("initialize", {"protocolVersion": "2024-11-05"}))
    assert r["result"]["protocolVersion"] == "2024-11-05"


def test_ping():
    h, _ = _handler()
    r = _call(h, _req("ping"))
    assert r is not None and r["result"] == {}


def test_notification_gets_no_reply():
    """initialized 通知（无 id）不应产生任何响应。"""
    h, out = _handler()
    r = _call(h, json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    assert r is None
    assert out.getvalue() == ""


def test_parse_error():
    h, _ = _handler()
    r = _call(h, "{not-json")
    assert r is not None and r["error"]["code"] == -32700


def test_invalid_request():
    h, _ = _handler()
    r = _call(h, json.dumps({"jsonrpc": "2.0", "id": 1, "foo": "bar"}))
    assert r is not None and r["error"]["code"] == -32600


def test_unknown_method_is_protocol_error():
    h, _ = _handler()
    r = _call(h, _req("wat/do"))
    assert r is not None and r["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# tools/list
# ---------------------------------------------------------------------------

def test_tools_list_contract():
    h, _ = _handler()
    r = _call(h, _req("tools/list"))
    tools = {t["name"]: t for t in r["result"]["tools"]}
    # **原有五个必须在**（Skill 侧强依赖它们的 schema）—— 但**总数不写死**：
    # feed 三个是后来加的独立工具（见 `test_mcp_feed.py`），列表允许增长。
    assert {"memory_search", "memory_recent", "memory_stats",
            "memory_save", "memory_score"} <= set(tools)
    # memory_search 的 query 必填
    assert tools["memory_search"]["inputSchema"]["required"] == ["query"]
    assert "topK" in tools["memory_search"]["inputSchema"]["properties"]
    assert tools["memory_save"]["inputSchema"]["required"] == ["content"]
    # importance 是可选档位：枚举三档，且不得进入必填
    imp = tools["memory_save"]["inputSchema"]["properties"]["importance"]
    assert imp["enum"] == ["high", "normal", "low"]
    assert "importance" not in tools["memory_save"]["inputSchema"]["required"]
    # tags 也必须真的暴露（历史遗留：文档写了、schema 里却没有）
    tags = tools["memory_save"]["inputSchema"]["properties"]["tags"]
    assert tags["type"] == "array" and tags["items"]["type"] == "string"
    assert "tags" not in tools["memory_save"]["inputSchema"]["required"]


# ---------------------------------------------------------------------------
# 引擎离线：所有工具统一 isError + 启动指引
# ---------------------------------------------------------------------------

@mock.patch.object(engine_api, "auth_state", return_value=None)
def test_tools_offline_return_engine_hint(_auth):
    """引擎离线：所有工具统一 isError + 后端相关的排障指引。"""
    h, _ = _handler()
    for tool, args in (("memory_search", {"query": "x"}),
                       ("memory_recent", {}),
                       ("memory_stats", {}),
                       ("memory_save", {"content": "x"})):
        r = _call(h, _req("tools/call", {"name": tool, "arguments": args}, mid=7))
        assert r["result"]["isError"] is True
        text = r["result"]["content"][0]["text"]
        # 提示指向索引库与 sync；回退后端已移除，不该再出现守护进程指引
        assert "记忆索引不可用" in text
        assert "memos-daemon" not in text


# ---------------------------------------------------------------------------
# 引擎在线（mock 转发）
# ---------------------------------------------------------------------------

@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
def test_memory_search_online(engine_request, _auth):
    engine_request.side_effect = [
        {"hits": [{"score": 0.87, "tier": "traces", "refKind": "episode",
                   "refId": "ep-1", "snippet": "用户偏好 TypeScript"}],
         "injectedContext": "【相关记忆】偏好 TS"},
        {"episodes": 12, "traces": 340},
    ]
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_search",
                                     "arguments": {"query": "语言偏好", "topK": 5}}))
    assert r["result"].get("isError") is None
    text = r["result"]["content"][0]["text"]
    assert "记忆检索「语言偏好」" in text
    assert "0.87" in text and "用户偏好 TypeScript" in text
    assert "episodes=12" in text
    assert "注入上下文" in text
    # 转发请求体正确（body 走关键字参数）
    args, kwargs = engine_request.call_args_list[0]
    assert args == ("POST", "/api/v1/memory/search")
    assert kwargs["body"] == {"agent": "hermes", "query": "语言偏好", "topK": 5}


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
def test_memory_recent_online(engine_request, _auth):
    engine_request.return_value = {"traces": [
        {"ts": 1750000000000, "value": 0.6, "userText": "修好了登录 bug",
         "agentText": "根因是事件监听器未解绑"}]}
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_recent", "arguments": {"limit": 3}}))
    text = r["result"]["content"][0]["text"]
    assert "最近记忆" in text and "修好了登录 bug" in text
    assert "事件监听器" in text


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "daemon_status")
def test_memory_stats_online(status, _auth):
    status.return_value = {
        "online": True, "base_url": "http://127.0.0.1:18800",
        "summary": {"episodes": 12, "traces": 340,
                    "embedding_ready": True, "embedding_model": "all-MiniLM-L6-v2",
                    "llm_available": True},
        "lightweight": False, "auth": {"authenticated": True},
    }
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_stats", "arguments": {}}))
    text = r["result"]["content"][0]["text"]
    assert "在线" in text and "episodes=12" in text
    assert "all-MiniLM-L6-v2" in text and "进程内" in text
    # 内置引擎无守护进程/鉴权面：不能再把旧 HTTP 引擎的“记忆模式/鉴权”展示给 Agent
    assert "记忆模式" not in text and "鉴权" not in text and "完整进化" not in text


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
def test_memory_save_online(save_trace, engine_request, _auth):
    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}          # rebuild repair
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_save",
                                     "arguments": {"content": "登录 bug 根因：事件监听器未解绑"}}))
    text = r["result"]["content"][0]["text"]
    assert "记忆已写入" in text and "imported=1" in text
    trace = _saved_trace(save_trace)
    assert trace["userText"] == "登录 bug 根因：事件监听器未解绑"
    assert trace["id"].startswith("mcp_")
    # 初始价值必须与引擎常量一致（历史 bug：此处曾硬编码 0.5，比设计值低 0.1）
    assert trace["value"] == BASE_VALUE_AGENT_WRITE
    assert trace["priority"] == BASE_VALUE_AGENT_WRITE
    # 直写路径已按 rag.write.order 写完多模型向量，不再补 embeddings/rebuild
    # （回归：确保修复期逻辑没有残留）
    assert engine_request.call_count == 0


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
def test_memory_save_initial_value_is_agent_tier(save_trace, engine_request, _auth):
    """回归：MCP 写入的初始价值必须等同引擎的「Agent 主动写入」档位。

    历史 bug：``_save`` 把 value/priority 硬编码为 0.5，与
    ``memstore.BASE_VALUE_AGENT_WRITE``（0.6）分叉——MCP 走 bundle import 路径，
    绕过了 ``memstore.save_memory()``，那个常量因此从未生效。本引擎价值只做
    有界 tie-breaker（BOOST_CAP=0.3），起点低 0.1 相当于初始权重损失约 1/3。
    """
    assert BASE_VALUE_AGENT_WRITE == 0.6, "Agent 写入档位口径变更，请同步本测试与文档"

    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_save",
                                 "arguments": {"content": "初始价值契约"}}))

    trace = _saved_trace(save_trace)
    assert trace["value"] == BASE_VALUE_AGENT_WRITE
    assert trace["priority"] == BASE_VALUE_AGENT_WRITE
    assert trace["value"] > 0.5, "不得回退到旧的硬编码 0.5"


@pytest.mark.parametrize("importance,expected", [
    ("high", 0.8),
    ("normal", BASE_VALUE_AGENT_WRITE),
    ("low", 0.4),
    (None, BASE_VALUE_AGENT_WRITE),      # 不传 = normal，与历史行为一致
])
@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
def test_memory_save_importance_tiers(save_trace, engine_request, _auth,
                                      importance, expected):
    """importance 档位 → 初始价值；不传等价 normal（向后兼容）。"""
    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}
    h, _ = _handler()
    args: dict = {"content": f"档位测试 {importance}"}
    if importance is not None:
        args["importance"] = importance
    _call(h, _req("tools/call", {"name": "memory_save", "arguments": args}))

    trace = _saved_trace(save_trace)
    assert trace["value"] == expected
    assert trace["priority"] == expected


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
@mock.patch("agentmemhub.distill._pending_projection", return_value=[])
@mock.patch("agentmemhub.distill.save_direct_memory", return_value="inserted")
@mock.patch("agentmemhub.rag.ingest.open_index")
def test_memory_save_importance_commits(open_index, _sdm, _pend, save_trace,
                                        engine_request, _auth):
    """importance 的 UPDATE 必须显式 `commit()`。

    `sqlite3` 的隐式事务在 `close()` 时**回滚** —— 少了这一行，档位
    0.8/0.6/0.4 永远落不了库（实测 225 条记忆的 value 全是 0.6，
    面板上"标记重要"从未生效）。这条测试守的是"提交"这个动作本身。
    """
    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}
    idx = mock.MagicMock()
    open_index.return_value = idx

    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_save",
                                 "arguments": {"content": "提交测试", "importance": "high"}}))

    # 用 call_args_list 而非 call_args：写入成功后还会顺带跑一次过期收割
    # （`distill.expire_units` 的 SELECT），最后一次 execute 已经不是这句 UPDATE 了。
    sqls = [str(c[0][0]) for c in idx.execute.call_args_list]
    assert any("UPDATE unit_values" in s for s in sqls), "没走到 importance 的落库分支"
    assert idx.commit.called, "UPDATE 之后必须 commit，否则 close() 回滚"


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
@mock.patch("agentmemhub.distill._pending_projection", return_value=[])
@mock.patch("agentmemhub.distill.save_direct_memory", return_value="inserted")
@mock.patch("agentmemhub.rag.ingest.open_index")
def test_memory_save_takes_index_db_from_rag_bridge_settings(
        open_index, _sdm, _pend, save_trace, engine_request, _auth):
    """直写蒸馏账本的连接必须跟随 rag_bridge.settings()（→ config.data_dir）。

    回归（2026-12-15 实测）：`_save` 曾直接 `load_settings().index_db` ——
    默认永远指 database/，设了 AGENTMEMHUB_CONFIG 指向另一套 data_dir 时，
    召回 units 写 A 库、蒸馏账本写 B 库（串库：面板列表看不到新条目）。
    """
    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}
    open_index.return_value = mock.MagicMock()
    other = mock.MagicMock()
    other.index_db = "D:/other-data/session_rag.db"
    with mock.patch("agentmemhub.rag_bridge.settings", return_value=other):
        h, _ = _handler()
        _call(h, _req("tools/call", {"name": "memory_save",
                                     "arguments": {"content": "数据目录归属"}}))
    assert open_index.call_args[0][0] == other.index_db


def test_importance_tiers_are_ordered_and_disjoint():
    """三档必须递增且互不相同，且 normal 恰为 Agent 写入基线。"""
    vals = AGENT_IMPORTANCE_VALUES
    assert set(vals) == {"high", "normal", "low"}
    assert vals["low"] < vals["normal"] < vals["high"]
    assert vals["normal"] == BASE_VALUE_AGENT_WRITE


@mock.patch.object(engine_api, "auth_state", return_value={})
def test_memory_save_rejects_unknown_importance(_auth):
    """非法档位报参数错误，不静默落到默认值。"""
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_save",
                                     "arguments": {"content": "x",
                                                   "importance": "urgent"}}))
    assert r["result"]["isError"] is True
    assert "importance" in r["result"]["content"][0]["text"]


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
def test_memory_save_passes_tags(save_trace, engine_request, _auth):
    """tags 透传进 bundle：去空白、去空串；非序列一律忽略（不写脏数据）。"""
    save_trace.return_value = {"imported": 1, "skipped": 0}
    engine_request.return_value = {}
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_save",
                                 "arguments": {"content": "这是一条用于验证标签透传的足够长记忆内容",
                                               "tags": ["dsh", " mcp ", "", "  "]}}))
    assert _saved_trace(save_trace)["tags"] == ["dsh", "mcp"]

    _call(h, _req("tools/call", {"name": "memory_save",
                                 "arguments": {"content": "这是一条用于验证非序列标签被忽略的足够长记忆内容",
                                               "tags": "dsh"}}))
    assert _saved_trace(save_trace)["tags"] == []


@mock.patch.object(engine_api, "auth_state", return_value={})
def test_memory_save_requires_content(_auth):
    """参数校验优先：引擎在线时缺 content 报参数错误（离线时统一报引擎未运行）。"""
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "memory_save",
                                     "arguments": {"content": "  "}}))
    assert r["result"]["isError"] is True
    assert "content 参数" in r["result"]["content"][0]["text"]


def test_unknown_tool_is_protocol_error():
    h, _ = _handler()
    r = _call(h, _req("tools/call", {"name": "nope", "arguments": {}}))
    assert r is not None and r["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# stdio 编码（Windows 兼容性回归）
# ---------------------------------------------------------------------------

def test_run_stdio_forces_utf8_on_locale_streams(monkeypatch):
    """复现 Windows 中文损坏：run_stdio 必须把 stdio 切到 UTF-8。

    Windows 上 ``sys.stdin``/``sys.stdout`` 默认走 locale 编码（cp936），
    而 MCP 协议规定 UTF-8。不强制时：客户端发来的 UTF-8 中文被按 cp936
    解码（读进来就已损坏），服务端写出的中文被编成 cp936（对端按 UTF-8
    解成乱码）。这里用 cp936 包装的字节流模拟该平台的默认 stdio。
    """
    fake_in = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    fake_out = io.TextIOWrapper(io.BytesIO(), encoding="cp936", write_through=True)
    monkeypatch.setattr(sys, "stdin", fake_in)
    monkeypatch.setattr(sys, "stdout", fake_out)

    run_stdio()          # 空输入 → 读完即返回

    assert fake_in.encoding.lower().replace("-", "") == "utf8"
    assert fake_out.encoding.lower().replace("-", "") == "utf8"


def test_run_stdio_roundtrips_chinese_over_locale_streams(monkeypatch):
    """cp936 平台默认流下，中文仍须能按 UTF-8 正确往返（端到端）。"""
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                     ensure_ascii=False)
    stdin_raw = io.BytesIO((req + "\n").encode("utf-8"))
    stdout_raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdin",
                        io.TextIOWrapper(stdin_raw, encoding="cp936"))
    monkeypatch.setattr(sys, "stdout",
                        io.TextIOWrapper(stdout_raw, encoding="cp936",
                                         write_through=True))

    run_stdio()

    # 响应里的中文工具描述必须能按 UTF-8 解出（cp936 编码的字节会在这里暴露）
    text = stdout_raw.getvalue().decode("utf-8")
    payload = json.loads(text)
    assert payload["result"]["tools"]
    assert "语义检索" in text


# ---------------------------------------------------------------------------
# 调用审计（logs/mcp.log）：Agent 侧记忆操作必须留痕
#
# 为什么由服务端记而不是 Agent 手写：Skill 自己的记述是"这类依赖自觉的动作
# 在高负载下会漏触发"，而审计的价值**全在完整性**——漏一条就无法区分"没做"
# 与"没记"。放在 _tools_call（stdio 与 HTTP 的唯一分发点）即 100% 覆盖。
# ---------------------------------------------------------------------------

@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
def test_audit_records_call_and_result(engine_request, _auth, audit_dir):
    """每次工具调用记两条（call / result），以 call_id 关联。

    两条而非一条：只记结果的话，"发起了却没有返回"（超时、进程被杀）就无迹
    可寻——那恰恰是审计最该抓到的情况。
    """
    engine_request.return_value = {"hits": [], "injectedContext": ""}
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_search",
                                 "arguments": {"query": "审计测试", "note": "给面板加校验"}}))

    lines = _audit_lines(audit_dir)
    assert [x["phase"] for x in lines] == ["call", "result"]
    assert {x["tool"] for x in lines} == {"memory_search"}
    assert lines[0]["call_id"] == lines[1]["call_id"]
    assert lines[0]["args"]["query"] == "审计测试"
    assert lines[0]["args"]["note"] == "给面板加校验"      # Agent 补充的意图
    assert lines[1]["ok"] is True
    assert lines[1]["elapsed_ms"] >= 0
    assert lines[0]["ts"] <= lines[1]["ts"]


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
def test_audit_records_failure(engine_request, _auth, audit_dir):
    """失败调用同样留痕（ok=False + 错误摘要）——失败比成功更需要溯源。"""
    engine_request.side_effect = RuntimeError("engine down")
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_search",
                                 "arguments": {"query": "x"}}))

    lines = _audit_lines(audit_dir)
    assert len(lines) == 2
    assert lines[1]["ok"] is False
    assert "engine down" in lines[1]["error"]


@mock.patch.object(engine_api, "auth_state", return_value=None)
def test_audit_records_call_even_when_engine_offline(_auth, audit_dir):
    """引擎离线导致调用被拒，也算一次留痕（否则"没做"与"做了但失败"无从区分）。"""
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_stats", "arguments": {}}))

    lines = _audit_lines(audit_dir)
    assert [x["phase"] for x in lines] == ["call", "result"]
    assert lines[1]["ok"] is False


@mock.patch.object(engine_api, "auth_state", return_value={})
@mock.patch.object(engine_api, "engine_request")
@mock.patch("agentmemhub.rag_bridge.save_memory_trace")
def test_audit_truncates_content(save_trace, engine_request, _auth, audit_dir):
    """正文只留摘要 + 字数：不重复存全文，也不让敏感内容二次落盘。"""
    engine_request.return_value = {"imported": 1}
    body = "很长的正文" * 300
    h, _ = _handler()
    _call(h, _req("tools/call", {"name": "memory_save",
                                 "arguments": {"content": body, "note": "踩过坑"}}))

    call = _audit_lines(audit_dir)[0]
    assert "content" not in call["args"]                   # 不存全文
    assert call["args"]["content_chars"] == len(body)
    assert len(call["args"]["content_head"]) <= 80
    assert call["args"]["note"] == "踩过坑"


def test_audit_digest_extracts_ids():
    """结果文本里的关键标识被提取出来，便于结构化查询；提取不到就留空。"""
    from agentmemhub.mcp_server import _audit_digest

    assert _audit_digest("记忆已写入（id=mcp_abc123，value=0.6）")["trace_id"] == "mcp_abc123"
    assert _audit_digest("记忆检索「x」：3 条命中")["hits"] == 3
    assert _audit_digest("与标识无关的文本") == {}


# ---------------------------------------------------------------------------
# 来源会话（source_session_id）：溯源标签，三级取用
# ---------------------------------------------------------------------------

def test_source_session_id_in_schema_but_optional():
    """新参数必须进 schema 且**非必填**——旧调用方不带它也要能写。"""
    h, _ = _handler()
    r = _call(h, _req("tools/list"))
    props = next(t for t in r["result"]["tools"]
                 if t["name"] == "memory_save")["inputSchema"]["properties"]
    assert "source_session_id" in props
    assert props["source_session_id"]["type"] == "string"
    req = next(t for t in r["result"]["tools"]
               if t["name"] == "memory_save")["inputSchema"]["required"]
    assert req == ["content"]


def _save_with(args: dict, *, inferred: str = "", inferred_project: str = "",
               activity_project: str = ""):
    """跑一次 memory_save，返回 (传给 save_direct_memory 的 kwargs)。

    推断函数一律 mock：不 mock 的话测试会去读**真实**的 `~/.dsh/sessions`，
    结果随开发机当前开没开 DSH 而变（本机就有活跃会话），测试必然不稳。
    """
    save_trace = mock.MagicMock(return_value={"imported": 1, "skipped": 0})
    sdm = mock.MagicMock(return_value="inserted")
    idx = mock.MagicMock()
    with mock.patch.object(engine_api, "auth_state", return_value={}), \
         mock.patch("agentmemhub.rag_bridge.save_memory_trace", save_trace), \
         mock.patch("agentmemhub.distill.save_direct_memory", sdm), \
         mock.patch("agentmemhub.distill._pending_projection", return_value=[]), \
         mock.patch("agentmemhub.rag.ingest.open_index", return_value=idx), \
         mock.patch("agentmemhub.session_origin.infer_active_session",
                    return_value=inferred), \
         mock.patch("agentmemhub.session_origin.infer_active_project",
                    return_value=inferred_project), \
         mock.patch("agentmemhub.session_origin.infer_project_from_activity",
                    return_value=activity_project):
        h, _ = _handler()
        assert h is not None
        _call(h, _req("tools/call",
                      {"name": "memory_save", "arguments": args}))
    assert sdm.called, "没走到蒸馏表落库分支"
    return sdm.call_args.kwargs


def test_source_session_id_from_param_bare_value():
    """调用方传裸会话 ID → 自动补 `dsh:` 前缀（DSH 是当前唯一原生支持来源）。"""
    kwargs = _save_with({"content": "带来源的结论",
                         "source_session_id": "session-50a7d24b"})
    assert kwargs["source_session_id"] == "dsh:session-50a7d24b"
    assert kwargs["audit_extra"]["source_session_origin"] == "param"


def test_source_session_id_from_param_keeps_explicit_source():
    """已带来源前缀的值原样保留 —— 这是兼容其它 harness 的接口。"""
    kwargs = _save_with({"content": "来自别家 harness 的结论",
                         "source_session_id": "claude:1f2e3d"})
    assert kwargs["source_session_id"] == "claude:1f2e3d"
    assert kwargs["audit_extra"]["source_session_origin"] == "param"


def test_source_session_id_inferred_when_absent():
    """没传 → 用推断值兜底（零成本，不逼 Agent 去调 shell）。"""
    kwargs = _save_with({"content": "没传来源的结论"},
                        inferred="dsh:session-inferred")
    assert kwargs["source_session_id"] == "dsh:session-inferred"
    assert kwargs["audit_extra"]["source_session_origin"] == "inferred"


def test_source_session_id_empty_when_unresolvable():
    """既没传、也推断不出 → 留空，**绝不猜一个错的**。"""
    kwargs = _save_with({"content": "无从判断来源的结论"}, inferred="")
    assert kwargs["source_session_id"] == ""
    assert kwargs["audit_extra"]["source_session_origin"] == "none"


def test_source_session_id_does_not_touch_conversation_id():
    """来源会话只做溯源，**不参与分组** —— conversation_id 由项目桶决定。

    这是本次改造最容易被误改坏的地方：一旦让 source_session_id 顶掉分桶，
    直写记忆会重新挤回少数几个大会话，wiki L1 又要整批重编（实测近 30 倍放大）。
    """
    kwargs = _save_with({"content": "验证分桶不受影响",
                         "source_session_id": "session-x"},
                        inferred="")
    assert "conversation_id" not in kwargs, \
        "conversation_id 必须交给 save_direct_memory 按项目/按日决定"


# ---------------------------------------------------------------------------
# 项目桶（source_project）：决定 conversation_id 的分组维度
# ---------------------------------------------------------------------------

def test_source_project_in_schema_but_optional():
    """新参数进 schema 且非必填 —— 旧调用方不带它也要能写。"""
    projects = next(t for t in _all_tools()
                    if t["name"] == "memory_save")["inputSchema"]
    assert "source_project" in projects["properties"]
    assert projects["required"] == ["content"]


def _all_tools() -> list[dict]:
    h, _ = _handler()
    return _call(h, _req("tools/list"))["result"]["tools"]


def test_source_project_accepts_path_and_encodes():
    """传工作目录路径 → 按 DSH 规则编码（与 `~/.dsh/sessions/` 目录名一致）。"""
    kwargs = _save_with({"content": "项目桶参数测试",
                         "source_project":
                             r"D:\work\AgentMemHub"})
    assert kwargs["source_project"] == \
        "--D-work-AgentMemHub--"
    assert kwargs["audit_extra"]["source_project_origin"] == "param"


def test_source_project_accepts_ready_code():
    """已是编码 → 原样透传（不重复编码）。"""
    kwargs = _save_with({"content": "项目桶编码测试",
                         "source_project": "--D-work--"})
    assert kwargs["source_project"] == "--D-work--"


def test_source_project_accepts_logical_name():
    """逻辑名（人工声明的项目，如 dsh-dev）→ 原样，不强转路径编码。"""
    kwargs = _save_with({"content": "逻辑项目名测试", "source_project": "dsh-dev"})
    assert kwargs["source_project"] == "dsh-dev"


def test_source_project_inferred_as_workspace():
    """没传、活动推断也判不出 → 回退当前会话的工作区编码。"""
    kwargs = _save_with({"content": "项目推断测试"},
                        inferred_project="--D-work--",
                        activity_project="")
    assert kwargs["source_project"] == "--D-work--"
    assert kwargs["audit_extra"]["source_project_origin"] == "workspace"


def test_source_project_prefers_activity_over_workspace():
    """活动推断（更细的子项目）优先于工作区回退 —— 这正是 C 混合模式的意义。

    否则新记忆会落在工作区桶，与历史上按项目迁过去的那批分裂。
    注意活动推断需要 `session_id`（日志按会话存），所以这里也 mock 出会话。
    """
    kwargs = _save_with(
        {"content": "子项目推断测试"},
        inferred="session-abc",
        inferred_project="--D-work--",
        activity_project="--D-work-AgentMemHub--")
    assert kwargs["source_project"] == \
        "--D-work-AgentMemHub--"
    assert kwargs["audit_extra"]["source_project_origin"] == "activity"


def test_source_project_explicit_beats_both_inferences():
    """显式传入压过两种推断（Agent 知道自己在哪个项目，比任何启发式都准）。"""
    kwargs = _save_with(
        {"content": "显式优先测试",
         "source_project": r"D:\work\Skills"},
        inferred_project="--D-work--",
        activity_project="--D-work-AgentMemHub--")
    assert kwargs["source_project"] == "--D-work-Skills--"
    assert kwargs["audit_extra"]["source_project_origin"] == "param"


def test_source_project_empty_falls_back_to_daily():
    """既没传也推断不出 → 空串，交给 save_direct_memory 回退按日分桶。"""
    kwargs = _save_with({"content": "项目无从判断的结论"})
    assert kwargs["source_project"] == ""
    assert kwargs["audit_extra"]["source_project_origin"] == "none"
def test_trace_id_只由内容决定():
    """幂等键不能含时间戳。

    2026-12-08 审计：`_trace_id` 曾拼进毫秒时间戳，于是每次调用都是新 id，
    `save_memory_trace` 按 `legacy_id` 的去重永远不命中 —— 同一内容写两次会在
    units 里插两行（`src_id` 相同、`legacy_id` 不同），而归档按 `src_id`
    只能锁到其中一行，另一行仍被召回。
    """
    from agentmemhub.mcp_server import _trace_id
    assert _trace_id("内容") == _trace_id("内容")
    assert _trace_id("内容") != _trace_id("内容乙")


# ---------------------------------------------------------------------------
# memory_save 的参数扩展：topic（主题标签）与 supersedes（声明式取代）
# ---------------------------------------------------------------------------

def test_topic与supersedes在schema内且非必填():
    """扩展参数必须进 schema 暴露给 Agent，但不能进 required（旧调用方不能被打断）。"""
    h, _ = _handler()
    r = _call(h, _req("tools/list"))
    save = next(t for t in r["result"]["tools"] if t["name"] == "memory_save")
    props = save["inputSchema"]["properties"]
    assert props["topic"]["type"] == "string"
    assert props["supersedes"]["type"] == "integer"
    assert save["inputSchema"]["required"] == ["content"]


def test_topic_透传到蒸馏表落库():
    kwargs = _save_with({"content": "带主题的结论", "topic": "  嵌入模型  "})
    assert kwargs["topic"] == "嵌入模型", "首尾空白要清掉（面板按它分组）"


def test_topic_超长按32字截断():
    """宽进：LLM 那条路限 12 字，但 Agent 直写常带项目名前缀，硬卡会把话截半。"""
    kwargs = _save_with({"content": "长主题", "topic": "主" * 40})
    assert kwargs["topic"] == "主" * 32


def test_topic_不传就是None():
    kwargs = _save_with({"content": "没主题的结论"})
    assert kwargs["topic"] is None


class _NoUnitIdx:
    """假索引库：`execute` 一律返回"没有这行"（模拟记得没投影 / id 查不到）。"""

    def execute(self, *a, **kw):
        return mock.MagicMock(fetchone=lambda: None)

    def commit(self):
        pass

    def close(self):
        pass


def _call_save(args: dict, idx=None):
    """跑一次 memory_save 并返回**原始**结果（用于断言参数校验/取代旁路）。"""
    with mock.patch.object(engine_api, "auth_state", return_value={}), \
         mock.patch("agentmemhub.rag_bridge.save_memory_trace",
                    return_value={"imported": 1, "skipped": 0}), \
         mock.patch("agentmemhub.distill.save_direct_memory",
                    return_value="inserted"), \
         mock.patch("agentmemhub.distill._pending_projection", return_value=[]), \
         mock.patch("agentmemhub.rag.ingest.open_index",
                    return_value=idx or mock.MagicMock()), \
         mock.patch("agentmemhub.session_origin.infer_active_session",
                    return_value=""), \
         mock.patch("agentmemhub.session_origin.infer_active_project",
                    return_value=""), \
         mock.patch("agentmemhub.session_origin.infer_project_from_activity",
                    return_value=""):
        h, _ = _handler()
        return _call(h, _req("tools/call", {"name": "memory_save",
                                            "arguments": args}))


def test_supersedes_非数字报参数错误():
    """id 传错要**响亮失败**：静默忽略会让 Agent 以为归档成功。"""
    r = _call_save({"content": "取代测试", "supersedes": "abc"})
    assert r["result"]["isError"] is True
    assert "supersedes" in r["result"]["content"][0]["text"]


def test_supersedes_非正数报参数错误():
    r = _call_save({"content": "取代测试", "supersedes": -3})
    assert r["result"]["isError"] is True


def test_supersedes_为0或空视为没传():
    """0 是"没有"的自然写法（JSON 里 null 与 0 常混用），不该报错。"""
    for raw in (0, "", None):
        r = _call_save({"content": f"取代测试{raw}", "supersedes": raw})
        assert r["result"].get("isError") is not True, raw


def test_取代失败不影响写入结果():
    """取代是**附加动作**：它没做成，绝不能让 Agent 以为整条记忆没写进去
    （那样它会重写一遍，反而制造重复）。"""
    r = _call_save({"content": "取代一个查不到的 id", "supersedes": 999999},
                   idx=_NoUnitIdx())
    res = r["result"]
    assert res.get("isError") is not True
    text = res["content"][0]["text"]
    assert "记忆已写入" in text
    assert "取代未生效" in text
