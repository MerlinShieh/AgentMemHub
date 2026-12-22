"""fetch_model 纯逻辑测试（不触网）：续传计划、注册表条目、脚本可导入。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fetch_model.py"


@pytest.fixture(scope="module")
def fm():
    spec = importlib.util.spec_from_file_location("fetch_model", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_curl_cmd(fm):
    cmd = fm.build_curl_cmd("https://x/y", fm.Path("out.bin"))
    assert cmd[0] == "curl"
    assert "-C" in cmd and "-" in cmd, "必须断点续传"
    assert "-L" in cmd and "--fail" in cmd, "必须跟随 307 且非 2xx 报错"
    assert cmd[-1] == "https://x/y"
    assert "--proxy" not in cmd
    cmd2 = fm.build_curl_cmd("https://x/y", fm.Path("out.bin"),
                             proxy="http://127.0.0.1:8080")
    i = cmd2.index("--proxy")
    assert cmd2[i + 1] == "http://127.0.0.1:8080"


def test_registry_entry_shape(fm):
    """登记项形状改由 `config_write.model_entry` 提供（2026-12-13 起写 yaml）。

    脚本本身不再拼注册项 —— 写 yaml 的职责收在 `config_write` 一处，
    这样"字段名/顺序与既有段对齐"只有一份实现（此前 `fetch_model` 写
    `models.json`、`rag.config` 读 yaml，两份注册表会互相盖过）。
    """
    from agentmemhub import config_write

    rows = dict(config_write.model_entry(path="models/m1", dim=768, repo="Xenova/m1"))
    assert rows["path"] == "models/m1"
    assert rows["dim"] == "768" and rows["pooling"] == "cls" and rows["quantized"] == "true"
    assert rows["queryPrefix"] == '""', "空串要加引号，否则读回来是 null"


def test_core_files_cover_minimal_transformers_set(fm):
    names = set(fm.CORE_FILES)
    assert {"config.json", "tokenizer.json"} <= names
    assert any(p.startswith("onnx/") for p in names)
