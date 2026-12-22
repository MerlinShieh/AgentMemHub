# -*- coding: utf-8 -*-
"""可写数据路径的单一解析入口。

此前索引库有两条“生效路径”：

- ``rag_bridge.settings()`` 认 yaml 的 ``data_dir``；
- ``rag.load_settings()`` 无显式 root 时只认环境变量，回落项目 ``database/``。

于是设置 ``AGENTMEMHUB_CONFIG`` 指向 slim 配置后，生命周期、快照、待更新、
投喂投影仍可能读写生产索引库。所有默认索引库路径都必须经过这里，显式传入
沙箱路径的底层测试不受影响。
"""
from __future__ import annotations

from pathlib import Path


def active_data_dir() -> Path:
    """当前生效的数据根目录：环境变量 > 当前 yaml > 项目默认。"""
    from agentmemhub import config as hub_config

    return Path(hub_config.config().data_dir).resolve()


def index_db(data_dir: Path | str | None = None) -> Path:
    """索引库位置；给了数据根就只在该目录下解析，不再回退默认目录。"""
    root = Path(data_dir).resolve() if data_dir else active_data_dir()
    return root / "session_rag.db"
