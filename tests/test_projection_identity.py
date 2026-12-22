# -*- coding: utf-8 -*-
"""双投影身份回归：空白/脱敏导致 src hash 分叉时，四类生命周期仍双退。"""
from __future__ import annotations

import dataclasses
import sqlite3
import time

import pytest

from agentmemhub import lifecycle, rag_bridge
from agentmemhub.memory_identity import canonical_hash
from agentmemhub.rag.config import load_settings


@pytest.fixture()
def env(tmp_path, monkeypatch):
    base = load_settings()
    st = dataclasses.replace(
        base, index_db=tmp_path / "rag.db", source_db=tmp_path / "src.db",
        log_dir=tmp_path / "logs")
    rag_bridge.configure(st)
    yield st
    rag_bridge.reset_settings()


CONTENTS = [
    "第一条结论写在多行里\n\n第二行    还有    连续空格",
    "请联系 alice@example.com 处理这条已经脱敏的长期结论",
]


def _make_pair(st, content, *, ttl_days=0, tag="probe"):
    from agentmemhub import distill
    from agentmemhub.rag.ingest import open_index
    db = str(st.index_db)
    conn = open_index(db)
    try:
        assert distill.save_direct_memory(
            conn, content=content, source="mcp", ttl_days=ttl_days,
            created_at=(int(time.time()) if ttl_days else 1000),
            slice_key=f"mcp:{tag}") == "inserted"
        pending = distill._pending_projection(conn)
        distill.project_memories(conn, st, pending)
    finally:
        conn.close()
    # 直写侧带（原始文本，可能空白/敏感词与账本不同）
    r = rag_bridge.save_memory_trace(content, tid=f"mcp_{tag}", ts=1000)
    assert r["imported"] == 1
    conn = open_index(db)
    try:
        h = conn.execute("SELECT content_hash FROM distilled_memories"
                         " WHERE content_hash=?", (canonical_hash(content),)).fetchone()[0]
        rows = conn.execute(
            "SELECT id, src_id, memory_hash FROM units"
            " WHERE memory_hash=?", (h,)).fetchall()
        assert h == canonical_hash(content)
        assert len(rows) == 2
        assert all(r[2] == h for r in rows)
        assert {r[1].split("_")[0] for r in rows} == {"dst", "mcp"}
        return db, h, [(int(r[0]), r[1]) for r in rows]
    finally:
        conn.close()


@pytest.mark.parametrize("content", CONTENTS)
def test_archive与restore同时命中双投影(env, content):
    db, h, rows = _make_pair(env, content)
    mcp_id = next(i for i, s in rows if s.startswith("mcp_"))
    r = lifecycle.archive_units(db, [mcp_id])
    assert r["errors"] == [] and r["changed"]
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM unit_values v JOIN units u ON u.id=v.unit_id"
            " WHERE u.memory_hash=? AND v.manual_value=0", (h,)).fetchone()[0] == 2
        assert conn.execute(
            "SELECT wiki_ignore_at FROM distilled_memories WHERE content_hash=?",
            (h,)).fetchone()[0] is not None
    finally:
        conn.close()
    rr = lifecycle.restore_units(db, [mcp_id])
    assert rr["errors"] == []
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM unit_values v JOIN units u ON u.id=v.unit_id"
            " WHERE u.memory_hash=? AND v.manual_value IS NULL", (h,)).fetchone()[0] == 2
        assert conn.execute(
            "SELECT wiki_ignore_at FROM distilled_memories WHERE content_hash=?",
            (h,)).fetchone()[0] is None
    finally:
        conn.close()


