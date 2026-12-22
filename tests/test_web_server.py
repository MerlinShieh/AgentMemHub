"""AgentMemHub Web API 冒烟测试。

用临时 SQLite 库构造样例数据，经 FastAPI TestClient 验证各端点形状与状态码。
"""
import json
import tempfile
from pathlib import Path

import pytest

from agentmemhub.models import Event, renumber
from agentmemhub.store import Store


@pytest.fixture()
def store():
    tmp = Path(tempfile.mkdtemp()) / "test_web.db"
    s = Store(tmp)
    events = renumber([
        Event(role="user", content="帮我修复登录页面", time=1750000001,
              src_id="p:1", turn_key="p:1"),
        Event(role="reasoning", content="先看代码", time=1750000002),
        Event(role="tool", tool_name="Bash", tool_input={"command": "npm test"},
              tool_output="FAIL src/login", tool_status="completed", time=1750000003),
        Event(role="assistant", content="是事件监听器问题", model="test-model", time=1750000004),
        Event(role="patch", patch_file="src/login.ts", patch_diff="@@ -1 +1 @@", time=1750000005),
    ])
    s.replace_source("zcode", [{
        "source": "zcode", "id": "sess_1", "title": "修复登录",
        "cwd": "D:/proj/LoginApp", "created_at": 1750000001, "updated_at": 1750000005,
        "model": "test-model", "meta": {}, "events": events,
    }], signature="t")
    yield s
    s.close()


@pytest.fixture()
def client(store):
    from fastapi.testclient import TestClient
    from agentmemhub.web.app import create_app
    app = create_app(store.db_path)
    return TestClient(app, base_url="http://127.0.0.1:8086")


