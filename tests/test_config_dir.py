"""配置目录覆盖（`AGENTMEMHUB_CONFIG_DIR` / `--config-dir`）的守卫。

隔离轨道的核心是「绝不回落到项目根的 agentmemhub.yaml」—— 那里是生产路径。
一旦回落，`database_slim` / `logs_slim` 就白隔离了，而且**不会报错**：
程序照常跑，只是读写的是真实库。属于"静默最坏"的那一类。
"""
from __future__ import annotations

import pytest

from agentmemhub import cli
from agentmemhub.config import Config


def _舞台(tmp_path):
    """造一个只含 llm.model 的配置目录。"""
    (tmp_path / "agentmemhub.yaml").write_text(
        "llm:\n  model: slim-test\n", encoding="utf-8")
    return tmp_path


def test_配置目录覆盖项目根(tmp_path, monkeypatch):
    d = _舞台(tmp_path)
    monkeypatch.delenv("AGENTMEMHUB_CONFIG", raising=False)
    monkeypatch.setenv("AGENTMEMHUB_CONFIG_DIR", str(d))
    c = Config()
    assert c._file_path == d / "agentmemhub.yaml"
    assert c._file["llm"]["model"] == "slim-test"


def test_配置目录里没有yaml时不回落项目根(tmp_path, monkeypatch):
    """安全阀：目录指过去但没有 yaml ⇒ 用内置默认，**不回落到项目根**。"""
    monkeypatch.delenv("AGENTMEMHUB_CONFIG", raising=False)
    monkeypatch.setenv("AGENTMEMHUB_CONFIG_DIR", str(tmp_path))
    c = Config()
    assert c._file_path == tmp_path / "agentmemhub.yaml"
    assert c._file == {}


def test_具体配置文件优先于配置目录(tmp_path, monkeypatch):
    d = _舞台(tmp_path)
    named = tmp_path / "named.yaml"
    named.write_text("llm:\n  model: named-test\n", encoding="utf-8")
    monkeypatch.setenv("AGENTMEMHUB_CONFIG_DIR", str(d))
    monkeypatch.setenv("AGENTMEMHUB_CONFIG", str(named))
    c = Config()
    assert c._file_path == named
    assert c._file["llm"]["model"] == "named-test"


def test_cli的配置目录参数被子命令继承():
    """父级 parser 的选项要能在子命令**之前**给，且不干扰子命令解析。"""
    a = cli.build_parser().parse_args(["--config-dir", "C:/tmp/x", "sync"])
    assert a.config_dir == "C:/tmp/x"
    assert a.command == "sync"


def test_cli的配置目录参数默认取环境变量(monkeypatch):
    monkeypatch.setenv("AGENTMEMHUB_CONFIG_DIR", "C:/from-env")
    a = cli.build_parser().parse_args(["sync"])
    assert a.config_dir == "C:/from-env"


@pytest.mark.parametrize("argv", (["sync"], ["--config-dir", "", "sync"]))
def test_空配置目录等于没给(argv, monkeypatch):
    """空串是 flag 的自然写法（`--config-dir ""`），不该被当成一个目录。"""
    monkeypatch.delenv("AGENTMEMHUB_CONFIG_DIR", raising=False)
    a = cli.build_parser().parse_args(argv)
    assert a.config_dir == ""
