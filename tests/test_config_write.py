# -*- coding: utf-8 -*-
"""配置写回的守卫：定点替换不伤注释、值校验挡住注入、落盘前自检。

这些测试的价值在于**反向**断言：改完之后除了那一行，文件的其他字节必须**完全**
相同。配置文件是用户手写的，任何"整篇重排"都是把用户的说明丢掉。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentmemhub import config as hub_config
from agentmemhub import config_doc, config_write, logs
from agentmemhub.config_write import ConfigWriteError, validate_raw, write_key

YAML = """\
# 顶部说明
data_dir: "database"
db_path: ""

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


def _leaves(text):
    return config_doc.to_leaves(config_doc.parse_annotated(text))


# ---------- set_value：定点替换 ----------

def test_只改目标行其余字节不变():
    new, meta = config_doc.set_value(YAML, "web.port", "9090")
    assert meta["changed"] is True
    assert meta["old_raw"] == "8086"
    old_lines, new_lines = YAML.splitlines(), new.splitlines()
    assert len(old_lines) == len(new_lines)
    diff = [(a, b) for a, b in zip(old_lines, new_lines) if a != b]
    assert diff == [("  port: 8086    # 面板端口", "  port: 9090    # 面板端口")]


def test_行尾注释与对齐原样保留():
    new, _ = config_doc.set_value(YAML, "ingest.enabled", "true")
    assert "  enabled: true          # 关闭时 sync 退出 0" in new


def test_注释块不被吞():
    new, _ = config_doc.set_value(YAML, "db_path", '"x.db"')
    assert "# 顶部说明" in new
    assert "# 采集开关" in new


def test_值里的井号不算注释():
    new, _ = config_doc.set_value(YAML, "llm.endpoint", '"http://h/#frag"')
    assert '  endpoint: "http://h/#frag"' in new


def test_键顺序不变():
    new, _ = config_doc.set_value(YAML, "llm.model", '"m2"')
    old_keys = [ln.split(":")[0] for ln in YAML.splitlines()]
    new_keys = [ln.split(":")[0] for ln in new.splitlines()]
    assert old_keys == new_keys


def test_分节与未知键被拒():
    with pytest.raises(ValueError):
        config_doc.set_value(YAML, "ingest", "x")
    with pytest.raises(KeyError):
        config_doc.set_value(YAML, "llm.modle", "x")


def test_CRLF文件保持CRLF():
    crlf = YAML.replace("\n", "\r\n")
    new, _ = config_doc.set_value(crlf, "web.port", "9090")
    assert "\r\n" in new
    assert new.count("\r\n") == crlf.count("\r\n")
    assert "\n" not in new.replace("\r\n", "")


# ---------- validate_raw：值校验 ----------

def test_布尔的各种写法():
    meta = {"path": "x", "type": "bool"}
    for raw in ("true", "TRUE", "1", "on", "是", " true "):
        assert validate_raw(meta, raw) == "true"
    for raw in ("false", "0", "off", "否", ""):
        assert validate_raw(meta, raw) == "false"
    with pytest.raises(ConfigWriteError):
        validate_raw(meta, "maybe")


def test_数字校验范围():
    meta = {"path": "web.port", "type": "int", "min": 1024, "max": 65535}
    assert validate_raw(meta, "8086") == "8086"
    assert validate_raw(meta, 8086) == "8086"
    with pytest.raises(ConfigWriteError):
        validate_raw(meta, "80")
    with pytest.raises(ConfigWriteError):
        validate_raw(meta, "abc")


def test_字符串一律加引号():
    meta = {"path": "x", "type": "str"}
    assert validate_raw(meta, "m1") == '"m1"'
    # 不加引号会被 yaml 当注释/结构的字符，加引号后都是普通字符
    assert validate_raw(meta, "#x") == '"#x"'
    assert validate_raw(meta, "a: b") == '"a: b"'
    assert validate_raw(meta, "") == '""'


