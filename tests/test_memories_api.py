"""记忆报表 API 测试：UNION 查询、筛选、分页、会话联动、sessionUid 反查。

隔离策略：采集库与索引库都指向临时文件；rag_bridge.settings 用 configure
注入（数据路径指向临时目录），不触碰生产数据。
"""
from __future__ import annotations

import dataclasses
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agentmemhub.models import Event, renumber
from agentmemhub import rag_bridge
from agentmemhub.store import Store


@pytest.fixture()
def memories_env(tmp_path, monkeypatch):
    """临时采集库 + 临时索引库，注入 rag_bridge.settings；返回 (client, paths)。"""
    from pathlib import Path

    from agentmemhub.rag.config import load_settings
    from agentmemhub.rag.ingest import open_index, ensure_bridge_schema
    from agentmemhub.distill import ensure_distill_schema
    from agentmemhub.rag.memstore import ensure_memstore_schema

    src_path = tmp_path / "agentmemhub.db"
    store = Store(src_path)
    evs = renumber([Event(role="user", content="会话一", time=1)])
    store.replace_source("zcode", [{"source": "zcode", "id": "c1", "title": "会话甲",
                                    "cwd": "w", "created_at": 1, "updated_at": 1,
                                    "model": "m", "meta": {}, "events": evs}],
                         signature="t")
    store.close()

    idx_path = tmp_path / "session_rag.db"
    conn = open_index(idx_path)
    conn.row_factory = sqlite3.Row
    ensure_distill_schema(conn)
    ensure_memstore_schema(conn)
    ensure_bridge_schema(conn)   # units.legacy_id/tags 补列——api_memories 去重依赖
    # 两条蒸馏记忆（不同会话/类型）+ 一条手动记忆
    for i, (cid, mtype, content) in enumerate(
            (("c1", "decision", "会话一的蒸馏结论"),
             ("c1", "fact", "会话一的事实记录"),
             ("c2", "lesson", "会话二的踩坑教训"))):
        conn.execute(
            "INSERT INTO distilled_memories"
            "(source, conversation_id, slice_key, turn_key, type, topic, content,"
            " confidence, status, content_hash, prompt_ver, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("zcode", cid, "s0", f"tk{i}", mtype, f"主题{i}", content,
             "high", "new", f"h{i}", 1, 1000 + i))
    # units 投影 + 分值：h0/h1 已投影（dst_<hash>），h2 故意不投影
    for i, h in enumerate(("h0", "h1")):
        cur = conn.execute(
            "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
            " src_id, time, text, chars, legacy_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("zcode", "c1", -1 - i, "distilled", f"tk{i}", f"dst_{h}",
             1000 + i, f"投影条目{i}", 5, f"mcp_leg{i}"))
        conn.execute(
            "INSERT INTO unit_values(unit_id, value, updated_at) VALUES(?,?,?)",
            (cur.lastrowid, 0.3, 1000))
    cur = conn.execute(
        "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
        " src_id, time, text, chars, legacy_id) VALUES('memory','mcp',1,'user','mcp',"
        "'mcp_manual1',500,'Agent 手动写入的记忆',9,'mcp_manual1')")
    conn.execute(
        "INSERT INTO unit_values(unit_id, value, updated_at) VALUES(?,?,?)",
        (cur.lastrowid, 0.6, 500))
    conn.commit()
    conn.close()

    settings = dataclasses.replace(load_settings(), source_db=src_path,
                                   index_db=idx_path)
    rag_bridge.configure(settings)

    from agentmemhub.web.app import create_app as _ca
    client = TestClient(_ca(src_path), base_url="http://127.0.0.1:8086")
    yield client, {"src": src_path, "idx": idx_path}
    rag_bridge.reset_settings()
    from agentmemhub.rag.runtime import reset_embedders
    reset_embedders()


def test_memories_union_distill_and_manual(memories_env):
    """记忆报表 = 蒸馏终稿 ∪ Agent 手动记忆（origin 区分）。"""
    client, _ = memories_env
    d = client.get("/api/memories", params={"status": "all"}).json()
    assert d["total"] == 4
    origins = {i["origin"] for i in d["items"]}
    assert origins == {"distilled", "manual"}


def test_memories_active_default_excludes_merged(memories_env):
    """默认只看有效终稿；归档（merged/duplicate）用 status=all 才出现。"""
    client, paths = memories_env
    c = sqlite3.connect(str(paths["idx"]))
    c.execute("UPDATE distilled_memories SET status='merged'"
              " WHERE content_hash='h0'")
    c.commit(); c.close()
    assert client.get("/api/memories").json()["total"] == 3
    assert client.get("/api/memories", params={"status": "all"}).json()["total"] == 4


