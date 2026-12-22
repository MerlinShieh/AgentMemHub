"""召回命中统计与低价值记忆报表（recall_stats）测试。

覆盖：命中 upsert 口径、报表过滤语义（老记忆无命中 / 老记忆近期命中过 /
年轻记忆 / 非记忆单元）、hybrid_search 埋点真的落库、统计失败不炸检索。
"""
from __future__ import annotations

import sqlite3
import time

from agentmemhub.rag.recall_stats import (
    hits_db_path, last_hit_times, record_hits, stale_memories)
from agentmemhub.rag.ingest import ensure_vec_table, open_index


def _mk_index(tmp_path, name="idx.db"):
    """建一个带 units schema 的索引库并返回 (路径, 连接)。"""
    p = tmp_path / name
    conn = open_index(p)
    return p, conn


def _insert_unit(conn, uid, *, role, source="probe", src_id=None,
                 text="记忆内容", t=None):
    conn.execute(
        "INSERT INTO units(id, source, conversation_id, seq, role, turn_key,"
        " src_id, time, title, text, chars)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (uid, source, f"conv-{uid}", 1, role, "tk",
         src_id or f"src-{uid}", t if t is not None else int(time.time()),
         "标题", text, len(text)))


NOW = int(time.time())
OLD = NOW - 120 * 86400        # 120 天前（> 默认 90 天窗口）


def test_record_hits_upsert_counts(tmp_path):
    p, conn = _mk_index(tmp_path)
    conn.close()
    assert record_hits(p, [1], ts=NOW) == 1
    assert record_hits(p, [1, 2], ts=NOW + 10) == 2
    db = sqlite3.connect(hits_db_path(p))
    rows = dict(db.execute("SELECT unit_id, hit_count FROM unit_recall_stats"))
    last = dict(db.execute("SELECT unit_id, last_hit_at FROM unit_recall_stats"))
    db.close()
    assert rows == {1: 2, 2: 1}
    assert last[1] == NOW + 10                 # last_hit_at 更新为最近一次


def test_record_hits_never_raises_on_bad_path(tmp_path):
    """契约：统计是旁路，库不可写（路径是目录等）也不抛错、只返回 0。"""
    bad = tmp_path / "nope" / "idx.db"
    assert record_hits(bad, [1], ts=NOW) == 0


def test_stale_report_filters(tmp_path):
    """报表口径：老记忆无命中 → 入选；老记忆近期命中 / 年轻记忆 / 消息层 → 不选。"""
    p, conn = _mk_index(tmp_path)
    with conn:
        _insert_unit(conn, 1, role="distilled", src_id="dst_a",
                     text="从未被召回的老蒸馏记忆", t=OLD)
        _insert_unit(conn, 2, role="distilled", src_id="dst_b",
                     text="最近被召回过的老蒸馏记忆", t=OLD)
        _insert_unit(conn, 3, source="memory", role="user", src_id="mcp_c",
                     text="年轻直写记忆（不满窗口）", t=NOW - 5 * 86400)
        _insert_unit(conn, 4, role="assistant", src_id="msg:9",
                     text="老对话消息（不是记忆，不参与报表）", t=OLD)
    conn.close()
    record_hits(p, [2], ts=NOW - 1)           # 2 号最近命中过 → 不算 stale

    rows = stale_memories(p, days=90)
    ids = [r["id"] for r in rows]
    assert ids == [1], "只有「老且零命中」的蒸馏记忆入选"
    assert rows[0]["src_id"] == "dst_a"
    assert rows[0]["hit_count"] == 0
    assert "老蒸馏记忆" in rows[0]["text"]

    # 窗口缩短后 2 号也不满足「零命中」窗口？——2 号命中就在刚才，仍排除；
    # 反证 days 语义：days=1 时「创建满 1 天」的老记忆都候选，但 2 号最近
    # 命中过仍被排除，1 号与 4 号之外…… 3 号（5 天前创建）也进入候选。
    rows1 = stale_memories(p, days=1)
    assert {r["id"] for r in rows1} == {1, 3}  # 4 号是消息层，永远不进


def test_stale_report_with_unit_values(tmp_path):
    """unit_values 存在时带出价值列（清理决策要看得见 value/priority）。"""
    p, conn = _mk_index(tmp_path)
    with conn:
        _insert_unit(conn, 7, role="distilled", src_id="dst_v",
                     text="有价值列的老记忆", t=OLD)
        conn.execute(
            "CREATE TABLE unit_values(unit_id INTEGER PRIMARY KEY, value REAL,"
            " r_human REAL, priority REAL, updated_at INTEGER, manual_value REAL)")
        conn.execute(
            "INSERT INTO unit_values(unit_id, value, priority, manual_value)"
            " VALUES(7, 0.3, 0.3, NULL)")
    conn.close()
    rows = stale_memories(p)
    assert rows and rows[0]["value"] == 0.3 and rows[0]["priority"] == 0.3


def test_last_hit_times_readonly_and_missing(tmp_path):
    """锚点查询：库缺失返回空（冷启动回落创建时间）、只读不写。"""
    p, conn = _mk_index(tmp_path)
    conn.close()
    assert last_hit_times(p, [1, 2]) == {}          # 命中库尚不存在
    record_hits(p, [1, 99], ts=NOW)
    got = last_hit_times(p, [1, 2])
    assert got == {1: NOW}                         # 只有记录过的命中才会出现
    assert last_hit_times(p, []) == {}


