"""CLI / eval 必须和线上召回一样注入价值存储。

归档记忆的「退场」是召回层的 manual_value=0。如果 eval / bench / asrag search 不传
value_provider，被归档的条目会照样出现在命中里 —— 评测与线上不一致，还会把
「归档了仍能召回」的回归藏起来。
"""
from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import agentmemhub.rag.cli as rag_cli
import agentmemhub.rag.eval as rag_eval
from agentmemhub.rag.eval import EvalCase

_log = logging.getLogger("asrag.test.value_wiring")
_log.addHandler(logging.NullHandler())


def _units_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE units(source TEXT, conversation_id TEXT, text TEXT, title TEXT)")
    conn.commit()
    conn.close()
    return path


def _settings(tmp_path):
    return SimpleNamespace(
        index_db=_units_db(tmp_path / "rag.db"),
        log_dir=tmp_path / "logs",
        root=tmp_path,
        active_spec=SimpleNamespace(id="m", dim=2),
        active_model="m",
    )


def _assert_value_wiring(kw):
    vp = kw.get("value_provider")
    assert vp is not None, "缺 value_provider 会召回归档记忆"
    assert vp.__class__.__name__ == "ValueStore"
    assert vp.index_db == str(kw["settings"].index_db)
    assert kw.get("no_decay_ids") == vp.no_decay_ids


def test_run_eval_各模式都注入价值存储(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    calls = []

    def fake_search(settings, query, **kw):
        calls.append({"settings": settings, "query": query, **kw})
        return []

    monkeypatch.setattr(rag_eval, "hybrid_search", fake_search)
    rep = rag_eval.run_eval(
        settings, [EvalCase(id="x", query="q", expect_any=("甲",))],
        embedder=object(), k=2, modes=("vector", "fts", "hybrid"), log=_log)
    assert len(calls) == 3
    for kw in calls:
        _assert_value_wiring(kw)
    assert set(rep["modes"]) == {"vector", "fts", "hybrid"}


def test_cli_search_注入价值存储(tmp_path, monkeypatch, capsys):
    settings = _settings(tmp_path)
    calls = []

    def fake_search(settings, query, **kw):
        calls.append({"settings": settings, "query": query, **kw})
        return []

    monkeypatch.setattr(rag_cli, "load_settings", lambda: settings)
    monkeypatch.setattr(rag_cli, "hybrid_search", fake_search)
    monkeypatch.setattr(rag_cli, "get_logger", lambda *a, **k: _log)
    assert rag_cli.main(["search", "测试查询", "--json"]) in (0, None)
    assert len(calls) == 1 and calls[0]["query"] == "测试查询"
    _assert_value_wiring(calls[0])


def test_cli_bench_注入价值存储(tmp_path, monkeypatch, capsys):
    settings = _settings(tmp_path)
    cases = tmp_path / "q.yaml"
    cases.write_text(
        "cases:\n  - id: a\n    query: 甲问题\n    expect_any: [甲]\n",
        encoding="utf-8")
    calls = []

    def fake_search(settings, query, **kw):
        calls.append({"settings": settings, "query": query, **kw})
        return []

    monkeypatch.setattr(rag_cli, "load_settings", lambda: settings)
    monkeypatch.setattr(rag_cli, "hybrid_search", fake_search)
    monkeypatch.setattr(rag_cli, "get_logger", lambda *a, **k: _log)
    import agentmemhub.rag.runtime as runtime
    monkeypatch.setattr(runtime, "get_embedder", lambda *a, **k: object())
    assert rag_cli.main(["bench", "--file", str(cases)]) in (0, None)
    assert len(calls) == 1
    _assert_value_wiring(calls[0])
