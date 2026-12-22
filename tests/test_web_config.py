# -*- coding: utf-8 -*-
"""配置写回的 HTTP 契约：`GET /api/config/schema` + `PUT /api/config`。

⚠️ **这个入口会写用户的 `agentmemhub.yaml`**。所以每个用例都必须把
`AGENTMEMHUB_CONFIG` 指到 tmp 文件 —— 漏一次就是"跑测试把真实配置改了"，
而且是那种跑完毫无感觉、下次启动才发现配置变了的故障。
"""
from __future__ import annotations

import pytest

YAML = """\
data_dir: "database"

# 采集开关
ingest:
  enabled: false          # 关闭时 sync 退出 0

web:
  port: 8086    # 面板端口

llm:
  endpoint: "http://x/v1"
  api_key: "sk-xxx"
  model: "m1"
"""


@pytest.fixture()
def cfgfile(tmp_path, monkeypatch):
    from agentmemhub import config as hub_config
    p = tmp_path / "agentmemhub.yaml"
    p.write_bytes(YAML.encode("utf-8"))
    monkeypatch.setenv("AGENTMEMHUB_CONFIG", str(p))
    monkeypatch.delenv("AGENTMEMHUB_PORT", raising=False)
    hub_config.reset()
    yield p
    hub_config.reset()


@pytest.fixture()
def client(cfgfile, tmp_path):
    from fastapi.testclient import TestClient

    from agentmemhub.store import Store
    from agentmemhub.web.app import create_app

    s = Store(tmp_path / "web.db")
    yield TestClient(create_app(s.db_path), base_url="http://127.0.0.1:8086")
    s.close()


def _leaf(text, path):
    from agentmemhub import config_doc
    return config_doc.to_leaves(config_doc.parse_annotated(text)).get(path)


# ---------- 只读：schema ----------

def test_schema_给出可编辑键与只读键(client):
    r = client.get("/api/config/schema")
    assert r.status_code == 200
    d = r.json()
    assert d["file"].endswith("agentmemhub.yaml")
    ed = d["editable"]
    assert not ed["web.port"]["readonly"]
    assert ed["web.port"]["type"] == "int"
    assert ed["llm.api_key"]["readonly"] is True
    assert "llm.modle" not in ed, "未登记的键不该出现在可编辑清单里"


def test_config_视图带上schema(client):
    d = client.get("/api/config").json()
    assert "web.port" in d["schema"]
    leaf = next(e for e in d["entries"] if e["path"] == "web.port")
    assert leaf["value_raw"] == "8086"


# ---------- 写回：成功路径 ----------

def test_写回成功只变一行并留备份(client, cfgfile):
    before = cfgfile.read_bytes()
    r = client.put("/api/config", json={"path": "web.port", "value": 9090})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["changed"]
    assert d["old_raw"] == "8086" and d["new_raw"] == "9090"
    assert d["restart_required"] is True
    assert d["backup"].endswith("agentmemhub.yaml.bak")

    text = cfgfile.read_bytes().decode("utf-8")
    assert _leaf(text, "web.port") == "9090"
    assert "  port: 9090    # 面板端口" in text      # 注释与对齐原样保留
    assert _leaf(text, "llm.model") == '"m1"'        # 别的键没动
    assert (cfgfile.parent / "agentmemhub.yaml.bak").read_bytes() == before


def test_写回后get反映新值(client):
    client.put("/api/config", json={"path": "ingest.enabled", "value": True})
    d = client.get("/api/config").json()
    leaf = next(e for e in d["entries"] if e["path"] == "ingest.enabled")
    assert leaf["value_raw"] == "true"
    assert "  enabled: true          # 关闭时 sync 退出 0" in \
        cfgfile_text(d)


def cfgfile_text(d):
    from pathlib import Path
    return Path(d["file"]).read_bytes().decode("utf-8")


def test_同值写回不动文件(client, cfgfile):
    before = cfgfile.read_bytes()
    d = client.put("/api/config", json={"path": "web.port", "value": 8086}).json()
    assert d["changed"] is False
    assert cfgfile.read_bytes() == before


# ---------- 写回：拒绝路径 ----------

