# -*- coding: utf-8 -*-
"""一条蒸馏内容的规范正文、稳定身份，以及投影的统一清理。

`units.src_id` 里既有协议锚（`mcp_<原文 hash>`，MCP 幂等靠它），也有蒸馏
投影锚（`dst_<规范 hash>`）。两者前缀不同、原文与脱敏后的文本又可能不同，
不能拿 `src_id` 猜“另一侧是哪一行”。生命周期一律用本模块的规范 hash：
账本、两类 memory 投影写同一个值，归档/过期/硬删/恢复按它匹配。
"""
from __future__ import annotations

import hashlib
import sqlite3
import time


def canonical_text(text: str | None) -> str:
    """与蒸馏账本同口径：压空白 → 脱敏。"""
    from agentmemhub import sanitize
    norm = " ".join((text or "").split())
    cleaned, _findings = sanitize.redact(norm)
    return cleaned


def canonical_hash(text: str | None) -> str:
    """规范正文的 16 位指纹（与账本 `content_hash` 同源）。"""
    norm = "\n".join(
        line.strip() for line in canonical_text(text).splitlines() if line.strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def ensure_memory_identity_schema(conn: sqlite3.Connection) -> None:
    """给 units 幂等补稳定身份列。DDL 会隐式提交，调用方须放在事务之前。"""
    has_units = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='units'"
    ).fetchone()
    if not has_units:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
    changed = False
    if "memory_hash" not in cols:
        conn.execute("ALTER TABLE units ADD COLUMN memory_hash TEXT")
        changed = True
    has_idx = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index'"
        " AND name='idx_units_memory_hash'").fetchone()
    if not has_idx:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_units_memory_hash"
            " ON units(memory_hash) WHERE memory_hash IS NOT NULL")
        changed = True
    if changed:
        conn.commit()
    backfill_memory_hashes(conn)


def backfill_memory_hashes(conn: sqlite3.Connection) -> int:
    """回填存量 memory 投影；幂等，无法确认归属的仍按可计算/可映射结果处理。

    `dst_` 直接取账本同源的 hash；`mcp_` 优先用 `slice_key='mcp:<锚>'` 找到
    它对应的账本，再退到“原文规范 hash 命中账本”，最后才用重算结果（只进
    召回面的手动记忆也有稳定身份，只是没有账本行可联动）。
    """
    has_units = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='units'"
    ).fetchone()
    if not has_units:
        return 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
    if "memory_hash" not in cols:
        return 0
    # 绝大多数连接上没有任何空值。先走一个 LIMIT 1 的快速存在性检查，
    # 别为一无所获还去读整张蒸馏账本构造映射。
    if not conn.execute(
            "SELECT 1 FROM units WHERE memory_hash IS NULL"
            " AND (role='distilled' OR source='memory') LIMIT 1").fetchone():
        return 0
    has_dm = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table'"
        " AND name='distilled_memories'").fetchone() is not None
    by_slice: dict[str, str] = {}
    ledger_hashes: set[str] = set()
    if has_dm:
        dm_cols = {r[1] for r in conn.execute("PRAGMA table_info(distilled_memories)")}
        if "slice_key" in dm_cols:
            for sk, ch in conn.execute(
                    "SELECT slice_key, content_hash FROM distilled_memories"
                    " WHERE slice_key LIKE 'mcp:%' AND content_hash IS NOT NULL"):
                by_slice[str(sk)] = str(ch)
        ledger_hashes = {str(r[0]) for r in conn.execute(
            "SELECT DISTINCT content_hash FROM distilled_memories"
            " WHERE content_hash IS NOT NULL")}
    rows = conn.execute(
        "SELECT id, src_id, text FROM units"
        " WHERE memory_hash IS NULL AND (role='distilled' OR source='memory')"
    ).fetchall()
    n = 0
    for uid, src, text in rows:
        s = str(src or "")
        h = ""
        if s.startswith("dst_"):
            h = s[4:]
        elif s.startswith("mcp_"):
            raw = s[4:]
            h = (raw if raw in ledger_hashes else "") or by_slice.get("mcp:" + raw, "")
            if not h:
                h = canonical_hash(text)
        else:
            h = canonical_hash(text)
        if h:
            conn.execute("UPDATE units SET memory_hash=? WHERE id=?", (h, int(uid)))
            n += 1
    if n:
        conn.commit()
    return n


def drop_memory_units(conn: sqlite3.Connection, memory_hash: str,
                      *, clean: bool = True) -> int:
    """删掉某内容 hash 的全部召回投影（含向量）；可一并清价值/反馈/冲突。

    返回删除的 unit 数。`clean` 用于 TTL 硬退场；归档只锁价值，不调用这里。
    """
    if not memory_hash:
        return 0
    has_units = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='units'"
    ).fetchone()
    if not has_units:
        return 0
    ids = [int(r[0]) for r in conn.execute(
        "SELECT id FROM units WHERE memory_hash=?", (memory_hash,))]
    if not ids:
        return 0
    # 只选 vec0 虚表本身。vec0 的影子表（vec_x_info / chunks / rowids /
    # vector_chunks00）名字也以 vec_ 开头；对它们 DELETE 不会抛错，却会在
    # 不知不觉中毁掉整张向量表的 ANN 索引。
    vec_tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master"
        " WHERE type='table' AND sql LIKE '%USING vec0%'")]
    q = ",".join("?" * len(ids))
    if clean:
        has_uv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unit_values'"
        ).fetchone()
        if has_uv:
            conn.execute(f"DELETE FROM unit_values WHERE unit_id IN ({q})", ids)
        has_fb = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unit_feedback'"
        ).fetchone()
        if has_fb:
            conn.execute(f"DELETE FROM unit_feedback WHERE unit_id IN ({q})", ids)
        has_mc = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='memory_conflicts'").fetchone()
        if has_mc:
            conn.execute(
                f"UPDATE memory_conflicts SET status='invalidated', resolved_at=?,"
                f" resolved_by='expire' WHERE status='open'"
                f" AND (unit_new IN ({q}) OR unit_old IN ({q}))",
                [int(time.time())] + ids + ids)
    for vt in vec_tables:
        try:
            conn.execute(f"DELETE FROM {vt} WHERE rowid IN ({q})", ids)
        except sqlite3.Error:
            continue
    conn.execute(f"DELETE FROM units WHERE id IN ({q})", ids)
    return len(ids)
