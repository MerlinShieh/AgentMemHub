# -*- coding: utf-8 -*-
"""N8/P1-11 等静默失败回归。"""
from __future__ import annotations

import json


def test_水位合法JSON但类型错误时隔离而非崩溃(tmp_path):
    from agentmemhub import watermarks
    p = tmp_path / "watermarks.json"
    p.write_text(json.dumps({"last_ingest": "oops", "delta": []}), encoding="utf-8")
    st = watermarks.load_state(tmp_path)
    assert st["last_ingest"]["ts"] == 0.0 and st["delta"]["conversations"] == []
    assert not p.exists()
    assert list(tmp_path.glob("watermarks.json.corrupt-*")), "原件应被隔离保存"


def test_已评清单损坏先备份而不是被下一次写覆盖(tmp_path, monkeypatch):
    from agentmemhub import scoring
    p = tmp_path / "scored_traces.json"
    p.write_text("{坏 json", encoding="utf-8")
    monkeypatch.setattr(scoring, "_cache_path", lambda: p)
    monkeypatch.setattr(scoring, "_scored_cache", None)
    scoring.mark_scored("t-new")
    assert p.is_file() and json.loads(p.read_text(encoding="utf-8")) == ["t-new"]
    assert list(tmp_path.glob("scored_traces.json.corrupt-*")), "坏原件必须保留"


def test_memory_score用agent通道而不是人工explicit(monkeypatch):
    from agentmemhub import engine_api, mcp_server, scoring
    seen = {}
    monkeypatch.setattr(engine_api, "engine_request",
                        lambda *a, **k: seen.update(body=k["body"]) or {})
    monkeypatch.setattr(scoring, "mark_scored", lambda tid: None)
    monkeypatch.setattr(scoring, "sync_episode_r_task", lambda **k: None)
    mcp_server._score({"trace_id": "t1", "polarity": "positive"})
    assert seen["body"]["channel"] == "agent"


def test_禁用格式在出网取字节之前就被拒(tmp_path, monkeypatch):
    from agentmemhub import logs
    from agentmemhub.feed import fetch, formats, service
    monkeypatch.setenv("AGENTMEMHUB_FEED_FORMATS_STATE",
                       str(tmp_path / "formats.json"))
    formats.set_overrides([".md"])
    called = {"fetch": 0}
    def boom(*a, **k):
        called["fetch"] += 1
        raise AssertionError("禁用格式不应先出网")
    monkeypatch.setattr(fetch, "fetch", boom)
    from types import SimpleNamespace
    cfg = SimpleNamespace(feed_paths=lambda: {
        "db": tmp_path / "materials.db", "store": tmp_path / "store",
        "kb": tmp_path / "kb"}, feed=lambda: {})
    r = service.ingest("https://example.com/secret.pdf", config=cfg,
                       log=lambda *_: None, notify_too=False)
    assert r["ok"] is False and r["error_kind"] == "unsupported_format"
    assert called["fetch"] == 0
    # 未知后缀同样属于“不在白名单”，不能因为不在转换器注册表就先出网。
    r2 = service.ingest("https://example.com/secret.exe", config=cfg,
                        log=lambda *_: None, notify_too=False)
    assert r2["ok"] is False and called["fetch"] == 0
    p = tmp_path / "secret.exe"
    p.write_bytes(b"not-allowed")
    r3 = service.ingest(str(p), config=cfg, log=lambda *_: None, notify_too=False)
    assert r3["ok"] is False and r3["error_kind"] == "unsupported_format"
    assert not r3.get("raw_path"), "本地禁用后缀也不能先落 raw"


def test_项目桶迁移回滚调用当前snapshot签名且失败返回非零(monkeypatch):
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "scripts" / "project_bucket_migrate.py"
    spec = importlib.util.spec_from_file_location("_bucket_migrate_audit", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from agentmemhub import snapshot
    calls = {}
    monkeypatch.setattr(snapshot, "restore", lambda sid, **kw: calls.update(sid=sid, kw=kw))
    monkeypatch.setattr("sys.argv", ["project_bucket_migrate.py", "--rollback", "snap1"])
    assert mod.main() == 0
    assert calls == {"sid": "snap1", "kw": {}}
    def boom(*a, **k):
        raise RuntimeError("快照不可用")
    monkeypatch.setattr(snapshot, "restore", boom)
    assert mod.main() == 1