@pytest.mark.parametrize("payload", [
    {"path": "llm.api_key", "value": "sk-other"},     # 密钥只读
    {"path": "db_path", "value": '"x.db"'},           # 换库只读
    {"path": "llm.modle", "value": "x"},              # 未登记 = 只读
    {"path": "web.port", "value": 80},                # 范围
    {"path": "web.port", "value": "abc"},             # 类型
    {"path": "ingest.enabled", "value": "maybe"},     # 布尔
    {"path": "llm.model", "value": "a\nllm: 1"},      # 换行注入
])
def test_非法写回一律400且文件不变(client, cfgfile, payload):
    before = cfgfile.read_bytes()
    r = client.put("/api/config", json=payload)
    assert r.status_code == 400, r.text
    assert cfgfile.read_bytes() == before


def test_跨站写请求被拒(client, cfgfile):
    """`_same_site_guard` 覆盖所有非只读方法 —— 这条入口尤其不能例外。"""
    before = cfgfile.read_bytes()
    r = client.put("/api/config", json={"path": "web.port", "value": 9090},
                   headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert cfgfile.read_bytes() == before


# ---------- 读回：密钥必须在服务端脱敏（不是仅前端打码）----------

def test_config视图的密钥在服务端就脱敏(client):
    r = client.get("/api/config")
    assert r.status_code == 200
    d = r.json()
    leaf = next(e for e in d["entries"] if e["path"] == "llm.api_key")
    assert leaf["value_raw"] == "***"
    assert leaf.get("masked") is True
    assert "sk-xxx" not in r.text
    port = next(e for e in d["entries"] if e["path"] == "web.port")
    assert port["value_raw"] == "8086"
    assert not port.get("masked")


def test_配置脱敏不误伤maxTokens计数键():
    """`token` 的词边界：maxTokens/max_tokens 是模型计数参数，不是密钥。"""
    from agentmemhub.web.app import _mask_secret_path
    assert not _mask_secret_path("rag.models.bge-small-zh-v1.5.maxTokens")
    assert not _mask_secret_path("llm.max_tokens")
    assert _mask_secret_path("notify.pushplus.token")
    assert _mask_secret_path("llm.api_key")


def test_config脱敏覆盖drift与env_overrides():
    """原实现只在前端 `cfgMask` 打码，响应体里仍是明文 —— 会进浏览器缓存/日志。

    体检值（missing / obsolete / changed）和环境变量覆盖值也要同一把尺子。
    """
    from agentmemhub.web.app import _redact_config_view
    d = {
        "entries": [
            {"path": "llm.api_key", "value_raw": "sk-entry"},
            {"path": "web.port", "value_raw": "8086"},
        ],
        "drift": {
            "missing": [{"path": "llm.api_key", "value_raw": "sk-missing"}],
            "obsolete": [{"path": "embed.token", "value_raw": "tok-obsolete"}],
            "changed": [
                {"path": "llm.api_key", "local_raw": "sk-local",
                 "example_raw": "sk-example", "comment": "c"},
                {"path": "web.port", "local_raw": "8086", "example_raw": "8080"},
            ],
        },
        "env_overrides": [
            {"path": "llm.api_key", "value": "sk-env"},
            {"path": "web.port", "value": "9090"},
        ],
    }
    out = _redact_config_view(d)
    assert out["entries"][0]["value_raw"] == "***"
    assert out["entries"][0].get("masked") is True
    assert out["drift"]["missing"][0]["value_raw"] == "***"
    assert out["drift"]["obsolete"][0]["value_raw"] == "***"
    assert out["drift"]["changed"][0]["local_raw"] == "***"
    assert out["drift"]["changed"][0]["example_raw"] == "***"
    assert out["drift"]["changed"][0].get("masked") is True
    assert out["env_overrides"][0]["value"] == "***"
    # 非敏感键原样保留，不误伤
    assert out["entries"][1]["value_raw"] == "8086"
    assert out["drift"]["changed"][1]["local_raw"] == "8086"
    assert out["env_overrides"][1]["value"] == "9090"
    assert not out["entries"][1].get("masked")