def test_memories_filter_by_type(memories_env):
    d = client = memories_env[0].get(
        "/api/memories", params={"type": "lesson"}).json()
    assert d["total"] == 1 and d["items"][0]["type"] == "lesson"


def test_memories_filter_by_conversation(memories_env):
    """会话 → 记忆联动：按 conversationId 筛选。"""
    client, _ = memories_env
    d = client.get("/api/memories", params={"conversationId": "c1"}).json()
    assert d["total"] == 2
    assert {i["content"] for i in d["items"]} == {"会话一的蒸馏结论", "会话一的事实记录"}


def test_memories_filter_by_session_uid(memories_env):
    """全局会话 uid → 记忆（会话报表跳转记忆报表的绑定链路）。"""
    client, paths = memories_env
    c = sqlite3.connect(str(paths["src"]))
    uid = c.execute("SELECT session_uid FROM conversations WHERE id='c1'").fetchone()[0]
    c.close()
    d = client.get("/api/memories", params={"sessionUid": uid}).json()
    assert d["total"] == 2
    assert client.get("/api/memories", params={"sessionUid": 99999}).json()["total"] == 0


def test_memories_keyword_and_pagination(memories_env):
    client, _ = memories_env
    d = client.get("/api/memories", params={"q": "踩坑"}).json()
    assert d["total"] == 1
    p1 = client.get("/api/memories", params={"status": "all", "page_size": 2,
                                             "page": 1}).json()
    p2 = client.get("/api/memories", params={"status": "all", "page_size": 2,
                                             "page": 2}).json()
    assert len(p1["items"]) == 2 and len(p2["items"]) == 2
    ids1 = {(i["origin"], i["id"]) for i in p1["items"]}
    ids2 = {(i["origin"], i["id"]) for i in p2["items"]}
    assert not (ids1 & ids2), "分页不得重叠"


def test_memories_stats_shape(memories_env):
    d = memories_env[0].get("/api/memories").json()
    assert set(d["stats"].keys()) == {"byType", "byStatus", "bySource", "expired"}


def test_memories_ttl_默认过滤过期_勾选后含过期(memories_env):
    """TTL 到期默认不进报表（口径与召回面一致），勾「含过期」才出现。

    `stats.expired` **不受**开关影响 —— 不勾开关也要能知道"有 N 条到期了"，
    否则用户永远不会去勾它。
    """
    client, paths = memories_env
    conn = sqlite3.connect(paths["idx"])
    conn.execute("UPDATE distilled_memories SET expires_at = 1"
                 " WHERE content_hash = 'h2'")
    conn.commit()
    conn.close()

    d = client.get("/api/memories", params={"status": "all"}).json()
    assert d["total"] == 3, "过期条目默认被过滤（3 蒸馏+1 手动 - 1 过期）"
    assert d["stats"]["expired"] == 1
    assert all(i["content"] != "会话二的踩坑教训" for i in d["items"])
    assert all(i["expired"] is False for i in d["items"])

    d2 = client.get("/api/memories",
                    params={"status": "all", "includeExpired": "1"}).json()
    assert d2["total"] == 4
    assert d2["stats"]["expired"] == 1, "角标不随开关变化"
    hit = [i for i in d2["items"] if i["content"] == "会话二的踩坑教训"]
    assert len(hit) == 1
    assert hit[0]["expired"] is True
    assert hit[0]["expires_at"] == 1, "永不过期归一为 0，到期为 epoch 秒"


def test_memory_expire_取消与续期(memories_env):
    """面板 TTL 动作：续期从**当前时刻**起算；取消 = 置空（账本不删）。"""
    import time

    client, paths = memories_env
    conn = sqlite3.connect(paths["idx"])
    mid = conn.execute("SELECT id FROM distilled_memories"
                       " WHERE content_hash = 'h0'").fetchone()[0]
    conn.close()

    r = client.post(f"/api/memories/{mid}/expire",
                    json={"action": "renew", "days": 7})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] and d["action"] == "renew"
    assert d["expires_at"] >= int(time.time()) + 7 * 86400 - 5

    r2 = client.post(f"/api/memories/{mid}/expire", json={"action": "clear"})
    assert r2.status_code == 200
    assert r2.json()["expires_at"] == 0

    # 天数越界（0 / 3651）与未知 action → 400；不存在 → 404
    assert client.post(f"/api/memories/{mid}/expire",
                       json={"action": "renew", "days": 0}).status_code == 400
    assert client.post(f"/api/memories/{mid}/expire",
                       json={"action": "renew", "days": 3651}).status_code == 400
    assert client.post(f"/api/memories/{mid}/expire",
                       json={"action": "nope"}).status_code == 400
    assert client.post("/api/memories/999999/expire",
                       json={"action": "clear"}).status_code == 404


