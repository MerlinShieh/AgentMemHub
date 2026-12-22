# -*- coding: utf-8 -*-
"""索引库路径只能有一套解析：yaml data_dir 与默认入口不得分叉。"""
from __future__ import annotations

from pathlib import Path

import yaml


def _write_cfg(tmp_path: Path, data_dir: Path, name: str = "route.yaml") -> Path:
    model = tmp_path / "dummy-model"
    (model / "onnx").mkdir(parents=True, exist_ok=True)
    (model / "onnx" / "model_quantized.onnx").write_bytes(b"x")
    (model / "tokenizer.json").write_text("{}", encoding="utf-8")
    (model / "config.json").write_text("{}", encoding="utf-8")
    p = tmp_path / name
    p.write_text(yaml.safe_dump({
        "data_dir": str(data_dir),
        "rag": {
            "active": "dummy",
            "models": {"dummy": {"path": str(model), "dim": 4}},
        },
    }, allow_unicode=True), encoding="utf-8")
    return p


def test_yaml_data_dir驱动所有默认入口并随配置切换失效(tmp_path, monkeypatch):
    from agentmemhub import config, rag_bridge, snapshot, wiki, wiki_pending
    from agentmemhub.paths import index_db
    from agentmemhub.rag.config import load_settings

    monkeypatch.delenv("AGENTMEM_HUB_DATA_DIR", raising=False)
    a = tmp_path / "A"
    a.mkdir()
    cfg_a = _write_cfg(tmp_path, a)
    cfg_b = _write_cfg(tmp_path, tmp_path / "C", "route-b.yaml")
    monkeypatch.setenv("AGENTMEMHUB_CONFIG", str(cfg_a))
    config.reset(); rag_bridge.reset_settings()
    try:
        want = a / "session_rag.db"
        assert Path(load_settings().index_db) == want
        assert Path(rag_bridge.settings().index_db) == want
        assert index_db() == want
        assert Path(snapshot._index_db()) == want
        assert Path(wiki_pending._index_db()) == want
        assert Path(wiki._default_db()) == want

        # 同一进程换配置后不能复用旧 Settings/data_dir。
        monkeypatch.setenv("AGENTMEMHUB_CONFIG", str(cfg_b))
        config.reset()
        assert Path(rag_bridge.settings().index_db) == tmp_path / "C" / "session_rag.db"
    finally:
        config.reset(); rag_bridge.reset_settings()


def test_环境变量仍高于yaml(tmp_path, monkeypatch):
    from agentmemhub import config, rag_bridge
    from agentmemhub.paths import index_db
    from agentmemhub.rag.config import load_settings

    monkeypatch.delenv("AGENTMEM_HUB_DATA_DIR", raising=False)
    env_dir, yaml_dir = tmp_path / "ENV", tmp_path / "YAML"
    env_dir.mkdir(); yaml_dir.mkdir()
    cfg = _write_cfg(tmp_path, yaml_dir)
    monkeypatch.setenv("AGENTMEMHUB_CONFIG", str(cfg))
    monkeypatch.setenv("AGENTMEM_HUB_DATA_DIR", str(env_dir))
    config.reset(); rag_bridge.reset_settings()
    try:
        want = env_dir / "session_rag.db"
        assert Path(load_settings().index_db) == want
        assert Path(rag_bridge.settings().index_db) == want
        assert index_db() == want
    finally:
        config.reset(); rag_bridge.reset_settings()