def test_换行注入被拒():
    meta = {"path": "x", "type": "str"}
    for evil in ("a\nllm: 1", "a\r\nx", "a\rb"):
        with pytest.raises(ConfigWriteError):
            validate_raw(meta, evil)


def test_只读键与未登记键都被拒():
    with pytest.raises(ConfigWriteError):
        validate_raw(hub_config.config_meta("llm.api_key"), "sk-other")
    with pytest.raises(ConfigWriteError):
        validate_raw(hub_config.config_meta("llm.modle"), "x")
    assert hub_config.config_meta("llm.api_key")["readonly"] is True
    assert hub_config.config_meta("llm.modle")["readonly"] is True


def test_已登记可编辑键的元数据齐全():
    for path in ("ingest.enabled", "web.port", "llm.model", "logs.rotate.max_mb"):
        m = hub_config.config_meta(path)
        assert not m.get("readonly"), path
        assert m.get("desc"), path
        assert "restart_required" in m, path


# ---------- write_key：落盘 ----------

def _write(tmp_path, text=YAML):
    p = tmp_path / "agentmemhub.yaml"
    # 按字节写：`write_text()` 在 Windows 上会把 `\n` 翻成 `\r\n`，
    # 构造 CRLF 样本时会把 `\r\n` 变成 `\r\r\n`。
    p.write_bytes(text.encode("utf-8"))
    return p


def test_写回只改一行并留备份(tmp_path):
    p = _write(tmp_path)
    res = write_key("web.port", "9090", config_path=p)
    assert res["ok"] and res["changed"]
    assert res["old_raw"] == "8086"
    text = p.read_text(encoding="utf-8")
    assert _leaves(text)["web.port"] == "9090"
    assert _leaves(text)["llm.model"] == '"m1"'      # 别的键没动
    assert "# 面板端口" in text
    bak = tmp_path / "agentmemhub.yaml.bak"
    assert bak.exists() and bak.read_text(encoding="utf-8") == YAML
    assert res["backup"] == str(bak)


def test_值没变就不动文件(tmp_path):
    p = _write(tmp_path)
    before = p.read_text(encoding="utf-8")
    res = write_key("web.port", 8086, config_path=p)
    assert res["changed"] is False
    assert p.read_text(encoding="utf-8") == before


def test_只读键拒绝且文件不变(tmp_path):
    p = _write(tmp_path)
    before = p.read_text(encoding="utf-8")
    with pytest.raises(ConfigWriteError):
        write_key("db_path", '"other.db"', config_path=p)
    assert p.read_text(encoding="utf-8") == before


def test_文件不存在时明确报错(tmp_path):
    with pytest.raises(ConfigWriteError):
        write_key("web.port", "9090", config_path=tmp_path / "nope.yaml")


def test_CRLF文件写回后仍是CRLF(tmp_path):
    p = _write(tmp_path, YAML.replace("\n", "\r\n"))
    write_key("web.port", "9090", config_path=p)
    raw = p.read_bytes().decode("utf-8")
    assert "\r\n" in raw
    assert "\n" not in raw.replace("\r\n", "")


# ---------- insert_subtree / add_model：整段新增（模型注册表的落点）----------
#
# `set_value` 只能换「已有叶子键的值」，注册一个新模型要**整段新增**
# （`rag.models.<id>` 下十个键）。这一组测试守的是"插到哪儿、缩进对不对、
# 其余原文动没动"，以及"写坏就拒写"。

YAML_RAG = """\
# 顶层说明
rag:
  active: m1
  # 模型注册表（原 models.json，已并入本配置）
  models:
    m1:
      path: models/m1
      dim: 512

web:
  port: 8086
"""


def test_insert_subtree_插在分节末尾且不碰别的段():
    new, info = config_doc.insert_subtree(
        YAML_RAG, "rag.models", "m2",
        [("path", "models/m2"), ("dim", "768")], comment="新模型")
    assert info["path"] == "rag.models.m2"
    # 位置：m1 段之后、web 段之前
    assert new.index("m1:") < new.index("m2:") < new.index("web:")
    # 缩进照抄既有子项（4 空格），子键 6 空格
    assert "\n    m2:\n" in new
    assert "\n      path: models/m2\n" in new
    # 注释与分节说明原样保留
    assert "# 顶层说明" in new and "# 模型注册表（原 models.json，已并入本配置）" in new