def test_memories_ttl_降级_索引库缺列时仍可读(memories_env):
    """索引库还没跑过迁移（缺 `expires_at` 列）时，报表与详情必须仍能打开。

    实测踩过：面板对着生产库直接 500（`no such column: m.expires_at`）——
    只读连接**不能** ALTER 建列，而 TTL 只是可选能力，缺列就该降级成
    "永不过期"而不是把整个记忆报表打死。
    """
    client, paths = memories_env
    conn = sqlite3.connect(paths["idx"])
    conn.execute("ALTER TABLE distilled_memories DROP COLUMN expires_at")
    conn.commit()
    conn.close()

    d = client.get("/api/memories", params={"status": "all"}).json()
    assert d["stats"]["expired"] == 0
    assert all(i["expires_at"] == 0 and i["expired"] is False
               for i in d["items"])

    mid = d["items"][0]["id"]
    det = client.get(f"/api/memories/{mid}")
    assert det.status_code == 200
    assert det.json()["expires_at"] == 0
    assert det.json()["expired"] is False

    # 「取消过期」是写操作，缺列时给可执行提示（跑一次增量/sync），不是 500
    r = client.post(f"/api/memories/{mid}/expire", json={"action": "clear"})
    assert r.status_code == 503
    assert "sync" in r.json()["detail"]


def test_memory_detail_缺wiki_ignore_at也降级而不500(memories_env):
    client, paths = memories_env
    conn = sqlite3.connect(paths["idx"])
    conn.execute("ALTER TABLE distilled_memories DROP COLUMN wiki_ignore_at")
    conn.commit(); conn.close()
    mid = client.get("/api/memories", params={"status": "all"}).json()["items"][0]["id"]
    r = client.get(f"/api/memories/{mid}")
    assert r.status_code == 200, r.text
    assert r.json()["wiki_ignore_at"] is None


def test_conversations_carry_session_uid(memories_env):
    """会话列表带全局 uid（会话报表 → 记忆报表的导航键）。"""
    client, paths = memories_env
    r = client.get("/api/conversations").json()
    rows = [x for x in r["items"] if x["id"] == "c1"]
    assert rows and isinstance(rows[0]["sessionUid"], int)


def test_memories_carry_unit_ref_and_value(memories_env):
    """报表带 unit_id / value / manual_value：面板 ⭐ 加权与 👍👎 的定位锚。

    未投影的归档条目 unit_id 为 null（该条不在召回面上，面板禁用加权）。
    """
    client, _ = memories_env
    d = client.get("/api/memories", params={"status": "all"}).json()
    by_content = {i["content"]: i for i in d["items"]}
    m = by_content["会话一的蒸馏结论"]                 # 已投影 dst_h0
    assert m["unit_id"] is not None and m["value"] == 0.3
    assert m["manual_value"] is None
    man = by_content["Agent 手动写入的记忆"]          # units.id 即 unit_id
    assert man["unit_id"] is not None and man["value"] == 0.6
    assert by_content["会话二的踩坑教训"]["unit_id"] is None


def test_memories_sort_by_value(memories_env):
    """sort=value：手动权重优先于自动值；无分条目沉底。"""
    client, paths = memories_env
    c = sqlite3.connect(str(paths["idx"]))
    c.execute("UPDATE unit_values SET manual_value=1.0 WHERE unit_id="
              "(SELECT id FROM units WHERE src_id='dst_h1')")
    c.commit(); c.close()
    d = client.get("/api/memories",
                   params={"status": "all", "sort": "value"}).json()
    vals = [i["manual_value"] if i["manual_value"] is not None else i["value"]
            for i in d["items"]]
    nums = [v for v in vals if v is not None]
    assert nums == sorted(nums, reverse=True)
    assert d["items"][0]["content"] == "会话一的事实记录"   # manual 1.0 居首
    assert d["items"][-1]["unit_id"] is None               # 无分沉底