def test_stale_report_freshness_column(tmp_path):
    """报表带 freshness 与 stale_score，并按 value×freshness 升序。

    注意报表筛的是「最近 N 天零命中」，所以真正体现续命锚点的场景是
    **很久以前命中过一次**（落在窗口外、但比创建时间新）。
    """
    p, conn = _mk_index(tmp_path)
    with conn:
        _insert_unit(conn, 1, role="distilled", src_id="dst_never",
                     text="老且从不被用", t=NOW - 400 * 86400)
        _insert_unit(conn, 2, role="distilled", src_id="dst_oldhit",
                     text="老但在窗口外命中过", t=NOW - 400 * 86400)
    conn.close()
    # 2 号在 200 天前命中过：已超出 90 天零命中窗口（仍在清单里），锚点更新
    record_hits(p, [2], ts=NOW - 200 * 86400)
    rows = stale_memories(p, days=90, limit=50)
    by_id = {r["id"]: r for r in rows}
    assert set(by_id) == {1, 2}
    assert by_id[2]["freshness"] > by_id[1]["freshness"], \
        "窗口外命中过的比从未命中的新鲜（锚点前移）"
    assert rows[0]["id"] == 1, "更低 stale_score 的排最前"
    assert {"freshness", "stale_score"} <= set(rows[0])


def test_search_anchor_revives_hit_memory(project_settings, embedder, tmp_path):
    """端到端（M1）：老记忆若最近被命中过，衰减锚点被刷新 → boost 更高。

    注意用**独立子目录**：`hits_db_path` 只替换文件名，同目录下的多个索引库
    会共用同一个 recall_hits.db（生产中索引库固定是 session_rag.db，不冲突）。
    """
    import dataclasses

    from agentmemhub.rag.search import _decay_anchor, _recall_anchors

    active = project_settings.active_spec
    sub = tmp_path / "anchor_case"
    sub.mkdir()
    st = dataclasses.replace(project_settings, index_db=sub / "idx_anchor.db")
    text = "续命锚点探针：老记忆被召回后衰减锚点应刷新"
    conn = open_index(st.index_db)
    try:
        ensure_vec_table(conn, active)
        with conn:
            cur = conn.execute(
                "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
                " src_id, time, title, text, chars)"
                " VALUES('memory','conv',1,'user','tk','mcp_anchor',"
                f"{OLD},'探针',?,?)", (text, len(text)))
        uid = cur.lastrowid
    finally:
        conn.close()

    # 未命中：锚点回落创建时间
    assert _recall_anchors(st.index_db, [uid]) == {}
    assert _decay_anchor(OLD, None) == OLD
    # 命中后：锚点前移到最近命中时刻（续命）
    record_hits(st.index_db, [uid], ts=NOW - 60)
    anchors = _recall_anchors(st.index_db, [uid])
    assert _decay_anchor(OLD, anchors.get(uid)) == NOW - 60


def test_search_不再自动记录命中(project_settings, embedder, tmp_path):
    """埋点**不在** `hybrid_search` 层（2026-12-08 移走）。

    本函数返回的是**终审之前**的中间结果：上层还要做双投影去重与
    `safe_cutoff_hits` 截断。在这里记账会让"被切掉、用户从没看到"的条目
    也 hit_count+1、last_hit_at 刷新 —— 进而污染 `never_hit` 分层与衰减
    续命锚点；`eval` / `bench` 直接调本函数时也会被计入。

    真正的埋点在 `rag_bridge.search` 的 curate 之后（见
    `tests/test_rag_bridge.py::test_检索记录的是终审之后的命中`）。
    这条测试守的是"别再把埋点加回引擎层"。
    """
    import dataclasses

    from agentmemhub.rag.search import hybrid_search

    active = project_settings.active_spec
    sub = tmp_path / "hook_case"
    sub.mkdir()
    st = dataclasses.replace(project_settings, index_db=sub / "idx_hook.db")
    text = "命中统计探针：这条记忆被检索后必须在独立命中库出现"
    conn = open_index(st.index_db)
    try:
        ensure_vec_table(conn, active)
        with conn:
            cur = conn.execute(
                "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
                " src_id, time, title, text, chars)"
                " VALUES('memory','conv',1,'user','tk','mcp_probe',"
                f"{OLD},'探针',?,?)", (text, len(text)))
            v = embedder.encode_passages([text])[0]
            conn.execute(
                f"INSERT INTO {active.vec_table}(rowid, embedding) VALUES(?,?)",
                (cur.lastrowid, bytes(v)))
        uid = cur.lastrowid
    finally:
        conn.close()

    hits = hybrid_search(st, "命中统计探针", mode="vector", k=3,
                         embedder=embedder)
    assert any(h.unit_id == uid for h in hits)
    # 引擎层不该自己记账：命中库要么不存在，要么没有这条记录
    hp = hits_db_path(st.index_db)
    if hp.exists():
        db = sqlite3.connect(hp)
        try:
            row = db.execute(
                "SELECT hit_count FROM unit_recall_stats WHERE unit_id=?",
                (uid,)).fetchone()
        finally:
            db.close()
        assert not row, "hybrid_search 不该写命中库（埋点已上移到 rag_bridge）"