def test_insert_subtree_保留CRLF():
    crlf = YAML_RAG.replace("\n", "\r\n")
    new, _ = config_doc.insert_subtree(crlf, "rag.models", "m2", [("dim", "768")])
    assert "\r\n" in new
    assert "\n" not in new.replace("\r\n", ""), "混入了裸 LF，会把整篇换行风格改掉"


def test_insert_subtree_父节点不是分节时拒绝():
    with pytest.raises(ValueError, match="不是分节"):
        config_doc.insert_subtree(YAML, "web.port", "x", [("a", "1")])


def test_insert_subtree_找不到父节点时拒绝():
    with pytest.raises(KeyError):
        config_doc.insert_subtree(YAML, "nope.models", "x", [("a", "1")])


def test_insert_subtree_子项名非法时拒绝():
    for bad in ("", "a:b", "-x"):
        with pytest.raises(ValueError):
            config_doc.insert_subtree(YAML_RAG, "rag.models", bad, [("dim", "1")])


def test_model_entry_字段顺序与既有段一致():
    rows = config_write.model_entry(path="models/m1", dim=384, repo="Xenova/bge-small-zh")
    keys = [k for k, _ in rows]
    assert keys[:8] == ["path", "dim", "pooling", "normalize", "quantized",
                        "maxTokens", "language", "queryPrefix"]
    d = dict(rows)
    assert d["queryPrefix"] == '""', "空串必须加引号，否则读回来是 null"
    assert d["family"] == "bge", "家族标签由 repo 尾段推导"
    assert d["source"].startswith("Xenova/bge-small-zh")


def test_add_model_写进yaml且可解析(tmp_path):
    import yaml

    p = tmp_path / "cfg.yaml"
    p.write_bytes(YAML_RAG.encode("utf-8"))
    rows = config_write.model_entry(path="models/m2", dim=768,
                                    repo="Xenova/bge-base", verified="smoke ok")
    res = config_write.add_model("m2", rows, config_path=p,
                                 comment="由脚本自动登记")

    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert cfg["rag"]["models"]["m2"]["dim"] == 768
    assert cfg["rag"]["models"]["m2"]["path"] == "models/m2"
    assert cfg["rag"]["models"]["m2"]["family"] == "bge"
    assert cfg["rag"]["models"]["m1"]["dim"] == 512, "既有模型段不能被动到"
    assert cfg["web"]["port"] == 8086
    assert res["added"] == "m2"
    # 注释仍在、留了备份
    assert "# 模型注册表（原 models.json，已并入本配置）" in p.read_text(encoding="utf-8")
    assert (tmp_path / "cfg.yaml.bak").exists()


