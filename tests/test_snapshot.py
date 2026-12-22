# -*- coding: utf-8 -*-
"""快照与回滚测试：create/list/restore 闭环 + 保留策略。

关键验证：
  · 备份随 data_dir 沙箱自动隔离（绝不写真实 backups/）
  · 索引库整库备份（含蒸馏表数据）
  · restore 能把"被改坏的数据"恢复为快照时状态——这正是它存在的意义
  · restore 前自动做保护快照（防误恢复不可逆）
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from agentmemhub import snapshot


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """沙箱：备份目录 + 索引库 + wiki 产物目录全部指向临时路径。"""
    data = tmp_path / "data"
    monkeypatch.setattr(snapshot, "backups_dir", lambda: data / "backups")
    idx = tmp_path / "session_rag.db"
    monkeypatch.setattr(snapshot, "_index_db", lambda: idx)
    l1 = tmp_path / "out_l1"
    l2 = tmp_path / "out_l2"
    l1.mkdir()
    l2.mkdir()
    monkeypatch.setattr(snapshot, "_wiki_dirs", lambda: (l1, l2))
    # 建最小索引库
    conn = sqlite3.connect(idx)
    conn.execute("CREATE TABLE distilled_memories (id INTEGER PRIMARY KEY,"
                 " content TEXT, content_hash TEXT)")
    conn.execute("INSERT INTO distilled_memories VALUES (1,'原始内容','h1')")
    conn.commit()
    conn.close()
    return tmp_path, idx, l1, l2


def _pin_keep(monkeypatch, n):
    """把生效的保留份数钉死为 n —— 配置层 `snapshot.keep` 的替身。

    保留份数现在来自配置（config().snapshot.keep），不再是模块常量，
    所以测试要替换配置视图而不是 monkeypatch KEEP。
    """
    class _Cfg:
        snapshot = {"keep": n}
    monkeypatch.setattr(snapshot.hub_config, "config", lambda: _Cfg())


def test_create_备份索引库与wiki目录(env, monkeypatch):
    _, idx, l1, l2 = env
    (l1 / "a__s1.md").write_text("页面内容", encoding="utf-8")
    r = snapshot.create(reason="测试")
    assert r["parts"] == ["session_rag.db", "wiki_l1", "wiki_l2"]
    assert r["keep"] == snapshot.keep_count()      # 返回值带上生效的保留上限
    conn = sqlite3.connect(r["path"] + "/session_rag.db")
    assert conn.execute("SELECT content FROM distilled_memories").fetchone()[0] == "原始内容"
    conn.close()
    from pathlib import Path as _P
    assert (_P(r["path"]) / "wiki_l1" / "a__s1.md").exists()


def test_restore_把改坏的数据恢复为快照状态(env):
    _, idx, l1, l2 = env
    (l1 / "a__s1.md").write_text("页面内容", encoding="utf-8")
    r = snapshot.create(reason="回滚锚")
    # 模拟"改坏"：内容被覆盖 + wiki 页面被删
    conn = sqlite3.connect(idx)
    conn.execute("UPDATE distilled_memories SET content='被污染的内容'")
    conn.commit()
    conn.close()
    (l1 / "a__s1.md").write_text("被污染的页面", encoding="utf-8")
    # 回滚
    res = snapshot.restore(r["id"])
    assert set(res["restored"]) == {"session_rag.db", "wiki_l1", "wiki_l2"}
    conn = sqlite3.connect(idx)
    assert conn.execute("SELECT content FROM distilled_memories").fetchone()[0] == "原始内容"
    conn.close()
    assert (l1 / "a__s1.md").read_text(encoding="utf-8") == "页面内容"
    # 防误恢复保护快照存在
    assert snapshot.list_snapshots()[0]["reason"].startswith("restore")


def test_保留策略_由配置决定保留份数(env, monkeypatch):
    _pin_keep(monkeypatch, 2)
    assert snapshot.keep_count() == 2
    for i in range(3):
        snapshot.create(reason=f"第{i}份")
    ids = [s["id"] for s in snapshot.list_snapshots()]
    assert len(ids) == 2                      # 只剩最近 2 份
    assert snapshot.list_snapshots()[0]["reason"] == "第2份"


def test_保留策略_调大时全部留存(env, monkeypatch):
    _pin_keep(monkeypatch, 9)
    for i in range(3):
        snapshot.create(reason=f"第{i}份")
    assert len(snapshot.list_snapshots()) == 3
    assert snapshot.keep_count() == 9


@pytest.mark.parametrize("bad", [0, -1, "abc", None, "  "])
def test_保留策略_非法配置回退内置默认(env, monkeypatch, bad):
    """配置写错不能让历史快照被清空——非法值一律回退默认。"""
    _pin_keep(monkeypatch, bad)
    assert snapshot.keep_count() == snapshot.KEEP
    for i in range(snapshot.KEEP + 2):
        snapshot.create(reason=f"第{i}份")
    assert len(snapshot.list_snapshots()) == snapshot.KEEP


def test_保留策略_默认配置为5份(env):
    """内置默认值（用户可见的契约）；本地 yaml 若另配则按配置走。"""
    assert snapshot.KEEP == 5
    assert snapshot.keep_count() >= 1


def test_restore_不存在的快照明确报错(env):
    with pytest.raises(ValueError):
        snapshot.restore("nope_12345678")


def test_恢复最旧快照时不被保护快照挤掉(env, monkeypatch):
    """保护快照会触发 prune，而 prune 按名字删最旧 —— 要恢复的往往正是最旧那份。

    2026-10-26 审计实测：旧实现把正在恢复的快照目录删掉后，每个 part 都找不到、
    循环静默跳过，`restored=[]` 却返回成功，用户以为回滚完成。
    """
    _pin_keep(monkeypatch, 2)
    _, idx, l1, l2 = env
    (l1 / "a__s1.md").write_text("旧内容", encoding="utf-8")
    oldest = snapshot.create(reason="最旧")
    (l1 / "a__s1.md").write_text("新内容", encoding="utf-8")
    snapshot.create(reason="较新")            # 已有 2 份，再建就要挤掉最旧

    res = snapshot.restore(oldest["id"])
    assert res["restored"], "正在恢复的快照被 prune 掉了（restored 为空）"
    assert (l1 / "a__s1.md").read_text(encoding="utf-8") == "旧内容"


def test_恢复使用在线备份_已有连接仍看到一致的恢复结果(env):
    """另一个连接还开着时不能删文件覆盖：走 SQLite backup，它应看到新版。"""
    _, idx, _, _ = env
    r = snapshot.create(reason="在线恢复")
    c = sqlite3.connect(idx, timeout=15)
    try:
        c.execute("SELECT content FROM distilled_memories").fetchone()
        # 用同一个已打开的连接看到旧内容；恢复后这个连接不能读到混合页。
        conn2 = sqlite3.connect(idx)
        conn2.execute("UPDATE distilled_memories SET content='坏值'")
        conn2.commit()
        conn2.close()
        res = snapshot.restore(r["id"], db_only=True)
        assert "session_rag.db" in res["restored"]
        assert c.execute("SELECT content FROM distilled_memories").fetchone()[0] == "原始内容"
    finally:
        c.close()


def test_互斥标志与缺件在动手前被拒(env):
    _, idx, l1, l2 = env
    r = snapshot.create(reason="完整")
    before = snapshot.list_snapshots()
    with pytest.raises(ValueError, match="互斥"):
        snapshot.restore(r["id"], wiki_only=True, db_only=True)
    # 手动删掉备份里的 wiki 部件：整库回滚必须拒绝，且不新建保护快照。
    import shutil
    shutil.rmtree(snapshot.backups_dir() / r["id"] / "wiki_l1")
    shutil.rmtree(snapshot.backups_dir() / r["id"] / "wiki_l2")
    with pytest.raises(ValueError, match="缺少 wiki"):
        snapshot.restore(r["id"])
    assert [s["id"] for s in snapshot.list_snapshots()] == [s["id"] for s in before]


def test_wiki换名失败会回滚已恢复的DB_原本无库时恢复为无库(env, monkeypatch):
    _, idx, _, _ = env
    r = snapshot.create(reason="回滚边界")
    idx.unlink()                              # 恢复前 live DB 本来不存在
    monkeypatch.setattr(snapshot, "_swap_wiki_dirs",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("换名失败")))
    with pytest.raises(RuntimeError, match="wiki 产物恢复失败"):
        snapshot.restore(r["id"])
    assert not idx.exists(), "失败后不能留下快照库作为半成品"


def test_快照有wiki但当前没配输出目录时拒绝而非只恢复DB报成功(env, monkeypatch):
    _, idx, _, _ = env
    r = snapshot.create(reason="目标缺失")
    monkeypatch.setattr(snapshot, "_wiki_dirs", lambda: (None, None))
    with pytest.raises(ValueError, match="未配置"):
        snapshot.restore(r["id"])
    # 前置校验在任何写入前失败：DB 尚未被恢复
    conn = sqlite3.connect(idx)
    try:
        assert conn.execute("SELECT content FROM distilled_memories").fetchone()[0] == "原始内容"
    finally:
        conn.close()


def test_暂存拷贝中途失败不会遗留restore_new目录(tmp_path, monkeypatch):
    bak = tmp_path / "bak"
    bak.mkdir()
    (bak / "a.md").write_text("x", encoding="utf-8")
    dest = tmp_path / "out" / "wiki_l1"
    def partial(src, dst):
        from pathlib import Path
        Path(dst).mkdir(parents=True)
        (Path(dst) / "half").write_text("x", encoding="utf-8")
        raise OSError("拷贝中途失败")
    monkeypatch.setattr(snapshot.shutil, "copytree", partial)
    with pytest.raises(OSError, match="拷贝中途失败"):
        snapshot._swap_wiki_dirs([(bak, dest)])
    assert not list((tmp_path / "out").glob(".restore-new-*"))
