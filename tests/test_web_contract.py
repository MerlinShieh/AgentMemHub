"""前后端契约的静态守卫（2026-12-08 审计修复）。

这三条都属于「点下去没反应/显示成功但失败」的静默失效：
参数名不匹配（后端静默忽略）、判断字段不存在（恒走成功分支）、
把没有检查点的任务标成可取消（取消无效且终态说谎）。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "agentmemhub" / "web" / "static" / "index.html"
APP = ROOT / "agentmemhub" / "web" / "app.py"


def test_会话筛选参数名与后端一致():
    """后端参数是 `workspace`（单数）；写成 `workspaces` 会被 FastAPI 静默忽略。

    表现为：勾选工作空间后列表一条都没被筛掉，而界面照常显示"已选 N 个"。
    """
    html = HTML.read_text(encoding="utf-8")
    assert "params.set('workspaces'" not in html, "参数名必须与后端一致（单数）"
    assert "params.set('workspace'" in html


def test_待更新删除与恢复按error判失败():
    """`wiki_pending.drop/restore` 的返回**没有** `ok` 键，只有 `{error}` 或计数字段。

    旧判断 `d.ok === false` 恒为 false ⇒ 任何失败都显示"已处理 N 条"，
    且 N 用的是本地勾选数而不是真删掉的数。
    """
    html = HTML.read_text(encoding="utf-8")
    assert "d.ok === false ? ('未处理：'" not in html, "不能再用不存在的 ok 字段"
    assert "d.ok === false ? ('未恢复：'" not in html
    assert "d && d.error ? ('未处理：'" in html
    assert "d && d.error ? ('未恢复：'" in html
    # 提示里的条数应取后端的真实计数
    assert "d.dropped" in html and "d.restored" in html


def test_无检查点的长任务不假装可取消():
    """`tasks.submit` 默认 cancelable=True，但取消要靠 fn 自己查 `should_stop()`。

    ingest/push/score/clean/exclude/distill/rebuild/wiki-retry 的 fn 里一次都没
    读过 meta ⇒ 取消无效，且**跑完也会被标成「已取消·未跑完」**（前端还因此
    不刷新列表）。它们必须走 `_submit_no_cancel`（cancelable=False）。
    `/api/wiki/update` 有四个检查点，保留可取消。
    """
    src = APP.read_text(encoding="utf-8")
    assert "def _submit_no_cancel(" in src
    n = src.count("_submit_no_cancel(name, _logged_task")
    assert n == 8, f"应有 8 个无检查点的 admin 任务走 _submit_no_cancel，实际 {n}"
    assert "tasks.submit(name, _logged_task(name, _run), timeout_s=7200)" in src, \
        "wiki.update 有检查点，必须保持可取消"