def test_add_model_重复注册拒绝且文件不变(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_bytes(YAML_RAG.encode("utf-8"))
    before = p.read_bytes()
    rows = config_write.model_entry(path="models/m1", dim=999, repo="x/y")
    with pytest.raises(ConfigWriteError, match="已存在"):
        config_write.add_model("m1", rows, config_path=p)
    assert p.read_bytes() == before, "拒写时不能动文件"


def test_add_model_非法id拒绝(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_bytes(YAML_RAG.encode("utf-8"))
    for bad in ("", "a b", "a:b", "../evil", "-x"):
        with pytest.raises(ConfigWriteError, match="不合法"):
            config_write.add_model(bad, [("dim", "1")], config_path=p)


def test_add_model_文件不存在报错(tmp_path):
    with pytest.raises(ConfigWriteError, match="不存在"):
        config_write.add_model("m2", [("dim", "1")],
                               config_path=tmp_path / "nope.yaml")


# ---------- 审计：四种结局都留痕，密钥永不进日志（2026-12-14）----------
#
# 起因（面板实测）：写回能改端口 / 数据目录 / LLM 端点，而面板没有鉴权，
# 却**一条日志都不写**，只有一份会被下次覆盖的 `.bak` —— 事后无从追查。

def _audit_entries(name: str = "web") -> list[dict]:
    p = logs.log_dir() / ("%s.log" % name)
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()
            if ln.strip()]


def test_写回成功留一条审计(tmp_path):
    p = _write(tmp_path)
    write_key("web.port", "9090", config_path=p)
    es = _audit_entries()
    assert len(es) == 1
    e = es[0]
    assert e["event"] == "config_change"
    assert e["path"] == "web.port"
    assert (e["old_raw"], e["new_raw"]) == ("8086", "9090")
    assert e["file"] == str(p)
    assert e["backup"] == str(tmp_path / "agentmemhub.yaml.bak")
    assert e["level"] == "info"
    for k in ("ts", "level", "module", "line", "msg"):     # 标准头五项
        assert e.get(k) not in (None, ""), k
    assert "8086 -> 9090" in e["msg"]


def test_值未变也留一条审计(tmp_path):
    p = _write(tmp_path)
    write_key("web.port", 8086, config_path=p)
    assert [e["event"] for e in _audit_entries()] == ["config_change_noop"]


def test_被拒的尝试留痕且密钥打码(tmp_path):
    p = _write(tmp_path)
    with pytest.raises(ConfigWriteError):
        write_key("llm.api_key", "sk-test-redaction-value", config_path=p)
    es = _audit_entries()
    assert len(es) == 1
    e = es[0]
    assert e["event"] == "config_change_rejected"
    assert e["level"] == "warn"
    assert e["raw"] == "***"
    raw = (logs.log_dir() / "web.log").read_text(encoding="utf-8")
    assert "sk-test-redaction-value" not in raw, "密钥不得进日志"


def test_自检失败留一条error(tmp_path):
    p = _write(tmp_path)
    # 用只读键走不到自检；这里直接打补丁制造"写盘前自检失败"。
    monkey = config_write._self_check
    try:
        config_write._self_check = lambda *a, **k: (_ for _ in ()).throw(
            ConfigWriteError("模拟自检失败"))
        with pytest.raises(ConfigWriteError, match="模拟自检失败"):
            write_key("web.port", "9090", config_path=p)
    finally:
        config_write._self_check = monkey
    es = _audit_entries()
    assert [e["event"] for e in es] == ["config_change_failed"]
    assert es[0]["level"] == "error"
    assert p.read_text(encoding="utf-8") == YAML     # 文件一个字节没动


def test_cli来源进cli日志(tmp_path):
    p = _write(tmp_path)
    write_key("web.port", "9091", config_path=p, source="cli")
    assert _audit_entries("web") == []
    assert [e["event"] for e in _audit_entries("cli")] == ["config_change"]


def test_add_model留审计(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_bytes(YAML_RAG.encode("utf-8"))
    rows = config_write.model_entry(path="models/m2", dim=768, repo="Xenova/bge-base")
    config_write.add_model("m2", rows, config_path=p)
    es = _audit_entries("cli")
    assert [e["event"] for e in es] == ["config_model_added"]
    assert es[0]["path"] == "rag.models.m2"


def test_add_model重复注册留下被拒痕迹(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_bytes(YAML_RAG.encode("utf-8"))
    with pytest.raises(ConfigWriteError):
        config_write.add_model("m1", [("dim", "1")], config_path=p)
    assert [e["event"] for e in _audit_entries("cli")] == ["config_model_rejected"]


def test_面板确认框用真实备份名():
    """回归锁：确认框曾把备份名写死成 `agentmemhub.yaml.bak`，换配置文件就指错。"""
    html = (Path(__file__).resolve().parents[1] / "agentmemhub" / "web" /
            "static" / "index.html").read_text(encoding="utf-8")
    assert "原文件备份为 agentmemhub.yaml.bak" not in html
    assert "cfgBase}.bak" in html
    assert "(CFG.data || {}).file" in html
