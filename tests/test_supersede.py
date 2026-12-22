"""`memory_save` 的 `supersedes`：Agent **主动声明**「这条取代旧的那条」。

与 `conflicts.scan()` 的分工是这个模块的核心：那条路由**系统**用规则 + 向量
去猜、猜完等人工处置；这条路由 **Agent 明说**——它刚写下新结论，知道旧的过时了，
所以不需要人工介入。但两者**共用同一张 `memory_conflicts` 表**（status 落
`superseded`），面板的生命周期视图、`conflicts stats`、L2 标注解析看的都是它。

三条不可退让的性质：
  · 归档沿用 `archive_unit()` 的**双层退场**（召回 `manual_value=0` + wiki
    `wiki_ignore_at`），且双投影一起退，均可逆；
  · 旧方若已被手动加权（用户意志），**拒绝**自动归档，冲突留 `open`；
  · 重复声明不报错、不重复归档（幂等）。
"""
import time

import pytest

from agentmemhub import conflicts
from agentmemhub.distill import ensure_distill_schema
from agentmemhub.rag.ingest import open_index
from agentmemhub.rag.memstore import ensure_memstore_schema

DAY = 86400


def _mk_db(tmp_path):
    conn = open_index(tmp_path / "idx_supersede.db")
    ensure_memstore_schema(conn)
    ensure_distill_schema(conn)
    conflicts.ensure_conflicts_schema(conn)
    conn.commit()
    return conn


def _two(conn, *, manual_old=None):
    """两条**不同内容**的记忆（各带蒸馏行）。返回 {old/new: unit_id}。"""
    ts = int(time.time()) - 100 * DAY
    out = {}
    for name, h, text in (("old", "beef01", "旧结论：缓存用 Redis"),
                          ("new", "beef02", "新结论：缓存用本地 LRU")):
        cur = conn.execute(
            "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
            " src_id, time, title, text, chars)"
            " VALUES('zcode','conv',?,'distilled','tk',?,?,'标题',?,?)",
            (abs(hash(h)) % 100000, f"mcp_{h}", ts, text, len(text)))
        out[name] = cur.lastrowid
        conn.execute(
            "INSERT INTO distilled_memories(source, conversation_id, type,"
            " content, confidence, status, content_hash, prompt_ver, created_at)"
            " VALUES('zcode','conv','fact',?,'high','new',?,'v1',?)",
            (text, h, ts))
    if manual_old is not None:
        conn.execute(
            "INSERT OR REPLACE INTO unit_values(unit_id, value, r_human,"
            " priority, updated_at, manual_value) VALUES(?,?,0,0,?,?)",
            (out["old"], 0.3, ts, manual_old))
    conn.commit()
    return out


def test_声明取代会归档旧方并留痕(tmp_path):
    conn = _mk_db(tmp_path)
    try:
        ids = _two(conn)
        out = conflicts.declare_supersede(
            conn, unit_new=ids["new"], unit_old=ids["old"], reason="测试")

        assert out["changed"] is True
        assert out["status"] == "superseded"
        assert ids["old"] in out["archived_units"]

        locked = conn.execute(
            "SELECT manual_value FROM unit_values WHERE unit_id=?",
            (ids["old"],)).fetchone()[0]
        assert locked == 0, "召回层必须锁 0，否则归档了还照样被召回"
        tagged = conn.execute(
            "SELECT wiki_ignore_at FROM distilled_memories"
            " WHERE content_hash='beef01'").fetchone()[0]
        assert tagged, "wiki 层必须同时退场，否则页面还在教旧结论"

        row = conn.execute(
            "SELECT kind, status, rule_hit FROM memory_conflicts").fetchone()
        assert row[0] == "agent_declared"
        assert row[1] == "superseded"
        assert "supersedes" in row[2]
    finally:
        conn.close()


def test_拒绝自己取代自己(tmp_path):
    conn = _mk_db(tmp_path)
    try:
        ids = _two(conn)
        with pytest.raises(ValueError):
            conflicts.declare_supersede(
                conn, unit_new=ids["new"], unit_old=ids["new"])
    finally:
        conn.close()


def test_拒绝把同内容双投影当成取代(tmp_path):
    """`dst_h` 与 `mcp_h` 是同一内容的两个投影，不是两条记忆 —— 归档一条等于归档两条。"""
    conn = _mk_db(tmp_path)
    try:
        ts = int(time.time()) - 100 * DAY
        uid = {}
        for prefix in ("dst", "mcp"):
            cur = conn.execute(
                "INSERT INTO units(source, conversation_id, seq, role, turn_key,"
                " src_id, time, title, text, chars)"
                " VALUES('zcode','conv',?,'distilled','tk',?,?,'标题','同一内容',4)",
                (abs(hash(prefix)) % 100000, f"{prefix}_cafe01", ts))
            uid[prefix] = cur.lastrowid
        conn.commit()

        with pytest.raises(ValueError):
            conflicts.declare_supersede(
                conn, unit_new=uid["mcp"], unit_old=uid["dst"])
        assert not conn.execute("SELECT 1 FROM memory_conflicts").fetchone()
    finally:
        conn.close()


def test_旧方已手动加权时拒绝归档(tmp_path):
    """⭐ 加权是用户意志：系统可以建议，不能替用户抹掉这条记忆。"""
    conn = _mk_db(tmp_path)
    try:
        ids = _two(conn, manual_old=0.8)
        out = conflicts.declare_supersede(
            conn, unit_new=ids["new"], unit_old=ids["old"], reason="测试")

        assert out["changed"] is False
        assert out["status"] == "open"
        assert "手动加权" in (out["note"] or "")
        still = conn.execute(
            "SELECT manual_value FROM unit_values WHERE unit_id=?",
            (ids["old"],)).fetchone()[0]
        assert still == 0.8
        assert conn.execute(
            "SELECT status FROM memory_conflicts").fetchone()[0] == "open"
    finally:
        conn.close()


def test_重复声明是幂等的(tmp_path):
    conn = _mk_db(tmp_path)
    try:
        ids = _two(conn)
        first = conflicts.declare_supersede(
            conn, unit_new=ids["new"], unit_old=ids["old"])
        second = conflicts.declare_supersede(
            conn, unit_new=ids["new"], unit_old=ids["old"])

        assert first["changed"] is True
        assert second["changed"] is False
        assert "已处置过" in (second["note"] or "")
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_conflicts").fetchone()[0] == 1
    finally:
        conn.close()


def test_memory_unit_id_能按记忆id找回召回投影(tmp_path):
    """Agent 只拿得到 `distilled_memories.id`（memory_search 的 id），要能翻译成 unit。"""
    conn = _mk_db(tmp_path)
    try:
        ids = _two(conn)
        mid = conn.execute(
            "SELECT id FROM distilled_memories WHERE content_hash='beef01'"
        ).fetchone()[0]
        assert conflicts.memory_unit_id(conn, mid) == ids["old"]
        assert conflicts.memory_unit_id(conn, 987654) is None
    finally:
        conn.close()