def test_memories_sort_fields_and_order(memories_env):
    """表头排序：type/confidence/status/source/conversation + asc/desc。

    conversation 依赖 ATTACH 采集库按会话标题排序（标题在采集库）。
    """
    client, _ = memories_env
    d = client.get("/api/memories", params={"status": "all", "sort": "type",
                                            "order": "asc"}).json()
    types = [i["type"] for i in d["items"]]
    assert types == sorted(types)
    d2 = client.get("/api/memories", params={"status": "all", "sort": "conversation",
                                             "order": "asc"}).json()
    keys = [i["conversation_title"] or i["conversation_id"] for i in d2["items"]]
    assert keys == sorted(keys)
    d3 = client.get("/api/memories", params={"status": "all", "sort": "confidence",
                                             "order": "asc"}).json()
    rank = {None: 3, "high": 0, "medium": 1, "low": 2}
    ranks = [rank[i["confidence"]] for i in d3["items"]]
    assert ranks == sorted(ranks)
    # 未知字段回退 time（不报错）
    d4 = client.get("/api/memories", params={"status": "all", "sort": "bogus"}).json()
    assert d4["total"] == 4


def test_memories_conversation_flag_and_feedback_state(memories_env, monkeypatch):
    """has_conversation：MCP 原子记忆（占位会话 mcp）不得可点为会话链接（404 根因）；
    fb_polarity + 状态式反馈：点赞可高亮、再点同极性=取消、干净回退初始分。

    feedback 端点走 engine_request → 本用例显式 opt-in rag 后端（进程内直调）。
    """
    monkeypatch.setenv("AGENTMEMHUB_BACKEND", "rag")
    client, _ = memories_env
    d = client.get("/api/memories", params={"status": "all"}).json()
    by = {i["content"]: i for i in d["items"]}
    assert by["会话一的蒸馏结论"]["has_conversation"] is True
    assert by["Agent 手动写入的记忆"]["has_conversation"] is False
    assert all(i["fb_polarity"] is None for i in d["items"])

    uid = by["会话一的蒸馏结论"]["unit_id"]
    r = client.post("/api/engine/feedback",
                    params={"traceId": f"unit:{uid}", "polarity": "positive"})
    assert r.status_code == 200, r.text
    d2 = client.get("/api/memories", params={"status": "all"}).json()
    m2 = {i["content"]: i for i in d2["items"]}["会话一的蒸馏结论"]
    assert m2["fb_polarity"] == "positive" and m2["value"] == 1.0

    r2 = client.post("/api/engine/feedback",
                     params={"traceId": f"unit:{uid}", "revoke": True})
    assert r2.status_code == 200, r2.text
    d3 = client.get("/api/memories", params={"status": "all"}).json()
    m3 = {i["content"]: i for i in d3["items"]}["会话一的蒸馏结论"]
    assert m3["fb_polarity"] is None
    assert m3["value"] == 0.3, "取消后回蒸馏来源初始分"


# ----------------------------------------------------------------------
# 单条记忆详情（/api/memories/{mid}）：wiki 正文里的 [mNNN] 点开看的就是它
# ----------------------------------------------------------------------

def test_memory_detail_带完整溯源(memories_env):
    """能落回"哪条会话、第几轮、索引侧哪个 unit" —— 这是可点引用的全部意义。"""
    client, _ = memories_env
    d = client.get("/api/memories/1").json()
    assert d["id"] == 1
    assert d["content"] == "会话一的蒸馏结论"
    assert d["source"] == "zcode"
    assert d["type"] == "decision" and d["topic"] == "主题0"
    # 采集库里确有 c1 → 会话标题可如实给前端
    assert d["has_conversation"] is True
    assert d["conversation_title"] == "会话甲"
    # 字段存在即可（fixture 的 replace_source 不一定写 session_uid）
    assert "session_uid" in d
    # 索引侧：h0 已投影成 dst_h0，应能定位到 unit 与价值分
    assert d["unit_id"] is not None
    assert abs(d["value"] - 0.3) < 1e-9
    # 未被归并 → 不该冒出 merged_into
    assert d["merged_into"] is None


def test_memory_detail_无会话记忆(memories_env):
    """c2 不在采集库（MCP 直写同理）→ has_conversation=False。

    前端据此外**不渲染**会话链接：`mcp` / `direct-*` 这类 conversation_id
    是占位值，点进去只会 404，比不给链接更让人困惑。
    """
    client, _ = memories_env
    d = client.get("/api/memories/3").json()
    assert d["has_conversation"] is False
    assert d["conversation_title"] == ""
    # h2 没有投影行 → 索引侧字段全空，但接口照样 200（不能因缺投影就 500）
    assert d["unit_id"] is None and d["value"] is None