@pytest.mark.parametrize("content", CONTENTS)
def test_expire同时清双投影及价值孤儿(env, content):
    from agentmemhub import distill
    from agentmemhub.rag.ingest import open_index

    db, h, _rows = _make_pair(env, content, ttl_days=1)
    conn = open_index(db)
    try:
        r = distill.expire_units(conn, now=int(time.time()) + 2 * 86400)
        assert r["expired"] == 1 and r["removed"] == 2
        assert conn.execute("SELECT COUNT(*) FROM units WHERE memory_hash=?", (h,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM unit_values").fetchone()[0] == 0
        # 账本仍在，且保存了到期前的价值快照
        row = conn.execute("SELECT saved_value FROM distilled_memories WHERE content_hash=?",
                           (h,)).fetchone()
        assert row and row[0] is not None
    finally:
        conn.close()


def test_删除过期投影不破坏剩余记忆的向量ANN(env):
    """R1：只能 DELETE vec0 虚表，不能误删 vec0 的 info/chunks 影子表。"""
    from agentmemhub import distill
    from agentmemhub.rag.ingest import open_index

    db, h1, _ = _make_pair(env, CONTENTS[0], ttl_days=1, tag="old")
    _, h2, rows2 = _make_pair(env, CONTENTS[1], ttl_days=0, tag="keep")
    keep_id = next(i for i, s in rows2 if s.startswith("mcp_"))
    conn = open_index(db)
    try:
        r = distill.expire_units(conn, now=int(time.time()) + 2 * 86400)
        assert r["expired"] == 1 and r["removed"] == 2
        vt = env.active_spec.vec_table
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name=? AND sql LIKE '%USING vec0%'",
            (vt,)).fetchone()[0] == 1
        vec = conn.execute(f"SELECT embedding FROM {vt} WHERE rowid=?", (keep_id,)).fetchone()
        assert vec is not None
        hits = [int(x[0]) for x in conn.execute(
            f"SELECT rowid FROM {vt} WHERE embedding MATCH ? AND k=8", (vec[0],))]
        assert keep_id in hits, "删除另一条投影后，剩余记忆的 ANN 仍必须可命中"
    finally:
        conn.close()


def test_save非法type或ttl先校验_一行不写(env):
    from agentmemhub import mcp_server
    from agentmemhub.rag.ingest import open_index

    msg = "这是一条用于验证非法参数绝不会留下半条记忆的足够长内容"
    for bad in ({"type": "bogus"}, {"ttl_days": 99999}):
        with pytest.raises(mcp_server._ToolError, match="非法|越界"):
            mcp_server._save({"content": msg, **bad})
    conn = open_index(env.index_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            " AND name='distilled_memories' AND sql LIKE '%CREATE TABLE%'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_save账本失败不再返回成功_并补偿新投影(env, monkeypatch):
    from agentmemhub import distill, mcp_server
    from agentmemhub.rag.ingest import open_index

    def boom(*a, **k):
        raise RuntimeError("模拟账本写入失败")

    monkeypatch.setattr(distill, "save_direct_memory", boom)
    monkeypatch.setattr(mcp_server, "_wiki_trigger_probe",
                        lambda: (_ for _ in ()).throw(AssertionError("失败不得触发 wiki")))
    with pytest.raises(mcp_server._ToolError, match="未完成"):
        mcp_server._save({"content": "这是一条用于注入账本写入失败并确认返回失败的足够长内容"})
    conn = open_index(env.index_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            " AND name='distilled_memories'").fetchone()[0] == 0
    finally:
        conn.close()


def test_重复写入保留imported0而不是谎报新写入(env, monkeypatch):
    from agentmemhub import mcp_server
    from agentmemhub.rag.ingest import open_index

    monkeypatch.setattr(mcp_server, "_wiki_trigger_probe", lambda: None)
    msg = "这是一条第一次写入成功、第二次必须报告重复的足够长记忆内容"
    first = mcp_server._save({"content": msg})
    assert "imported=1" in first
    with pytest.raises(mcp_server._ToolError, match="imported=0"):
        mcp_server._save({"content": msg})
    conn = open_index(env.index_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM units WHERE source='memory'").fetchone()[0] == 1
    finally:
        conn.close()


def test_重复提交携带supersedes时错误里说明已归档旧方(env, monkeypatch):
    """M1：取代已实际执行时，重复写入的错误也必须带回执行结果。

    不能因为新内容没有再次写入，就让调用方以为旧记忆也没归档而重复提交；
    错误文案之外，程序化调用方仍可通过 `code` 识别这是可预期的重复写入。
    """
    from agentmemhub import mcp_server
    from agentmemhub.rag.ingest import open_index

    monkeypatch.setattr(mcp_server, "_wiki_trigger_probe", lambda: None)
    old_msg = "旧方案：发布前停掉全部写入进程，再手工复制索引库文件作为备份。"
    new_msg = "新实验结论：深色模式能降低夜间眩光，默认字号可以调大一档。"
    assert "imported=1" in mcp_server._save({"content": old_msg})
    assert "imported=1" in mcp_server._save({"content": new_msg})
    conn = open_index(env.index_db)
    try:
        old_mid = int(conn.execute(
            "SELECT id FROM distilled_memories WHERE content_hash=?",
            (canonical_hash(old_msg),)).fetchone()[0])
    finally:
        conn.close()

    with pytest.raises(mcp_server._ToolError) as exc_info:
        mcp_server._save({"content": new_msg, "supersedes": old_mid})

    text = str(exc_info.value)
    assert "imported=0" in text, "重复写入仍须保留 imported=0 的已声明语义"
    assert f"已归档被取代的记忆 #{old_mid}" in text, "已执行的取代不能从错误响应里丢失"
    assert exc_info.value.code == mcp_server.ERR_DUPLICATE_CONTENT
    conn = open_index(env.index_db)
    try:
        assert conn.execute(
            "SELECT wiki_ignore_at FROM distilled_memories WHERE id=?",
            (old_mid,)).fetchone()[0] is not None, "旧方必须真的归档，不能只改提示文案"
        assert conn.execute(
            "SELECT COUNT(*) FROM units u JOIN unit_values v ON v.unit_id=u.id"
            " WHERE u.memory_hash=? AND v.manual_value=0",
            (canonical_hash(old_msg),)).fetchone()[0] >= 1
    finally:
        conn.close()

    # 调用方收到 imported=0 后重试同一请求：冲突已处置过，不能反过来说“待人工处理”。
    with pytest.raises(mcp_server._ToolError) as again:
        mcp_server._save({"content": new_msg, "supersedes": old_mid})
    again_text = str(again.value)
    assert f"被取代的记忆 #{old_mid} 此前已归档" in again_text
    assert "待人工处理" not in again_text, "已经归档的旧方不是等人处理"
    assert again.value.code == mcp_server.ERR_DUPLICATE_CONTENT
    conn = open_index(env.index_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_conflicts WHERE status='superseded'"
        ).fetchone()[0] == 1, "重试不能重复创建冲突或改变已归档状态"
    finally:
        conn.close()


def test_trace已存在但账本缺失时重试能修复而不是报重试错(env, monkeypatch):
    from agentmemhub import mcp_server
    from agentmemhub.memory_identity import canonical_hash
    from agentmemhub.rag.ingest import open_index

    monkeypatch.setattr(mcp_server, "_wiki_trigger_probe", lambda: None)
    msg = "这是一条召回投影已写入但账本行缺失、再次保存应能修复的足够长内容"
    assert "imported=1" in mcp_server._save({"content": msg})
    conn = open_index(env.index_db)
    try:
        h = canonical_hash(msg)
        conn.execute("DELETE FROM distilled_memories WHERE content_hash=?", (h,))
        conn.commit()
    finally:
        conn.close()
    # legacy_id 重复不再提前当临时失败；账本由本次重新插入，应如实成功。
    out = mcp_server._save({"content": msg})
    assert "imported=1" in out, out
    conn = open_index(env.index_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM distilled_memories WHERE content_hash=?", (h,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM units WHERE source='memory'").fetchone()[0] == 1
    finally:
        conn.close()
