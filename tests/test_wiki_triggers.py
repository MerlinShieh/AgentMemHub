# -*- coding: utf-8 -*-
"""wiki 增量更新触发器测试。

设计要点（用户定下的）：没有定时任务 —— 检测挂在写入记忆时，满足规则才触发
并打标记。所以测的重点是：

  · 规则判定（纯函数）：三条规则各自命中/不命中、组合、无脏数据一票否决
  · 标记语义：update **成功之后**才记（失败不记，下次写入重试）
  · 编辑接口：overrides 覆盖生效、非法输入拒绝
  · 写入钩子端到端：mock update，验证蒸馏钩子 → 触发 → 标记 的完整链路
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from agentmemhub import wiki, wiki_triggers


@pytest.fixture(autouse=True)
def _tmp_state(tmp_path, monkeypatch):
    """状态文件与**锁文件**都指向临时目录（测试绝不碰真实状态）。

    锁文件必须一起隔离：`_single_flight()` 用跨进程锁，若用默认的
    `logs/wiki_update.lock`，测试就会与**真实正在跑的 update** 抢锁 ——
    实测真实 update 运行时本文件 7 个钩子测试全挂（拿不到锁 → 判定为
    "已有更新在执行"）。这与之前的 `log_dir` / `_targets` 是同一类隔离缺陷。
    """
    f = tmp_path / "trigger_state.json"
    monkeypatch.setattr(wiki_triggers, "state_path", lambda: f)
    monkeypatch.setattr(wiki_triggers, "lock_path", lambda: tmp_path / "update.lock")
    monkeypatch.setattr(wiki_triggers, "stop_path", lambda: tmp_path / "update.stop")
    # **离线触发器在测试里一律关掉**：它是 yaml 里可开的开关，而测试不该依赖用户
    # 的配置 —— 否则用户一打开离线，这些断言"纯实时路径"的用例就会跑到离线段上
    # （2026-10-03 实测：打开 `wiki.batch.enabled` 后本文件 5 个用例失败）。
    # 离线段自己有专门的用例（`tests/test_harvest_gate.py`）。
    monkeypatch.setattr(wiki_triggers, "get_effective_batch_config",
                        lambda: {"enabled": False})
    yield f


def _now(hhmm="10:00"):
    return datetime.strptime("2026-09-20 " + hhmm, "%Y-%m-%d %H:%M")


def _cfg(**kw):
    base = {"enabled": True, "schedule": ["09:00", "12:00", "18:00"],
            "dirty_memories": 10, "first_write_daily": True}
    base.update(kw)
    return base


def _slots_fired(today="2026-09-20"):
    """档位全部标记已触发 —— 专测其它规则时排除档位干扰（否则真实系统时间
    一旦越过任何档位，用例就会被档位规则意外命中）。"""
    return {"fired": {today: ["09:00", "12:00", "18:00"]}}


# ---------------------------------------------------------------------------
# 规则判定
# ---------------------------------------------------------------------------

def test_规则_时点档已过且未触发则命中():
    r = wiki_triggers.evaluate(now=_now("09:30"), dirty=1, has_dirty=True,
                               hook="write", cfg=_cfg(), state={})
    assert r["should_run"] and r["due_slots"] == ["09:00"]


def test_规则_时点未到且无其它规则命中则不触发():
    # 08:59：档位未到；manual 钩子不消耗"每日首次"；脏数不足阈值
    r = wiki_triggers.evaluate(now=_now("08:59"), dirty=1, has_dirty=True,
                               hook="manual", cfg=_cfg(), state={})
    assert not r["should_run"]


def test_规则_该档位今日已触发过不重复():
    # 09:00 档已触发 + 首写已记 + 脏数不足 → 只剩"已过档位"这一条路也走不通
    state = {"fired": {"2026-09-20": ["09:00"]},
             "first_write_date": "2026-09-20"}
    r = wiki_triggers.evaluate(now=_now("09:30"), dirty=1, has_dirty=True,
                               hook="write", cfg=_cfg(), state=state)
    assert not r["should_run"]
    # 但下一个档位（12:00）到了仍然触发
    r2 = wiki_triggers.evaluate(now=_now("12:05"), dirty=1, has_dirty=True,
                                hook="write", cfg=_cfg(), state=state)
    assert r2["should_run"] and r2["due_slots"] == ["12:00"]


def test_规则_脏记忆达到阈值命中_不足不命中():
    r = wiki_triggers.evaluate(now=_now("10:00"), dirty=10, has_dirty=True,
                               hook="write", cfg=_cfg(), state=_slots_fired())
    assert r["should_run"]
    r2 = wiki_triggers.evaluate(now=_now("10:00"), dirty=9, has_dirty=True,
                                hook="write", cfg=_cfg(),
                                state={**_slots_fired(),
                                       "first_write_date": "2026-09-20"})
    assert not r2["should_run"]     # 档位已耗、不足阈值、首写已记


def test_规则_每日首次写入命中_手动触发不消耗额度():
    r = wiki_triggers.evaluate(now=_now("10:00"), dirty=1, has_dirty=True,
                               hook="write", cfg=_cfg(), state=_slots_fired())
    assert r["should_run"]
    r2 = wiki_triggers.evaluate(now=_now("10:00"), dirty=1, has_dirty=True,
                                hook="manual", cfg=_cfg(), state=_slots_fired())
    assert not r2["should_run"]     # manual 不算首次写入


def test_规则_无脏数据一票否决():
    r = wiki_triggers.evaluate(now=_now("09:30"), dirty=0, has_dirty=False,
                               hook="write", cfg=_cfg(), state={})
    assert not r["should_run"]


def test_规则_总开关关闭全部不触发():
    r = wiki_triggers.evaluate(now=_now("09:30"), dirty=99, has_dirty=True,
                               hook="write", cfg=_cfg(enabled=False), state={})
    assert not r["should_run"]


# ---------------------------------------------------------------------------
# 编辑接口（overrides）
# ---------------------------------------------------------------------------

def test_overrides_编辑生效且持久化(_tmp_state):
    cfg = wiki_triggers.set_overrides({"schedule": ["08:00"],
                                       "dirty_memories": 3})
    assert cfg["schedule"] == ["08:00"] and cfg["dirty_memories"] == 3
    # 持久化：重新加载仍在
    assert wiki_triggers.get_effective_config()["dirty_memories"] == 3


def test_overrides_时点格式校验(_tmp_state):
    with pytest.raises(ValueError):
        wiki_triggers.set_overrides({"schedule": ["9点"]})


def test_overrides_未知字段拒绝(_tmp_state):
    with pytest.raises(ValueError):
        wiki_triggers.set_overrides({"whatever": 1})


# ---------------------------------------------------------------------------
# 写入钩子端到端（mock update —— 测编排与标记，不跑真编译）
# ---------------------------------------------------------------------------

def _mk_trigger_env(tmp_path, monkeypatch):
    """造最小 manifest 场景 + 1 条未编译的新记忆（造脏）+ 指向它的配置。

    禁用档位（schedule=[]）隔离真实系统时间 —— 档位规则由纯函数用例覆盖。
    mock update 记录调用（不真刷新 manifest，防重复由 update 真实行为保证，
    已有 update 集成测试验证）。
    """
    from test_wiki_service import _mk_wiki
    db, l1, l2 = _mk_wiki(tmp_path)
    import sqlite3 as _sq
    conn = _sq.connect(db)
    conn.execute("INSERT INTO distilled_memories VALUES (4,'a','s1','concept','high','t','new','新内容','h4',2000)")
    conn.commit(); conn.close()
    monkeypatch.setattr(wiki_triggers, "_targets", lambda: (l1, l2, str(db)))
    # 规则**写全**，不依赖 yaml：`wiki.update.*` 是用户可配的开关，只覆盖 schedule
    # 会让"首写档/阈值档"的断言随用户配置漂移 —— 2026-10-07 实测：用户把
    # `first_write_daily` 改成 false（改成纯阈值触发）后，本文件 7 个用例全挂。
    # 这与 `_tmp_state` 里为"离线开关"记下的坑是同一类。
    wiki_triggers.set_overrides({"enabled": True, "schedule": [],
                                 "dirty_memories": 10, "first_write_daily": True})
    calls = []

    def fake_update(**kw):
        calls.append(kw)
        return {"updated": True}

    monkeypatch.setattr(wiki, "update", fake_update)
    return db, l1, l2, calls


def test_钩子_每日首次写入触发并打标记(_tmp_state, tmp_path, monkeypatch):
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    r = wiki_triggers.on_memories_written()
    assert r["should_run"] is True and len(calls) == 1
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert st["first_write_date"] == datetime.now().strftime("%Y-%m-%d")
    # 同日第二次写入：首次已消耗、无时点档、脏数不足 → 不再触发
    r2 = wiki_triggers.on_memories_written()
    assert r2["should_run"] is False and len(calls) == 1


def test_钩子_update失败不打标记_下次写入重试(_tmp_state, tmp_path, monkeypatch):
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    monkeypatch.setattr(wiki, "update",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("编译炸了")))
    r = wiki_triggers.on_memories_written()
    assert r["should_run"] is True and "error" in r["update"]
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "first_write_date" not in st           # 失败不记 → 下次写入重试
    monkeypatch.setattr(wiki, "update", lambda **kw: {"updated": True})
    r2 = wiki_triggers.on_memories_written()
    assert r2["should_run"] is True               # 重试成功
    assert json.loads(_tmp_state.read_text(encoding="utf-8"))["first_write_date"]


def test_钩子_定量阈值命中触发(_tmp_state, tmp_path, monkeypatch):
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    wiki_triggers.set_overrides({"first_write_daily": False, "dirty_memories": 1})
    # _mk_trigger_env 已造 1 条新记忆 → 脏数 1 ≥ 阈值 1（首写规则已关）
    r = wiki_triggers.on_memories_written()
    assert r["should_run"] is True and "阈值" in (r["reasons"] or [""])[0]
    assert len(calls) == 1


def test_手动force_绕过规则直接更新(_tmp_state, tmp_path, monkeypatch):
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    # 库未变（align 归零），规则判定不会触发；force 仍然执行
    r = wiki_triggers.run_manual(force=True)
    assert r["should_run"] is True and len(calls) == 1
    assert r["reasons"] == ["手动强制"]


def test_自动触发传should_stop并响应跨进程停止旗标(_tmp_state, tmp_path, monkeypatch):
    """自动触发（写入钩子）也必须可取消：传 should_stop，旗标在 update 内可见。"""
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    seen = {}

    def fake_update(**kw):
        calls.append(kw)
        ss = kw.get("should_stop")
        seen["callable"] = callable(ss)
        seen["before"] = ss() if callable(ss) else None
        seen["req"] = wiki_triggers.request_stop()
        seen["after"] = ss() if callable(ss) else None
        return {"updated": False, "aborted": "已请求取消（在阶段边界收工）"}

    monkeypatch.setattr(wiki, "update", fake_update)
    r = wiki_triggers.on_memories_written()

    assert calls and seen["callable"] is True
    assert seen["before"] is False and seen["after"] is True
    assert seen["req"]["ok"] is True
    assert r["should_run"] is True and r["fired"] is False
    assert not r["update"]["updated"]
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "first_write_date" not in st, "中止不算成功，不能消耗触发额度"


def test_不在更新中时请求停止被拒(_tmp_state, tmp_path, monkeypatch):
    _mk_trigger_env(tmp_path, monkeypatch)
    r = wiki_triggers.request_stop()
    assert r["ok"] is False and "没有正在进行" in r["reason"]


# ---------------------------------------------------------------------------
# 判定留痕（logs/wiki.log 的 trigger_check 事件）
# ---------------------------------------------------------------------------

def _capture_wiki_audit(monkeypatch) -> list[dict]:
    entries: list[dict] = []
    monkeypatch.setattr("agentmemhub.logs.audit_wiki", lambda e: entries.append(e))
    return entries


def test_判定结果落wiki日志_触发时(_tmp_state, tmp_path, monkeypatch):
    """触发器此前**没有**这条日志，"某次为什么触发"只能靠 fired 记录 + 代码
    反推（实测踩过，回查历史触发原因时无从下手）。判定信息比执行记录更该留痕。
    """
    _mk_trigger_env(tmp_path, monkeypatch)
    entries = _capture_wiki_audit(monkeypatch)
    wiki_triggers.on_memories_written()
    checks = [e for e in entries if e.get("event") == "trigger_check"]
    assert len(checks) == 1
    e = checks[0]
    assert e["hook"] == "write" and e["should_run"] is True
    assert e["reasons"], "必须记下**为什么**触发"
    assert e["dirty"] >= 1


def test_判定结果落wiki日志_未触发时也记(_tmp_state, tmp_path, monkeypatch):
    """没触发也要留痕 —— 否则无法区分"根本没检测"和"检测了但规则不满足"。"""
    _mk_trigger_env(tmp_path, monkeypatch)
    entries = _capture_wiki_audit(monkeypatch)
    wiki_triggers.on_memories_written()          # 第一次：每日首写 → 触发
    wiki_triggers.on_memories_written()          # 第二次：规则不再满足
    checks = [e for e in entries if e.get("event") == "trigger_check"]
    assert len(checks) == 2
    assert checks[0]["should_run"] is True
    assert checks[1]["should_run"] is False


def test_钩子_L1部分失败不打标记(_tmp_state, tmp_path, monkeypatch):
    """update **正常返回**但 L1 有会话失败（`failed > 0`）—— 此前被当成成功：
    当日档位与 last_update_at 一起被消耗，失败会话（已剔除出新基线）要等到
    **明天**首次写入才有机会重试。实测 2026-09-21 的一次分组超时正是这么从
    "可重试的失败"变成"静默丢失"的：update 只 catch 异常、不看返回值。
    """
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    monkeypatch.setattr(wiki, "update", lambda **kw: {
        "updated": True,
        "l1": {"recompiled": 0, "failed": 1, "removed_files": []}})
    entries = _capture_wiki_audit(monkeypatch)

    r = wiki_triggers.on_memories_written()
    assert r["should_run"] is True and r["fired"] is False
    assert "1 个会话编译失败" in r["fired_note"]
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "first_write_date" not in st and "last_update_at" not in st
    # 留痕，便于回查"为什么没打标记"
    assert any(e.get("event") == "trigger_fired_skipped" for e in entries)

    # 修好之后（failed=0）下一次写入即可正常打标记
    monkeypatch.setattr(wiki, "update", lambda **kw: {
        "updated": True, "l1": {"recompiled": 1, "failed": 0}})
    r2 = wiki_triggers.on_memories_written()
    assert r2["fired"] is True
    assert json.loads(_tmp_state.read_text(encoding="utf-8"))["first_write_date"]


# ---------------------------------------------------------------------------
# 单飞行锁必须**跨进程**
#   2026-09-21 实测：MCP 的写入钩子（daemon 线程）与人工恢复脚本并发跑同一批
#   产物与 manifest，日志里出现两份"两段式：先分组"（101 / 102 两个版本）。
#   `threading.Lock` 只在单进程内有效，挡不住这种并发。
# ---------------------------------------------------------------------------

def test_单飞行_同进程内不重复取得(_tmp_state, tmp_path, monkeypatch):
    monkeypatch.setattr(wiki_triggers, "lock_path", lambda: tmp_path / "u.lock")
    with wiki_triggers._single_flight() as a:
        assert a is True
        with wiki_triggers._single_flight() as b:
            assert b is False                 # 同进程第二次拿不到
    with wiki_triggers._single_flight() as c:
        assert c is True                      # 释放后可再取


def test_单飞行_锁文件打不开时保守跳过(_tmp_state, tmp_path, monkeypatch):
    """锁文件异常不能炸掉调用方的写入流程；**拿不到就跳过**，不能退化为不锁。

    此前这里 return True（打不开等于拿到锁），磁盘/权限异常时两个进程会同时写
    同一批产物。防护锁的失败方向必须保守：宁可不更新，也不能并发写。
    """
    monkeypatch.setattr(wiki_triggers, "lock_path",
                        lambda: tmp_path / "不存在的目录" / "x" / "u.lock")
    monkeypatch.setattr(wiki_triggers.Path, "mkdir",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘只读")))
    with wiki_triggers._file_lock() as got:
        assert got is False


def test_单飞行_其它进程持锁时取不到(_tmp_state, tmp_path, monkeypatch):
    """真·跨进程验证：子进程持锁期间，本进程必须拿不到。"""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    lock = tmp_path / "u.lock"
    monkeypatch.setattr(wiki_triggers, "lock_path", lambda: lock)   # 两边必须同一个锁文件
    code = (
        "import sys, time\n"
        "sys.path.insert(0, r'%s')\n"
        "from pathlib import Path\n"
        "from agentmemhub import wiki_triggers as t\n"
        "t.lock_path = lambda: Path(r'%s')\n"
        "ctx = t._file_lock()\n"
        "assert ctx.__enter__() is True, 'child failed to lock'\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(20)\n" % (root, lock)
    )
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=str(root),
                            stdout=subprocess.PIPE, text=True)
    try:
        assert "LOCKED" in (proc.stdout.readline() or ""), "子进程未取得锁"
        with wiki_triggers._file_lock() as got:
            assert got is False, "另一个进程持锁，本进程却拿到了 —— 不是跨进程锁"
    finally:
        proc.kill()
        proc.wait(timeout=10)
    # 子进程退出后锁由内核释放（Windows 上进程句柄回收到字节锁真正可用
    # 可能有几十毫秒异步延迟，轮询确认释放，而不是要求下一次调用瞬时成功）。
    import time
    got = False
    for _ in range(20):
        with wiki_triggers._file_lock() as got:
            if got:
                break
        time.sleep(0.05)
    assert got is True


def test_configured_总开关关闭则视为未配置(monkeypatch):
    """`wiki.enabled` 此前是**假开关** —— 它没有任何消费点，关掉照样触发
    （2026-09-22 配置审计发现）。现在它是真正的总开关。"""
    from agentmemhub import config as _cfg

    # 本用例只测**配置解析逻辑**，所以要临时摘掉测试沙箱熔断
    # （沙箱下 `_targets()` 一律拒绝解析，会把三条断言全压成 False）
    monkeypatch.delenv(wiki_triggers.SANDBOX_ENV, raising=False)

    class _C:
        wiki = {"enabled": True, "out_l1": "a", "out_l2": "b"}

    monkeypatch.setattr(_cfg, "config", lambda: _C())
    assert wiki_triggers._configured() is True

    # 总开关关闭 → 即便目录配齐也视为未就绪
    _C.wiki = {"enabled": False, "out_l1": "a", "out_l2": "b"}
    assert wiki_triggers._configured() is False

    # 目录没配齐同样未就绪（原有语义不变）
    _C.wiki = {"enabled": True, "out_l1": "a", "out_l2": ""}
    assert wiki_triggers._configured() is False

    # 键缺失时按"开"处理（与 DEFAULT_WIKI 的 true 一致）
    _C.wiki = {"out_l1": "a", "out_l2": "b"}
    assert wiki_triggers._configured() is True


# ---------------------------------------------------------------------------
# 触发链路的**可观测性**（2026-09-26：此前有四处静默点）
#
# 背景：一次触发从判定到收尾，检测（trigger_check）与流水线内部（run_start/
# progress/manifest）都有日志，但中间这几段没有 ——
#   ① update() 抛异常 → 只塞进返回值，而 MCP 那条 daemon 路径会**丢弃返回值**
#      → 一次失败的触发完全无痕
#   ② 并发时被跳过 → 无痕
#   ③ 更新成功后的**汇总**（脏会话/L1成败/L2页数/投影耗时/提示）→ 无痕
#   ④ 页面层投影本身 → 无痕，而它实测要跑 4.5 分钟
# 这四条现在都必须能从 wiki.log 读出来。
# ---------------------------------------------------------------------------

def _wiki_events(ev: str) -> list[dict]:
    """读 wiki.log 里指定事件（conftest 已把 log_dir 隔离到临时目录）。"""
    from agentmemhub import logs
    p = logs.log_dir() / "wiki.log"
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if d.get("event") == ev:
            out.append(d)
    return out


def test_更新成功留痕_起止两条并带汇总(_tmp_state, tmp_path, monkeypatch):
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    monkeypatch.setattr(wiki, "update", lambda **kw: {
        "updated": True, "dirty_sessions": ["mcp/direct"],
        "l1": {"recompiled": 1, "failed": 0},
        "l2": {"domains_recompiled": 3, "pages": 159},
        "page_index": {"seconds": 271.0},
        "hints": ["『待整理』域已有 41 页"]})

    wiki_triggers.on_memories_written()

    start, end = _wiki_events("trigger_update_start"), _wiki_events("trigger_update_end")
    assert len(start) == 1 and len(end) == 1
    assert start[0]["reasons"] == ["今日首次写入记忆"] or start[0]["reasons"]
    e = end[0]
    assert e["updated"] is True and e["dirty_sessions"] == 1
    assert e["l1_recompiled"] == 1 and e["l1_failed"] == 0
    assert e["l2_domains"] == 3 and e["l2_pages"] == 159
    assert e["page_index_seconds"] == 271.0        # ★ 投影耗时（此前完全不可见）
    assert e["hints"] == ["『待整理』域已有 41 页"]
    assert isinstance(e["seconds"], (int, float))


def test_更新失败留痕_日志与状态双份(_tmp_state, tmp_path, monkeypatch):
    """**关键回归**：失败此前只塞进返回值 → MCP 路径丢弃 → 完全无痕。"""
    db, l1, l2, calls = _mk_trigger_env(tmp_path, monkeypatch)
    monkeypatch.setattr(wiki, "update",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("编译炸了")))

    r = wiki_triggers.on_memories_written()

    assert r["fired"] is False
    errs = _wiki_events("trigger_update_error")
    assert len(errs) == 1 and "编译炸了" in errs[0]["error"]
    assert errs[0]["level"] == "error", "失败必须是 error 级，否则筛不出来"
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "编译炸了" in st["last_error"] and st["last_error_at"]
    assert "update_started_at" not in st, "失败也要清掉『进行中』"
    assert "first_write_date" not in st, "失败不消耗额度（下次重试）"


def test_并发被跳过要留痕(_tmp_state, tmp_path, monkeypatch):
    """被跳过此前完全查不到 —— 只能看到"有写入却没有 run_start"，无法区分
    "没触发"和"被别人占着"。"""
    _mk_trigger_env(tmp_path, monkeypatch)

    with wiki_triggers._single_flight() as got:      # 占住锁，模拟另一次更新在跑
        assert got
        r = wiki_triggers.on_memories_written()

    assert r["should_run"] is False and "已有一次增量更新在执行中" in r["message"]
    skips = _wiki_events("trigger_skip")
    assert len(skips) == 1 and skips[0]["hook"] == "write"


def test_更新进行中可查(_tmp_state, tmp_path, monkeypatch):
    """`update()` 写完 manifest 后还有页面投影（实测 4.5 分钟），期间标记未打上 ——
    没有这一项，外部看到 run_end 就查状态只会看到上一轮的标记（实测误判过）。"""
    _mk_trigger_env(tmp_path, monkeypatch)
    assert wiki_triggers.status()["in_progress"]["running"] is False

    wiki_triggers._mark_started(datetime.now(), "write")

    ip = wiki_triggers.status()["in_progress"]
    assert ip["running"] is True and ip["hook"] == "write"
    assert ip["elapsed_seconds"] is not None and ip["elapsed_seconds"] >= 0

    # 收工后清掉，并留下成功痕迹
    wiki_triggers._mark_fired(wiki_triggers._load_state(), datetime.now(), [], "write")
    assert wiki_triggers.status()["in_progress"]["running"] is False


def test_成功后清掉上次错误(_tmp_state, tmp_path, monkeypatch):
    """上一轮的错误不该长期挂在状态里吓人 —— 成功即清。"""
    _mk_trigger_env(tmp_path, monkeypatch)
    wiki_triggers._mark_failed("上一轮炸了")
    assert wiki_triggers.status()["state"]["last_error"] == "上一轮炸了"

    wiki_triggers._mark_fired(wiki_triggers._load_state(), datetime.now(), [], "write")

    assert wiki_triggers.status()["state"]["last_error"] is None


# ---------------------------------------------------------------------------
# 测试沙箱熔断（2026-09-26 事故）
# ---------------------------------------------------------------------------

def test_沙箱熔断_进程级拦截真实产出目录():
    """**关键回归**：`monkeypatch` 挡不住**活过测试的线程**。

    MCP 的写入钩子会起 daemon 线程（`mcp_server._wiki_trigger_probe`）；线程可能
    在本测试结束、monkeypatch 已被撤销之后才执行到 `_targets()` → 拿到真实配置。
    2026-09-26 实测：就这么用**测试沙箱的 tmp 库**跑了一次"全量更新"，把真实
    `out_l1` 当产物目录 —— 224 个 L1 页面删到 25 个、manifest 的 n_inputs
    从 1804 覆盖成 8。所以必须有一道**进程级、不随测试撤销**的熔断。
    """
    import os

    # conftest 的 session 级夹具已置位（这里只断言它真的在，且真的拦得住）
    assert os.environ.get(wiki_triggers.SANDBOX_ENV), "conftest 应置位沙箱熔断"
    with pytest.raises(RuntimeError, match="测试环境禁止解析真实 wiki 产出目录"):
        wiki_triggers._targets()

    # 熔断发生在 `_targets()` 第一行 ⇒ 钩子链路必然早退，不会走到 update
    r = wiki_triggers.on_memories_written()
    assert r.get("checked") is False
    assert "测试环境禁止" in (r.get("error") or "")


def test_wiki总开关能真正拦住自动更新(monkeypatch):
    """⚠️ 回归（缺陷 D-2，2026-10-07 复核发现**此前并未真修**）。

    `wiki.enabled` 曾被记为"假开关"，后来 `_configured()` 的注释被改成
    "现在它是真正的总开关：置 false 后触发器不再跑" —— 但**只改了注释、没改代码**：
    `_configured()` 只被 `status()` 调用，而触发链必经的 `_targets()` 从不检查它，
    于是置 false 时自动更新**照样跑**（那句注释在撒谎）。

    我 2026-10-04 体检时就是**读了那句注释就采信**、没去查调用点，因此误判
    "D-2 已修"。这条用例守的就是"总开关真的拦得住"。

    修法：拦在 `_run_locked()` 开头 —— **不放 `_targets()`**，因为那个也被
    `harvest_now()` 用，而"收割异步批次"不该被 wiki 总开关连坐。
    """
    import agentmemhub.config as cfg

    class _C:
        wiki = {"enabled": False}

    monkeypatch.setattr(cfg, "config", lambda: _C())

    called: list[int] = []
    monkeypatch.setattr(wiki_triggers, "_targets",
                        lambda: (called.append(1), (None, None, None))[1])

    r = wiki_triggers._run_locked(hook="write")

    assert r["should_run"] is False and r["enabled"] is False
    assert called == [], "总开关关闭时，连产物目录都不该去解析"

    # `--force` 仍应绕过总开关（手动补跑）。后续流程会因假路径出错，这里只验拦截点。
    called.clear()
    try:
        wiki_triggers._run_locked(hook="manual", force=True)
    except Exception:                       # noqa: BLE001
        pass
    assert called == [1], "--force 是手动补跑通道，必须绕过总开关"


# ---------------------------------------------------------------------------
# 直调入口的标记（面板 / CLI 不经触发器时也要留痕）
#
# 2026-10-19 实测：当天明明跑过一轮增量，状态文件里的 `update_started_at` /
# `last_update_at` 还停在 10-15 —— 因为标记只打在触发器路径上，面板和 CLI
# 直调 `wiki.update()` **完全不留痕**，面板「上次更新」一直显示旧时间。
# 修法是让三个入口共用同一套 mark 函数（`wiki_triggers.mark_update_*`）。
# ---------------------------------------------------------------------------

def test_mark_update_started_直调入口也留痕(_tmp_state):
    wiki_triggers.mark_update_started("manual")
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert st.get("update_started_at"), "直调也要标「进行中」"
    assert st.get("last_hook") == "manual"


def test_mark_update_finished_空跑不刷last_update_at(_tmp_state):
    """库未变化 / 没有可定位的脏会话时**只清「进行中」**，不写 last_update_at。

    写上的话触发器会以为"今天已经更新过"，导致当天真正需要的更新被跳过。
    """
    wiki_triggers.mark_update_started("manual")
    wiki_triggers.mark_update_finished(hook="manual", updated=False)
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "update_started_at" not in st, "空跑也要清掉「进行中」"
    assert "last_update_at" not in st, "空跑不能冒充『今天已更新』"


def test_mark_update_finished_真更新才刷last_update_at(_tmp_state):
    wiki_triggers.mark_update_started("manual")
    wiki_triggers.mark_update_finished(hook="manual", updated=True)
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "update_started_at" not in st
    assert st.get("last_update_at"), "真更新要刷新「上次更新」"


def test_mark_update_failed_留痕并清进行中(_tmp_state):
    wiki_triggers.mark_update_started("manual")
    wiki_triggers.mark_update_failed(RuntimeError("编译炸了"))
    st = json.loads(_tmp_state.read_text(encoding="utf-8"))
    assert "update_started_at" not in st, "失败不能留下「进行中」（否则面板永远显示在跑）"
    assert st.get("last_error_at") and "编译炸了" in (st.get("last_error") or "")


def test_status_陈旧进行中标记判为异常退出(_tmp_state, monkeypatch):
    """进程被强杀会留下 `update_started_at` —— 不能让面板永远显示"正在更新"。

    2026-10-19 实测：标记从 10-15 挂到 10-19（**3.8 天**），用户一直以为还在跑。
    """
    from datetime import timedelta

    monkeypatch.setattr(wiki_triggers, "_configured", lambda: False)
    old = (datetime.now() - timedelta(hours=8)).isoformat(timespec="seconds")
    wiki_triggers._save_state({"update_started_at": old, "last_hook": "write"})

    ip = wiki_triggers.status()["in_progress"]
    assert ip["stale"] is True
    assert ip["running"] is False, "陈旧标记不能算「正在跑」"
    assert "异常退出" in ip["note"]


def test_status_新鲜进行中标记仍判为在跑(_tmp_state, monkeypatch):
    """阈值内（6 小时）的标记照旧算"进行中" —— 别把正常长任务误判成崩溃残留。"""
    from datetime import timedelta

    monkeypatch.setattr(wiki_triggers, "_configured", lambda: False)
    fresh = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    wiki_triggers._save_state({"update_started_at": fresh, "last_hook": "manual"})

    ip = wiki_triggers.status()["in_progress"]
    assert ip["running"] is True and ip["stale"] is False