def test_stats_shape(client):
    r = client.get("/api/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["meta"]["totalConversations"] == 1
    assert data["meta"]["totalEvents"] == 5
    assert any(s["source"] == "zcode" for s in data["stats"]["sources"])
    assert {"user", "tool", "reasoning"} <= {r["role"] for r in data["stats"]["roles"]}
    assert len(data["stats"]["dailyTrend"]) >= 1


def test_facets(client):
    r = client.get("/api/facets")
    assert r.status_code == 200
    f = r.json()
    assert "zcode" in f["sources"]
    assert "LoginApp" in f["workspaces"]


def test_conversations_list_and_filters(client):
    r = client.get("/api/conversations?page=1&page_size=10")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 1 and d["items"][0]["id"] == "sess_1"
    assert d["items"][0]["workspace"] == "LoginApp"          # camelCase 契约

    # source 过滤（无命中）
    r = client.get("/api/conversations?sources=opencode,qwen")
    assert r.json()["total"] == 0

    # workspace 过滤（命中）
    r = client.get("/api/conversations?workspace=LoginApp")
    assert r.json()["total"] == 1


def test_conversations_search(client):
    r = client.get("/api/conversations?q=监听器")       # reasoning 正文命中
    assert r.status_code == 200
    assert r.json()["total"] == 1


def test_events_short_keys(client):
    r = client.get("/api/conversations/zcode/sess_1/events")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 5 and not d["capped"]
    evs = d["events"]
    tool = next(e for e in evs if e["r"] == "tool")
    assert tool["tn"] == "Bash" and "npm" in tool["ti"]
    patch = next(e for e in evs if e["r"] == "patch")
    assert patch["pf"] == "src/login.ts"
    # 记忆锚字段：turn_key/src_id 透传（前端轮次分组用）；无注入事件不带 sys
    user = next(e for e in evs if e["r"] == "user")
    assert user["tk"] == "p:1" and user["si"] == "p:1"
    assert all("sys" not in e for e in evs)


def test_events_pagination(client):
    """标准 offset/limit 分页：两页不重叠、拼起来等于全量。"""
    r0 = client.get("/api/conversations/zcode/sess_1/events?offset=0&limit=2").json()
    r1 = client.get("/api/conversations/zcode/sess_1/events?offset=2&limit=2").json()
    assert r0["total"] == 5 and len(r0["events"]) == 2
    ids0 = {e["s"] for e in r0["events"]}
    ids1 = {e["s"] for e in r1["events"]}
    assert not (ids0 & ids1) and len(ids0 | ids1) == 4
    assert r1["capped"] is True          # 还有更多页


def test_events_turn_offset_locates_turn_page(client, store):
    """深链「记忆 → 会话」的轮次锚：服务端按 turn_key 给出首条事件偏移（可能不在尾页）。

    前端拿到 turnOffset 后才会翻到对应的那一页再去 DOM 里高亮，否则会静默停在尾页。
    """
    evs = renumber([
        Event(role="user", content="第一轮", time=1750000010, src_id="q:1", turn_key="q:1"),
        Event(role="assistant", content="答一", time=1750000011, turn_key="q:1"),
        Event(role="user", content="第二轮", time=1750000012, src_id="q:2", turn_key="q:2"),
        Event(role="assistant", content="答二", time=1750000013, turn_key="q:2"),
    ])
    store.replace_source("zcode", [{
        "source": "zcode", "id": "sess_1", "title": "修复登录",
        "cwd": "D:/proj/LoginApp", "created_at": 1750000010, "updated_at": 1750000013,
        "model": "test-model", "meta": {}, "events": evs,
    }], signature="t2")
    base = "/api/conversations/zcode/sess_1/events"
    assert client.get(base).json()["turnOffset"] is None          # 没传 turn
    assert client.get(base + "?turn=nope").json()["turnOffset"] is None
    # 第二轮首条事件在下标 2：即使请求的是别的位置也要能算出它
    assert client.get(base + "?turn=q%3A2").json()["turnOffset"] == 2
    assert client.get(base + "?turn=q%3A1&offset=2&limit=2").json()["turnOffset"] == 0


def test_conversations_date_range(client):
    """精确时间段筛选（dateFrom/dateTo）。"""
    ts = 1750000001  # 样例会话 createdAt
    hit = client.get(f"/api/conversations?dateFrom={ts - 10}&dateTo={ts + 10}&all=1").json()
    assert hit["total"] == 1
    miss = client.get(f"/api/conversations?dateFrom={ts + 1000}&all=1").json()
    assert miss["total"] == 0


def test_events_404(client):
    assert client.get("/api/conversations/zcode/no_such/events").status_code == 404


def test_rename_and_delete_roundtrip(client, store):
    # 改标题
    r = client.patch("/api/conversations/zcode/sess_1/title",
                     json={"title": "新标题"})
    assert r.status_code == 200
    assert store.get_conversation("zcode", "sess_1")["title"] == "新标题"

    # 删除
    r = client.delete("/api/conversations/zcode/sess_1")
    assert r.status_code == 200
    assert r.json()["eventsRemoved"] == 5
    assert store.get_conversation("zcode", "sess_1") is None

    # 再删 → 404
    assert client.delete("/api/conversations/zcode/sess_1").status_code == 404


def test_folders_endpoint(client):
    r = client.get("/api/folders")
    assert r.status_code == 200
    folders = r.json()["folders"]
    entry = next(f for f in folders if f["workspace"] == "LoginApp")
    assert entry["bySource"] == {"zcode": 1}


def test_engine_status_shape(client):
    """记忆引擎状态端点：形状契约（online 是 bool；不要求引擎真的在线）。"""
    r = client.get("/api/engine/status")
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d["online"], bool)
    assert "base_url" in d
    assert "plugin_dir" in d or d["plugin_dir"] is None


def test_engine_search_online_or_offline(client):
    """检索端点：引擎在线→200+hits；离线→503。两种环境都应可预期。"""
    r = client.get("/api/engine/search", params={"q": "登录"})
    assert r.status_code in (200, 503)
    if r.status_code == 200:
        d = r.json()
        assert isinstance(d["hits"], list)
        for h in d["hits"]:
            assert {"tier", "refKind", "snippet"} <= set(h)


