"""真实产物目录的沙箱熔断（`agentmemhub/product_guard.py`）。

守护的是 2026-09-26 那次事故的**同源风险**：一次测试越界用 tmp 库跑了
"全量更新"，把真实 `out_l1` 从 224 页删到 25 页。产物是花钱跑出来的，
所以"忘记传 tmp_path"必须表现为响亮失败。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agentmemhub import product_guard


REAL_L1 = product_guard.products_root() / "wiki_work" / "out_l1_mimo"
REAL_L2 = product_guard.products_root() / "wiki_work" / "out_l2_mimo"


def _set_sandbox(monkeypatch, on: bool = True) -> None:
    if on:
        monkeypatch.setenv(product_guard.SANDBOX_ENV, "1")
    else:
        monkeypatch.delenv(product_guard.SANDBOX_ENV, raising=False)


def test_非沙箱模式一律放行(monkeypatch):
    """CLI / 面板 / MCP 不是沙箱，写 `exports/` 是正常工作。"""
    _set_sandbox(monkeypatch, on=False)
    product_guard.guard(REAL_L1)  # 不抛
    assert product_guard.in_real_products(REAL_L1) is True
    assert product_guard.sandboxed() is False


def test_沙箱下真实产物目录抛异常(monkeypatch):
    _set_sandbox(monkeypatch)
    with pytest.raises(RuntimeError) as ei:
        product_guard.guard(REAL_L1, "L1 产物目录")
    msg = str(ei.value)
    assert "禁止写真实" in msg and "L1 产物目录" in msg
    # 报错要给出下一步，而不是只说"不行"
    assert "tmp_path" in msg


def test_沙箱下_exports_本身也拦(monkeypatch):
    """`exports` 根是更粗的目标 —— 一旦放进来，子目录必然被波及。"""
    _set_sandbox(monkeypatch)
    with pytest.raises(RuntimeError):
        product_guard.guard(product_guard.products_root())


def test_沙箱下_tmp_path_放行(monkeypatch, tmp_path):
    _set_sandbox(monkeypatch)
    product_guard.guard(tmp_path / "out_l1")  # 不抛
    assert product_guard.in_real_products(tmp_path) is False


def test_沙箱下_exports_的兄弟目录放行(monkeypatch):
    """只有 `exports/` 是产物根；`database/`、`logs/` 不归本熔断管。"""
    _set_sandbox(monkeypatch)
    product_guard.guard(product_guard.project_root() / "database")


def test_点划路径归一化后再判定(monkeypatch, tmp_path):
    """`exports/../agentmemhub` 归一化后不在 `exports` 内，不能误判成产物目录。"""
    _set_sandbox(monkeypatch)
    sneaky = product_guard.products_root() / ".." / "agentmemhub"
    assert product_guard.in_real_products(sneaky) is False
    product_guard.guard(sneaky)  # 不抛
    # 而真正在 exports 内的子路径必须判 True
    assert product_guard.in_real_products(product_guard.products_root() / "x") is True


def test_无法归一化的路径放行(monkeypatch):
    """怪路径不该把正常编译拦下来 —— 本模块只做额外保护。"""
    _set_sandbox(monkeypatch)
    product_guard.guard("\0bad\x00path")  # 不抛


def test_update_在沙箱下拒绝真实产物(monkeypatch):
    """集成：编排入口 `wiki.update()` 在任何写盘前就拦下。"""
    from agentmemhub import wiki

    _set_sandbox(monkeypatch)
    with pytest.raises(RuntimeError) as ei:
        wiki.update(l1_dir=REAL_L1, l2_dir=REAL_L2)
    assert "L1 产物目录" in str(ei.value)


def test_compile_all_在沙箱下拒绝真实产物(monkeypatch, tmp_path):
    """集成：L1 批量入口（不碰数据库，guard 在最前）。"""
    import sys

    sys.path.insert(0, str(product_guard.project_root() / "scripts"))
    import wiki_compile

    _set_sandbox(monkeypatch)
    with pytest.raises(RuntimeError):
        wiki_compile.compile_all(tmp_path / "no.db", REAL_L1)


def test_compile_one_在沙箱下拒绝真实产物(monkeypatch, tmp_path):
    """集成：L1 唯一落盘函数 —— 单会话补跑同样不能写真实产物。"""
    import sys

    sys.path.insert(0, str(product_guard.project_root() / "scripts"))
    import wiki_compile

    _set_sandbox(monkeypatch)
    with pytest.raises(RuntimeError):
        wiki_compile.compile_one(tmp_path / "no.db", "dsh", "session-x", REAL_L1)


def test_wiki_aggregate_run_在沙箱下拒绝真实产物(monkeypatch):
    """集成：L2 入口（`args.out` 是域根）。"""
    import argparse
    import sys

    sys.path.insert(0, str(product_guard.project_root() / "scripts"))
    import wiki_aggregate

    _set_sandbox(monkeypatch)
    args = argparse.Namespace(
        src=str(REAL_L1), out=str(REAL_L2), stage="", db="", limit=0,
        domain="", batch=False,
    )
    with pytest.raises(RuntimeError) as ei:
        wiki_aggregate.run(args)
    assert "L2 产物目录" in str(ei.value)


def test_真实产物未被本次测试改动(tmp_path):
    """meta 断言：跑完这一组测试，真实产物目录仍然可读（存在且非空）。

    不检查 mtime（CI 上可能是首次检出），只确保**没有把它删成空目录** ——
    这正是 2026-09-26 事故的表现（224 页 → 25 页）。
    """
    if not REAL_L2.exists():
        pytest.skip("本机没有真实产物（CI 场景）")
    assert os.environ.get(product_guard.SANDBOX_ENV) == "1"
    pages = list(REAL_L2.glob("*/*.md"))
    assert pages, "真实 L2 产物目录空了 —— 熔断没兜住"
    assert (product_guard.products_root() / "wiki_work" / "out_l2_mimo" / "index.md").exists()