def test_memory_detail_不存在404(memories_env):
    client, _ = memories_env
    r = client.get("/api/memories/99999")
    assert r.status_code == 404
    assert "不存在" in r.json()["detail"]


def test_memory_detail_归并给出主记忆(memories_env):
    """被归并的行要指回主记忆：否则读者点开一条"已并走"的记忆会以为内容丢了。"""
    client, paths = memories_env
    conn = sqlite3.connect(paths["idx"])
    conn.execute("UPDATE distilled_memories SET status='merged', dedup_of=1 WHERE id=3")
    conn.commit()
    conn.close()

    d = client.get("/api/memories/3").json()
    assert d["status"] == "merged"
    assert d["merged_into"] == 1


# ── 写入会话（source_session_id）：面板「写入会话」列的数据面 ──────────────
#
# 与「来源会话」（conversation_title）不是一回事：那个是蒸馏所属会话，
# MCP 直写的 conversation_id 是 `direct-YYYY-MM-DD` **虚拟分桶**、本就没有标题；
# 本组测的这个才是「这条记忆从哪个真实会话写出来的」。

def _set_session(path, content_hash, value):
    c = sqlite3.connect(str(path))
    c.execute("UPDATE distilled_memories SET source_session_id=?"
              " WHERE content_hash=?", (value, content_hash))
    c.commit()
    c.close()


def test_memories_expose_source_session_id(memories_env):
    """报表要带出真实来源会话；未记录的历史记忆与手动路均为 None（不是空串）。"""
    client, paths = memories_env
    _set_session(paths["idx"], "h0", "dsh:session-abc")

    d = client.get("/api/memories", params={"status": "all"}).json()
    by_content = {i["content"]: i for i in d["items"]}
    assert by_content["会话一的蒸馏结论"]["source_session_id"] == "dsh:session-abc"
    # 历史记忆（改造前写入，数据不存在）→ None；前端据此显示破折号
    assert by_content["会话一的事实记录"]["source_session_id"] is None
    # 手动路（units 投影）没有该列 → 恒为 None
    manual = [i for i in d["items"] if i["origin"] == "manual"][0]
    assert manual["source_session_id"] is None


def test_memories_sort_by_conversation_uses_session_when_no_unified(memories_env):
    """「来源会话」一列承载两种来源：没有统一会话时，用写入会话参与排序。

    面板只有一列（不再是「来源会话」+「写入会话」两列），所以排序键也只有一个：
    `conversation`。它必须能在 MCP 直写记忆（无统一会话）上退到
    `source_session_id`，否则那批记忆在这列上永远排不出有意义的结果。
    """
    client, paths = memories_env
    # h2 的 conversation_id='c2' 在采集库里不存在 → 没有统一会话标题
    _set_session(paths["idx"], "h2", "dsh:session-zzz")

    asc = client.get("/api/memories", params={"status": "all",
                                              "sort": "conversation",
                                              "order": "asc"}).json()
    desc = client.get("/api/memories", params={"status": "all",
                                               "sort": "conversation",
                                               "order": "desc"}).json()
    assert asc["items"][0]["content"] == "会话二的踩坑教训"
    assert desc["items"][-1]["content"] == "会话二的踩坑教训"


def test_memory_detail_exposes_source_session_id(memories_env):
    """单条详情（wiki 引用浮层）同样要带写入会话，与报表口径一致。"""
    client, paths = memories_env
    c = sqlite3.connect(str(paths["idx"]))
    mid = c.execute("SELECT id FROM distilled_memories"
                    " WHERE content_hash='h0'").fetchone()[0]
    c.close()
    _set_session(paths["idx"], "h0", "dsh:session-detail")

    d = client.get(f"/api/memories/{mid}").json()
    assert d["source_session_id"] == "dsh:session-detail"


def test_memories_allTotal_不受筛选影响(memories_env):
    """2026-12-15：侧栏「记忆报表」徽章用全量活跃数，不随筛选 / 空结果变小。

    修复前：loadMemories() 把徽章写成 `MEMF.total`，筛到 0 条 → 徽章变 0。
    """
    client, _ = memories_env
    base = client.get("/api/memories").json()
    assert base["allTotal"] == base["total"] == 4

    filtered = client.get("/api/memories", params={"type": "lesson"}).json()
    assert filtered["total"] == 1
    assert filtered["allTotal"] == 4, "筛选不能改小全量徽章数"

    empty = client.get("/api/memories", params={"sessionUid": 99999}).json()
    assert empty["total"] == 0 and empty["items"] == []
    assert empty["allTotal"] == 4, "会话无匹配的空结果也要带全量数"


