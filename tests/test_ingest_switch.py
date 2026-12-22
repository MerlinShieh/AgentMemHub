"""采集总闸 `ingest.enabled`：降为**可选、默认关闭**，但"关闭"不等于"失败"。

设计要点（见 `config.DEFAULT_INGEST` 的注释）：
  · 默认 false —— 本项目以 MCP 直写记忆为主，导入历史会话是可选能力；
  · 关闭时 `sync` / `ingest` 打印说明并**退出 0**，让 cron 与巡检保持绿；
  · 关闭时**不打开采集库**（否则等于把 710MB 的库白白打开一遍）。
"""
import argparse

from agentmemhub import cli
from agentmemhub import config as hub_config


class _NoStore:
    """总闸关闭时若有人打开采集库，就响亮地失败（而不是默默建个空库）。"""

    def __init__(self, *a, **kw):
        raise AssertionError("总闸关闭时不该打开采集库")


def _patch_cfg(monkeypatch, tmp_path, body: str):
    p = tmp_path / "agentmemhub.yaml"
    p.write_text(body, encoding="utf-8")
    cfg = hub_config.Config(path=p)
    monkeypatch.setattr(hub_config, "config", lambda: cfg)
    return cfg


def test_默认关闭():
    """代码默认必须是 false —— 用户没配时不该偷偷去扫别的 Agent 的库。"""
    assert hub_config.DEFAULT_INGEST["enabled"] is False


def test_没配置时读出来是关闭(tmp_path, monkeypatch):
    cfg = _patch_cfg(monkeypatch, tmp_path, "data_dir: database\n")
    assert cfg.ingest_enabled is False


def test_yaml可以开启(tmp_path, monkeypatch):
    cfg = _patch_cfg(monkeypatch, tmp_path, "ingest:\n  enabled: true\n")
    assert cfg.ingest_enabled is True


def test_关闭时run_ingest不建库且返回0会话(tmp_path, monkeypatch):
    _patch_cfg(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cli, "Store", _NoStore)
    lines: list[str] = []

    assert cli.run_ingest(["zcode"], stdout=lines.append) == (0, 0)
    assert any("已关闭" in s for s in lines), "应给出可操作的说明，而不是静默跳过"


def test_关闭时run_sync整条链路早退(tmp_path, monkeypatch):
    _patch_cfg(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cli, "Store", _NoStore)

    # 不抛异常 = 没有走到 ingest / engine_api / Store 任何一步
    assert cli.run_sync() is None


def test_cmd_ingest关闭时退出码为0(tmp_path, monkeypatch):
    """未启用是配置选择，不是失败 —— 退出 0，别让 cron 红着。"""
    _patch_cfg(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cli, "Store", _NoStore)

    rc = cli.cmd_ingest(argparse.Namespace(source="", signature="", full=False))
    assert rc == 0


def test_cmd_ingest未知source仍报2(tmp_path, monkeypatch):
    """参数写错是**真错误**，优先级高于"功能关着"。"""
    _patch_cfg(monkeypatch, tmp_path, "")
    monkeypatch.setattr(cli, "Store", _NoStore)

    rc = cli.cmd_ingest(argparse.Namespace(source="不存在的源", signature="",
                                           full=False))
    assert rc == 2


def test_配置替身缺开关属性时按开启处理(monkeypatch):
    """替身只模拟少量方法时不该崩：读不到开关就退回"开着"（=加入开关前的行为）。

    `tests/test_clean.py` 与 `tests/test_incremental.py` 的 `_CfgStub` / `_Cfg`
    正是这种替身；若这里写成严格属性访问，每新增一个配置键都会崩掉一批
    毫不相干的测试（2026-12 实测：`ingest_enabled` 一上线挂了 10 个）。
    """
    class _替身:
        pass

    monkeypatch.setattr(hub_config, "config", lambda: _替身())
    assert cli._ingest_disabled(lambda _s: None) is False
