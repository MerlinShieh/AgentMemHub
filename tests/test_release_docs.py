"""发布文档守卫：版本号、CLI 指南与 MCP 工具清单不能和代码漂移。"""
from __future__ import annotations

import re
from pathlib import Path

import agentmemhub
from agentmemhub import mcp_server
from agentmemhub.cli import build_parser
from agentmemhub.web.app import create_app


ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_发布版本号在包_MCP_Web_与_pyproject_一致(tmp_path):
    pyproject = _read("pyproject.toml")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    assert m is not None
    expected = m.group(1)
    assert expected == agentmemhub.__version__
    assert mcp_server.SERVER_INFO["version"] == expected
    app = create_app(tmp_path / "agentmemhub.db")
    assert app.version == expected


def test_README_命令行列出全部真实子命令且不含已删除写法():
    parser = build_parser()
    sub = next(a for a in parser._actions if a.dest == "command")
    readme = _read("README.md")
    start = readme.index("## 命令行")
    end = readme.index("## 增量同步架构", start)
    section = readme[start:end]
    for name in sub.choices:
        assert re.search(rf"`{re.escape(name)}(?:[\s`\[]|$)", section), \
            f"README 命令行缺少子命令 {name}（增删命令时同步指南）"
    for stale in ("--mode rebuild", "agentmemhub reembed", "首次必跑"):
        assert stale not in section, f"README 仍含已过时的命令写法：{stale}"
    assert "uv run python -m agentmemhub.rag.cli reembed --model" in section


def test_MCP_文档列全八个工具且不再承诺自动评分():
    api = _read("docs/API.md")
    names = {t["name"] for t in mcp_server._TOOLS}
    assert names == {
        "memory_search", "memory_recent", "memory_stats", "memory_save",
        "memory_score", "feed_add", "feed_list", "feed_status",
    }
    for name in names:
        assert f"`{name}`" in api, f"docs/API.md 缺少 MCP 工具 {name}"
    score = next(t for t in mcp_server._TOOLS if t["name"] == "memory_score")
    assert "写后即评" not in score["description"]
    assert "按需" in score["description"]


def test_建立索引提示在采集默认关闭时仍可执行():
    hint = mcp_server._engine_hint()
    assert "记忆索引不可用" in hint
    assert "memory_save" in hint
    assert "ingest.enabled" in hint
    assert "首次使用先跑" not in hint


def test_发布文档与设置页不再含已核实的错误契约():
    readme = _read("README.md")
    api = _read("docs/API.md")
    arch = _read("ARCHITECTURE.md")
    # 4.0 关键行为：采集默认关闭、rebuild 仅 repair、权重不含 0、排除无 CLI/MCP 入口
    assert "默认 `ingest.enabled: false`" in readme
    assert "`mode=rebuild` 会 422" in api
    assert "`V` 须在 `(0,1]`" in readme
    assert "CLI/MCP 也不提供入口" in readme
    assert "（CLI/MCP 可用）" not in readme
    panel = _read("docs/modules/panel.md")
    assert "三条路由 + CLI/MCP" not in panel
    assert "1686 项通过" not in readme and "99 个测试文件" not in readme
    assert "后端开关" not in readme
    assert "unit_vectors" not in arch and "vec_<model>" in arch
    # 配置页的 db_path 说明必须指向采集库，而非索引库
    from agentmemhub.config import config_meta
    desc = config_meta("db_path")["desc"]
    assert "采集库" in desc and "session_rag.db" in desc
    # 帮助文案也必须与拒绝 0 / 全量重嵌的真实入口一致
    parser = build_parser()
    subs = next(a for a in parser._actions if a.dest == "command").choices
    weight_help = " ".join(subs["weight"].format_help().split())
    assert "(0,1]" in weight_help and "0 会拒绝" in weight_help
    rebuild_help = " ".join(subs["rebuild"].format_help().split())
    assert "python -m agentmemhub.rag.cli reembed --model" in rebuild_help