def test_engine_search_结果层筛选与字段透出(client, monkeypatch):
    """2026-12-15：检索记忆支持层级/来源/性质筛选（结果层），并透出 kind/origin/wikiPath。

    引擎先按召回档凑候选、面板再过滤 → 不能先截 top 再滤（会把想要的层级滤没）。
    """
    from agentmemhub import engine_api
    hits = [
        {"tier": 1, "refKind": "trace", "kind": "message", "origin": "native",
         "source": "zcode", "conversationId": "c1", "turnKey": "t1",
         "title": "会话", "snippet": "消息片段", "score": 0.9, "atomic": False},
        {"tier": 2, "refKind": "trace", "kind": "memory", "origin": "native",
         "source": "mcp", "conversationId": "", "turnKey": "",
         "title": "记忆", "snippet": "原子记忆", "score": 0.8, "atomic": True},
        {"tier": 1, "refKind": "trace", "kind": "page", "origin": "external",
         "source": "wiki", "wikiPath": "a/b.md", "conversationId": "",
         "title": "页面", "snippet": "知识页", "score": 0.7, "atomic": False},
    ]
    calls = []

    def fake(method, path, body=None, **kw):
        calls.append((method, path, body))
        if path.endswith("/overview"):
            return {"episodes": 1, "traces": 3}
        return {"hits": hits}

    monkeypatch.setattr(engine_api, "engine_request", fake)

    d = client.get("/api/engine/search", params={"q": "x", "kind": "memory"}).json()
    assert [h["kind"] for h in d["hits"]] == ["memory"]
    assert d["matched"] == 1
    assert d["hits"][0]["origin"] == "native" and d["hits"][0]["source"] == "mcp"
    assert {"kind", "origin", "wikiPath"} <= set(d["hits"][0])

    d = client.get("/api/engine/search", params={"q": "x", "origin": "external"}).json()
    assert [h["kind"] for h in d["hits"]] == ["page"]
    assert d["hits"][0]["wikiPath"] == "a/b.md"
    assert calls[-1][2].get("origin") == "external", "单值 origin 应透传引擎缩小候选池"

    d = client.get("/api/engine/search", params={"q": "x", "kind": "message,memory"}).json()
    assert len(d["hits"]) == 2 and d["matched"] == 2

    # 先过滤后截断：top=1 + kind=memory 仍能拿到 memory（不是先截 1 条 message 再滤成空）
    d = client.get("/api/engine/search", params={"q": "x", "kind": "memory", "top": 1}).json()
    assert [h["kind"] for h in d["hits"]] == ["memory"] and d["matched"] == 1

    d = client.get("/api/engine/search", params={"q": "x", "source": "wiki"}).json()
    assert [h["kind"] for h in d["hits"]] == ["page"]

    d = client.get("/api/engine/search", params={"q": "x", "kind": "nope"}).json()
    assert d["hits"] == [] and d["matched"] == 0


def test_engine_traces_online_or_offline(client):
    r = client.get("/api/engine/traces", params={"limit": 5})
    assert r.status_code in (200, 503)
    if r.status_code == 200:
        d = r.json()
        assert "total" in d and isinstance(d["traces"], list)


def test_health_shape(client):
    """健康检查端点：形状契约（面板「记忆库健康」卡片强依赖字段名）。"""
    r = client.get("/api/health")
    assert r.status_code in (200, 503)
    if r.status_code != 200:
        return
    d = r.json()
    assert {"healthy", "issues", "units", "updated_at_null", "has_fts",
            "fts_rows", "projections", "active_with_projection",
            "stale_projections", "vec_tables", "recent"} <= set(d)
    assert isinstance(d["issues"], list)
    assert isinstance(d["healthy"], bool)
    # healthy 与 issues 必须自洽——面板据此决定徽标文案与配色
    assert d["healthy"] == (not d["issues"])


def test_health_reclaim_shape(client):
    """回收端点：幂等；空库应回 0，并带回回收后的指标。"""
    r = client.post("/api/health/reclaim")
    assert r.status_code in (200, 502, 503)
    if r.status_code != 200:
        return
    d = r.json()
    assert d["reclaimed"] == 0
    assert "health" in d and isinstance(d["health"]["issues"], list)


def test_config_view_带体检结果(client):
    """`GET /api/config` 的读取契约：条目 + 环境变量覆盖 + example 对比。

    体检（`drift`）只**报告**升级后没跟上的配置键，绝不写文件。所以这里除了形状，
    还要确认调用前后配置文件没被动过。
    （写回是另一个接口 `PUT /api/config`，契约在 `tests/test_web_config.py`。）
    """
    from agentmemhub.config import PROJECT_ROOT
    p = PROJECT_ROOT / "agentmemhub.yaml"
    before = p.read_bytes()

    r = client.get("/api/config")
    assert r.status_code == 200
    d = r.json()
    assert d["exists"] is True
    assert d["file"].endswith("agentmemhub.yaml")
    assert d["entries"], "解析不出配置项，设置页会是空的"

    leaf = next(e for e in d["entries"] if not e["is_section"])
    assert {"path", "key", "depth", "value_raw", "comment", "line"} <= set(leaf)

    dr = d["drift"]
    assert dr["example_exists"] is True
    assert set(dr["counts"]) == {"missing", "obsolete", "changed"}

    assert p.read_bytes() == before, "只读接口不能改动配置文件"
