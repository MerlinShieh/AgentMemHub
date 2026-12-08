"""manifest 写入的三条路径不能"谎报已编译"（2026-12-08 审计修复的守卫）。

背景：`build_manifest` 的语义是「**实际编译成了什么**」，不是「库里现在有什么」。
写成全库快照时，没编成的输入会被记进新基线 → 下一次 `align` 认为它已编译过，
这批脏数据**永久不再重编**。审计发现三个入口违反这条：

1. `scripts/wiki_compile.py::compile_all()` 补跑仍失败时
2. `scripts/wiki_aggregate.py::run()` 覆盖率闸中止后
3. `agentmemhub/wiki_pending.py::_hard_drop()` 硬删一条时

前两条只能静态守卫（要真跑 LLM/编译），第 3 条是日常操作，做完整的行为测试。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


# ── 行为测试：硬删只摘掉被删的 id ────────────────────────────────────────

def _mk_index(tmp_path, hashes: dict[int, str]):
    """最小索引库：distilled_memories 三行（id → content_hash）。"""
    import sqlite3
    from agentmemhub.distill import ensure_distill_schema
    from agentmemhub.rag.ingest import open_index

    db = tmp_path / "idx.db"
    conn = open_index(db)
    ensure_distill_schema(conn)
    for mid, h in hashes.items():
        conn.execute(
            "INSERT INTO distilled_memories(id, source, conversation_id, type,"
            " content, confidence, status, content_hash, prompt_ver, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (mid, "zcode", "c1", "fact", "内容 %d" % mid, "high", "new",
             h, "v1", 1000 + mid))
    conn.commit()
    conn.close()
    return db


def test_硬删只摘掉被删id_其余仍判成待更新(tmp_path):
    """删 1 时，2/3 必须继续被判成 changed —— 否则它们永远不再重编。

    全库快照的写法会用库里的**新** hash 覆盖基线，于是 2/3 变成"已编译"。
    """
    from agentmemhub import wiki_manifest as wm
    from agentmemhub import wiki_pending

    db = _mk_index(tmp_path, {1: "h1new", 2: "h2new", 3: "h3new"})
    l1 = tmp_path / "out_l1"
    l1.mkdir()
    # 基线里记的是**旧** hash：2/3 因此是 changed，1 是 added
    mf = {
        "version": 1, "stage": "l1", "generated_at": "2026-01-01T00:00:00",
        "src_db": str(db), "n_inputs": 3,
        "inputs": {"1": "h1old", "2": "h2old", "3": "h3old"},
        "sessions": {"zcode/c1": [1, 2, 3]},
    }
    wm.write_manifest(wm.manifest_path(l1, "l1"), mf)

    r = wiki_pending._hard_drop([1], str(db), str(l1))
    assert r["dropped"] == 1

    after = wm.load_manifest(wm.manifest_path(l1, "l1"))
    assert set(after["inputs"]) == {"2", "3"}, "只该摘掉被删的 1"
    assert after["sessions"]["zcode/c1"] == [2, 3], "sessions 也要同步摘"

    d = wm.diff_manifest(after, str(db))
    assert set(d["changed"]) == {2, 3}, \
        "2/3 仍是 changed —— 写成全库快照时这里会变成空集（永久掩盖）"


def test_硬删第二个id_第一个仍保持待更新(tmp_path):
    """反向验证：不是"删了一次就整体重做快照"。"""
    from agentmemhub import wiki_manifest as wm
    from agentmemhub import wiki_pending

    db = _mk_index(tmp_path, {1: "h1new", 2: "h2new", 3: "h3new"})
    l1 = tmp_path / "out_l1"
    l1.mkdir()
    wm.write_manifest(wm.manifest_path(l1, "l1"), {
        "version": 1, "stage": "l1", "generated_at": "2026-01-01T00:00:00",
        "src_db": str(db), "n_inputs": 3,
        "inputs": {"1": "h1old", "2": "h2old", "3": "h3old"},
        "sessions": {"zcode/c1": [1, 2, 3]},
    })
    wiki_pending._hard_drop([1], str(db), str(l1))
    wiki_pending._hard_drop([2], str(db), str(l1))

    after = wm.load_manifest(wm.manifest_path(l1, "l1"))
    assert set(after["inputs"]) == {"3"}
    d = wm.diff_manifest(after, str(db))
    assert set(d["changed"]) == {3}


# ── 静态守卫：另两条路径必须保留剔除 / 早退 ─────────────────────────────

def test_compile_all_写清单必须带剔除():
    """`compile_all()` 的收尾不能是 `build_manifest("l1", db)` 裸调用。

    它同时是 `wiki.update()` 的 L1 阶段与独立 CLI（`--all` / `--retry-failed`）
    的入口；补跑仍失败的会话必须走 `drop_sessions` / `drop_ids`。
    """
    src = (ROOT / "scripts" / "wiki_compile.py").read_text(encoding="utf-8")
    at = src.find("def compile_all(")
    assert at >= 0
    tail = src[at:]
    assert 'build_manifest("l1", db)' not in tail, \
        "compile_all 收尾不能裸写全库快照"
    assert "drop_sessions=bad_sessions" in tail, "必须传 drop_sessions"
    assert "drop_ids=failed_ids" in tail, "必须传 drop_ids"


def test_l2_中止后不写基线():
    """覆盖率闸中止时 `run()` 必须在写 manifest **之前** return。"""
    src = (ROOT / "scripts" / "wiki_aggregate.py").read_text(encoding="utf-8")
    abort_at = src.find('if status.get("aborted"):')
    write_at = src.find('wm.write_manifest(wm.manifest_path(out, "l2")')
    assert abort_at >= 0, "找不到中止早退分支"
    assert write_at > abort_at, "中止分支必须在写 L2 基线之前"
