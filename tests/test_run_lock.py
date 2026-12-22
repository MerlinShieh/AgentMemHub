# -*- coding: utf-8 -*-
"""跨进程单飞行锁：持锁进程活着第二个拿不到；退出/崩溃由 OS 释放。"""
from __future__ import annotations

import multiprocessing as mp
import time


def _hold(key, ready, stop):
    from agentmemhub.run_lock import exclusive
    with exclusive(key) as got:
        ready.set() if got else ready.clear()
        if got:
            stop.wait(10)


def test_同进程重复获取失败_释放后可再拿(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMEMHUB_TEST_LOG_DIR", str(tmp_path / "logs"))
    from agentmemhub.run_lock import exclusive
    with exclusive("test:same") as a:
        assert a is True
        with exclusive("test:same") as b:
            assert b is False
    with exclusive("test:same") as c:
        assert c is True


def test_跨进程持锁期间第二个拿不到_进程退出后释放(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMEMHUB_TEST_LOG_DIR", str(tmp_path / "logs"))
    ctx = mp.get_context("spawn")
    ready, stop = ctx.Event(), ctx.Event()
    p = ctx.Process(target=_hold, args=("test:process", ready, stop))
    p.start()
    try:
        assert ready.wait(15), "子进程没有取得锁"
        from agentmemhub.run_lock import exclusive
        with exclusive("test:process") as got:
            assert got is False
    finally:
        stop.set()
        p.join(15)
        if p.is_alive():
            p.terminate()
            p.join(5)
    with exclusive("test:process") as got:
        assert got is True


def test_锁路径被目录占位或打不开时保守返回false(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMEMHUB_TEST_LOG_DIR", str(tmp_path / "logs"))
    from agentmemhub.run_lock import exclusive_path
    d = tmp_path / "occupied"
    d.mkdir()
    with exclusive_path(d) as got:
        assert got is False
