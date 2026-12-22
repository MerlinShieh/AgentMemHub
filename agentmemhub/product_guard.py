"""真实 wiki 产物目录的**沙箱熔断**。

`tests/` 里所有涉及 wiki 编译的用例都应当把产物写进 `tmp_path`。但"记得传 tmp"
是一条**隐式约定** —— 而 AGENTS.md 记录的 2026-09-26 事故正是这类约定失效：
一个逃逸的 daemon 线程用**测试沙箱的 tmp 库**跑了"全量更新"，把真实 `out_l1`
从 224 页删到 25 页、`manifest_l1.n_inputs` 从 1804 覆盖成 8。

产物是**花钱跑出来的**（上次全量 L2 约 ¥6.57，L1+L2 增量约 ¥26），重建代价极高，
所以与 `wiki_triggers._targets()` / `batch_client` / `notify.pushplus_send()` 同源：
**在落盘入口兜死**，让"忘记传 tmp"表现为**响亮失败**，而不是静默改写真实产物。

判据：沙箱生效（`AGENTMEMHUB_TEST_SANDBOX=1`，由 `conftest` 的 session 级
autouse 夹具置位、子进程继承）**且**目标路径落在 `PROJECT_ROOT/exports` 内
（含 `exports` 本身）→ 抛 `RuntimeError`。CLI / 面板 / MCP 不是沙箱，完全不受影响。

注意 `exports/` 之外的路径**一律放行** —— 包括 `tmp_path`、以及用户自己指定的
任意产物目录（本模块不负责"产物该放哪"，只管"测试别写真实的那个"）。
"""
from __future__ import annotations

import os
from pathlib import Path

#: 与 `logs.SANDBOX_ENV` / `wiki_triggers.SANDBOX_ENV` / `batch_client.SANDBOX_ENV` 同一个变量
SANDBOX_ENV = "AGENTMEMHUB_TEST_SANDBOX"


def sandboxed() -> bool:
    """当前进程是否处于测试沙箱（`conftest` 的 autouse 夹具置位）。"""
    return os.environ.get(SANDBOX_ENV) == "1"


def project_root() -> Path:
    """项目根（本模块位于 `<root>/agentmemhub/`）。"""
    return Path(__file__).resolve().parent.parent


def products_root() -> Path:
    """真实产物的父目录：`<root>/exports`。"""
    return project_root() / "exports"


def in_real_products(path: Path | str) -> bool:
    """目标路径是否落在真实的 `exports/` 下（含 `exports` 本身）。"""
    try:
        p = Path(path).resolve()
    except (OSError, ValueError):
        # 路径无法归一化时按"不是真实产物"放行：本模块只做额外保护，
        # 不该因为一个怪路径把正常编译拦下来。
        return False
    root = products_root().resolve()
    return p == root or root in p.parents


def guard(path: Path | str, what: str = "wiki 产物目录") -> None:
    """沙箱模式下禁止写真实产物目录；非沙箱不受影响。

    Args:
        path: 即将写入的目录（L1 页目录 / L2 域根 / 单个域目录均可）。
        what: 报错时给用户看的对象名，例如 "L1 产物目录"。

    Raises:
        RuntimeError: 沙箱生效且 `path` 落在 `exports/` 内。
    """
    if not sandboxed() or not in_real_products(path):
        return
    raise RuntimeError(
        "测试沙箱禁止写真实 %s：%s\n"
        "测试请把产物指向 tmp_path；确需写真实产物请用 CLI（`wiki --action update`）"
        "或面板的 wiki 运维视图。" % (what, path)
    )