def test_memory_write_校验错误(memories_env):
    client, _ = memories_env
    r = client.post("/api/memories", json={"content": "   "})
    assert r.status_code == 400 and "不能为空" in r.json()["detail"]
    r = client.post("/api/memories", json={"content": "x", "source": "bogus"})
    assert r.status_code == 400 and "source" in r.json()["detail"]
    r = client.post("/api/memories", json={"content": "x", "importance": "huge"})
    assert r.status_code == 400 and "importance" in r.json()["detail"]


def test_memory_write_mcp_走_memory_save_同一条路径(memories_env, monkeypatch):
    """网页「MCP 写入」必须调 mcp_server._save（不是重写一套写入逻辑）。"""
    client, _ = memories_env
    from agentmemhub import mcp_server
    seen = {}

    def fake_save(args):
        seen.update(args)
        return "记忆已写入（id=mcp_test，imported=1）\n内容：网页写的记忆"

    monkeypatch.setattr(mcp_server, "_save", fake_save)
    r = client.post("/api/memories", json={
        "content": " 网页写的记忆 ", "source": "mcp", "importance": "high",
        "type": "decision", "topic": "来源", "ttl_days": 7, "tags": ["网页", " "],
    })
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["source"] == "mcp" and "mcp_test" in d["message"]
    assert seen["content"] == "网页写的记忆"
    assert seen["importance"] == "high" and seen["type"] == "decision"
    assert seen["topic"] == "来源" and seen["ttl_days"] == 7
    assert seen["tags"] == ["网页"]
    assert seen["_web"] is True, "网页入口必须打标，让 model/actor/path 能区分"


def test_memory_write_mcp_重复内容409(memories_env, monkeypatch):
    client, _ = memories_env
    from agentmemhub import mcp_server

    def fake_save(args):
        raise mcp_server._ToolError(
            # 文案刻意不带 imported=0：只有按稳定错误码分类才会回 409，
            # 若退回旧的子串判断（或按前缀猜）这里会暴露。
            "内容与已有记忆相同（幂等去重），未重复写入",
            code=mcp_server.ERR_DUPLICATE_CONTENT)

    monkeypatch.setattr(mcp_server, "_save", fake_save)
    r = client.post("/api/memories", json={"content": "重复", "source": "mcp"})
    assert r.status_code == 409 and "幂等去重" in r.json()["detail"]


def test_memory_write_mcp_暂未生效返回503而不是重复(memories_env, monkeypatch):
    """M6：可重试的 imported=0 不是幂等重复，不能误导用户以为内容已存在。"""
    client, _ = memories_env
    from agentmemhub import rag_bridge

    monkeypatch.setattr(rag_bridge, "save_memory_trace",
                        lambda *a, **kw: {"imported": 0, "skipped": 1})
    r = client.post("/api/memories", json={"content": "本次暂时没有写进去的记忆",
                                           "source": "mcp"})
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert "未生效" in detail and "请稍后重试" in detail
    assert "相同" not in detail and "幂等去重" not in detail


def test_memory_write_manual_只写召回索引(memories_env, monkeypatch):
    client, paths = memories_env
    from agentmemhub import rag_bridge
    calls = []

    def fake_trace(text, **kw):
        calls.append((text, kw))
        return {"imported": 1}

    monkeypatch.setattr(rag_bridge, "save_memory_trace", fake_trace)
    r = client.post("/api/memories", json={"content": "手动写入网页", "source": "manual",
                                           "importance": "low", "tags": ["手动"]})
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "manual" and d["id"].startswith("mcp_")
    text, kw = calls[0]
    assert text == "手动写入网页"
    assert kw["value"] == 0.4 and kw["priority"] == 0.4
    assert kw["tags"] == ["手动"]
    c = sqlite3.connect(str(paths["idx"]))
    n = c.execute("SELECT COUNT(*) FROM distilled_memories WHERE content='手动写入网页'"
                  ).fetchone()[0]
    c.close()
    assert n == 0, "手动写入不得进蒸馏账本"

    monkeypatch.setattr(rag_bridge, "save_memory_trace",
                        lambda text, **kw: {"imported": 0})
    r = client.post("/api/memories", json={"content": "手动写入网页", "source": "manual"})
    assert r.status_code == 409
