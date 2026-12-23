"""AgentMemHub Web — FastAPI 应用。

只读为主的管理面：统计/筛选/分页列表/单会话事件流按需加载；
管理操作仅限删除会话与改标题（显式接口，事务级联）。

启动：python -m agentmemhub serve --port 8086 --open
"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel

from agentmemhub.store import Store

# ⚠️ **`UploadFile` 必须在这里（模块顶层）导入**，不能像其它 fastapi 名字那样写在
# `create_app()` 里面：app.py 启用了 `from __future__ import annotations`，
# 路由函数的**类型注解是字符串**，FastAPI 从**模块全局命名空间**解析它 ——
# 函数内 import 解析不到，会抛
# `PydanticUserError: TypeAdapter[Annotated[ForwardRef('UploadFile')…]] is not fully defined`。
# （2026-10-15 加 `/api/feed/upload` 时实测撞上，正是第 25 行那条警告说的情形。）
from fastapi import UploadFile  # noqa: F401

# ---- 截断规则（与静态快照流水线口径一致，防止巨大 payload）----
_CAP_CONTENT = 320
_CAP_OUTPUT = 200
_CAP_REASONING = 200
_CAP_DIFF = 400
_MAX_EVENTS = 100          # 单会话最多下发的事件条数
_HEAD_EVENTS = 88          # 截断时保留前 N 条

# 配置里这些键的值**永不出现在 HTTP 响应里**（`GET /api/config` 服务端脱敏）。
# 与 `config_write._SECRET_PATH_RE` 同一口径：前端已经按路径打码，但明文只要
# 还在响应体里就等于没有脱敏（浏览器插件 / 开发者工具 / 抓包都能看到）。
# 词边界：不能因为 `maxTokens` 里含有 token 就把模型参数 512 也打成 ***。
_CONFIG_SECRET_RE = re.compile(
    r"(?<![a-z])(api_key|token|secret|password|passwd|access_key)(?![a-z])", re.I)
_CONFIG_MASK = "***"


def _mask_secret_path(path: str) -> bool:
    return bool(_CONFIG_SECRET_RE.search(str(path or "")))


def _redact_config_view(d: dict) -> dict:
    """把 `GET /api/config` 响应里的敏感值换成占位符（原地修改后返回）。

    覆盖 `entries`、`drift` 的 `missing` / `obsolete` / `changed` 与
    `env_overrides[].value` —— 体检值是**对比 example 的原文**，此前前端靠
    `cfgMask(path, …)` 打码，但服务端响应里仍然是真密钥。
    """
    for e in d.get("entries") or []:
        if _mask_secret_path(e.get("path")) and e.get("value_raw") not in ("", None):
            e["value_raw"] = _CONFIG_MASK
            e["masked"] = True
    dr = d.get("drift") or {}
    for key in ("missing", "obsolete"):
        for e in dr.get(key) or []:
            if _mask_secret_path(e.get("path")) and e.get("value_raw") not in ("", None):
                e["value_raw"] = _CONFIG_MASK
                e["masked"] = True
    for e in dr.get("changed") or []:
        if _mask_secret_path(e.get("path")):
            for k in ("local_raw", "example_raw"):
                if e.get(k) not in ("", None):
                    e[k] = _CONFIG_MASK
            e["masked"] = True
    for o in d.get("env_overrides") or []:
        if _mask_secret_path(o.get("path")) and o.get("value") not in ("", None):
            o["value"] = _CONFIG_MASK
            o["masked"] = True
    return d

# 注意：必须定义在模块顶层 —— app.py 启用了 `from __future__ import annotations`，
# FastAPI 从模块全局命名空间解析类型注解；嵌套在工厂函数内的类会解析失败，
# 导致该 body 参数被当作必需的查询参数（422 missing body）。


class TitleIn(BaseModel):
    title: str


class ExclusionIn(BaseModel):
    """R6 记忆排除：turn_key 省略/空 = 整会话排除。

    sync_peers=True 时，同一 turn_key 在其他源/会话的副本一并排除
    （同一段对话常被多个 Agent 各自采集，避免漏网副本仍被召回）。
    """
    turn_key: str = ""
    note: str = ""
    sync_peers: bool = False


class ExclusionItem(BaseModel):
    source: str
    id: str


class ExclusionBatchIn(BaseModel):
    """批量排除：items=[{source,id}]；turn_key 空 = 整会话。"""
    items: list[ExclusionItem] = []
    turn_key: str = ""


_SORTABLE = {
    "updated": "updated_at", "created": "created_at",
    "events": "event_count", "title": "title",
}


# ---- 外部投喂（feed）用的请求模型 ----
# ⚠️ 必须定义在**模块顶层**（见上面第 25 行的说明）：app.py 启用了
# `from __future__ import annotations`，FastAPI 从模块全局命名空间解析类型注解，
# 嵌套在工厂函数里的模型会让 body 参数被当成必需查询参数（422 missing body）。


class FeedAddIn(BaseModel):
    """投喂一项。**四种输入形态**（2026-10-15 用户要求明确区分"传的是二进制 / 路径 / 链接"，
    2026-10-16 补上第四种 `text`）：

    · `input="path"` —— `value` 是**服务器本机**文件路径（转换器自己去 open/read）；
    · `input="data"` —— `value` 是**二进制内容**，已由调用方读好（`open(p,"rb").read()`）。
      JSON 装不下裸字节，所以要么 `encoding="base64"` 传 base64，要么直接用
      `POST /api/feed/upload` 走 multipart。**此形态必须给 `filename`** ——
      扩展名是判格式与认领转换器的依据，裸字节没有名字；
    · `input="url"` —— `value` 是网页链接（取回层出网抓）；
    · `input="text"` —— `value` 直接是**正文**（粘一段内容），`filename` 兼作标题。
      与 CLI 的 `feed add --stdin` 等价；单列它是为了让 HTTP / MCP 两条入口
      不必各自去 base64 硬凑一条"字符串 → 字节"的路。
    """
    input: str = "path"
    value: str = ""
    filename: str = ""
    encoding: str = ""          # "" | "base64"
    kind: str = ""
    force: bool = False
    dry_run: bool = False


class FeedBatchIn(BaseModel):
    """批量投喂。`roots` 是目录/文件（**按格式白名单筛**），`paths` 是显式清单。"""
    roots: list[str] = []
    paths: list[str] = []
    recursive: bool = True
    force: bool = False
    dry_run: bool = False
    limit: int = 0


class FeedFormatsIn(BaseModel):
    """调整允许投喂的格式。

    `exts=None`（不传）= **清除运行时覆盖**，回到 yaml / 转换器默认。
    想临时只放开某几种就传具体清单（如 `[".pdf", ".docx"]`）。
    """
    exts: Optional[list[str]] = None


class FeedIdIn(BaseModel):
    doc_id: str = ""
    purge: bool = False


class ConfigPutIn(BaseModel):
    """写回一个配置键（`PUT /api/config`）。

    `path` 是 yaml 里的点分路径（与 `GET /api/config` 的 `entries[].path` 一致）；
    `value` 用 `Any` 而不是 `str`：面板的开关会传 `true/false`、数字框会传
    数字，服务端统一在 `config_write.validate_raw` 里规范化 —— 让调用方
    不必先把所有东西转成字符串（那种地方最容易出现 `"false"` 被当成真值）。
    """
    path: str
    value: Any = None


class MemoryExpireIn(BaseModel):
    """改一条记忆的过期时间（`POST /api/memories/{mid}/expire`）。

    `action="clear"` 取消过期（`expires_at = NULL`）—— 到期本来就只影响
    召回与 wiki 编译输入，账本一行不删，所以"取消"不涉及任何数据恢复；
    `action="renew"` 从**当前时刻**起续 `days` 天，刻意不叠加在旧到期时间上：
    一条早就过期的记忆若按旧时间叠加，续完可能仍是过去时间（用户会以为
    按钮没生效）。
    """
    action: str = "clear"
    days: int = 0


class MemoryWriteIn(BaseModel):
    """网页直接写入一条记忆（`POST /api/memories`）。

    `source` 两种写入方式：
    - `mcp`：与 MCP `memory_save` 同一条路径 —— 召回 units + 蒸馏账本
      （可带 type/topic/TTL，可被 wiki 编译），`model` 记为 `memory_save(web)`；
    - `manual`：只写召回 units（`source='memory'`），列表里显示「手动写入」，
      不进蒸馏账本、不参与 wiki 编译。
    """
    content: str
    source: str = "manual"
    importance: str = "normal"
    type: str = "fact"
    topic: str = ""
    tags: list[str] = []
    ttl_days: int = 0


def _exclusions_map(store) -> dict:
    """全库排除态映射：(source, id) → {"whole": bool, "turns": int}。

    列表页据此给会话行打「整会话排除（红）/ 部分轮次排除（橙）」标记。
    """
    m: dict = {}
    try:
        for r in store.list_exclusions():
            k = (r["source"], r["conversation_id"])
            e = m.setdefault(k, {"whole": False, "turns": 0})
            if r["turn_key"]:
                e["turns"] += 1
            else:
                e["whole"] = True
    except Exception:
        return {}
    return m


def _index_counts(source: str, cid: str,
                  turn_keys: Optional[list[str]] = None,
                  whole: bool = False) -> tuple[int, int]:
    """(该会话当前已入库单元数, 被排除轮次影响过的单元数)。

    用于面板展示「已写入 N 条 / 已排除影响 M 条」；旧回退后端返回 (0, 0)。
    turn_keys/whole 由调用方从采集库的排除表读出后传入（排除表在采集库，
    索引库里没有它）。
    """
    try:
        from agentmemhub import engine_api
        if not engine_api._backend_is_rag():
            return 0, 0
        import sqlite3

        from agentmemhub import rag_bridge
        db = rag_bridge.settings().index_db
        conn = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
        try:
            indexed = conn.execute(
                "SELECT COUNT(*) FROM units WHERE source=? AND conversation_id=?",
                (source, cid)).fetchone()[0]
            if whole:
                return indexed, indexed          # 整会话排除：全部已移除
            turns = [t for t in (turn_keys or []) if t]
            if not turns:
                return indexed, 0
            marks = ",".join("?" * len(turns))
            removed = conn.execute(
                f"SELECT COUNT(*) FROM units WHERE source=? AND conversation_id=?"
                f" AND turn_key IN ({marks})", [source, cid] + turns).fetchone()[0]
            return indexed, removed
        finally:
            conn.close()
    except Exception:
        return 0, 0


def _purge_index(source: str, cid: str, turn_key: str | None = None) -> int:
    """索引库级联清理（R6）：会话删除/排除后同步移除派生记忆。

    直接删 units+vec+FTS；旧回退后端无本地索引，返回 0。
    失败不抛（面板操作不该因索引异常而整体失败），仅记日志。
    """
    try:
        from agentmemhub import engine_api
        if not engine_api._backend_is_rag():
            return 0
        from agentmemhub import rag_bridge
        from agentmemhub.rag.ingest import (
            delete_units_for_conversation, delete_units_for_turn, open_index)

        conn = open_index(rag_bridge.settings().index_db)
        try:
            if turn_key:
                return delete_units_for_turn(conn, source, cid, turn_key)
            return delete_units_for_conversation(conn, source, cid)
        finally:
            conn.close()
    except Exception:
        try:
            from agentmemhub import logs
            logs.record(f"索引清理失败 {source}/{cid} turn={turn_key or '-'}",
                        level="error", actor="web")
        except Exception:
            pass
        return 0


def _clip(v: Any, n: int) -> Optional[str]:
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= n else s[:n] + "…"


def _workspace_of(cwd: Optional[str]) -> str:
    if not cwd:
        return "(unknown)"
    return cwd.rstrip("\\/").rsplit("\\", 1)[-1].rsplit("/", 1)[-1] or "(unknown)"


class _DualWriter:
    """同时把输出写入 StringIO（终态文本）与 emit 回调（实时逐行，前端/日志可见）。"""

    def __init__(self, emit):
        import io
        self._sink = io.StringIO()
        self._emit = emit
        self._buf = ""

    def write(self, s: str) -> int:
        self._sink.write(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            try:
                self._emit(line)
            except Exception:
                pass
        return len(s)

    def flush(self) -> None:
        # 无换行收尾的残留输出也作为一行发出（否则 tasks output 缺尾部）
        if self._buf:
            try:
                self._emit(self._buf.rstrip("\n"))
            except Exception:
                pass
            self._buf = ""

    def getvalue(self) -> str:
        return self._sink.getvalue()


def _emit_task(fn) -> Any:
    """把同步任务包装成 fn(emit, meta)（tasks.submit 契约）：实时流 + 终态文本。"""
    from contextlib import redirect_stdout

    def _do(emit, meta) -> str:
        w = _DualWriter(emit)
        with redirect_stdout(w):
            fn()
        return w.getvalue()
    return _do


def _run_ingest_fn(cli, adapters, sources: Optional[list[str]], signature: str,
                   full: bool = False):
    """「提取会话」后台动作：按来源列表提取入库（`sources` 空 = 全部来源）。

    旧签名只收一个 `source` 字符串（""=全部）；现在「记忆操作·提取会话」页可以
    多选来源，并带 `full`（整源重扫，忽略会话级增量）。两者最终都落到
    `cli.run_ingest(sources, signature=..., full=...)`。
    """
    picked = [str(s).strip() for s in (sources or []) if str(s).strip()]

    def _run() -> None:
        targets = picked or [a.source for a in adapters.all_adapters()]
        cli.run_ingest(targets, signature=signature, full=bool(full))
    return _emit_task(_run)


def _run_push_fn(cli, source: str):
    """看板「推送记忆」后台动作：会话轨迹由向量化直采源库（push 语义 = 向量化）。

    `source` 保留在签名里仅为兼容调用方——直采是全量 keyset 增量，不按 source 分批。
    """
    def _run() -> None:
        cli._vectorize_stage(stdout=print)
    return _emit_task(_run)


def _run_score_fn(cli, limit: int, dry_run: bool):
    """看板「自动评分」后台动作（tasks.submit 的 fn(emit, meta) 契约）。

    增量优先（run_score_incremental）：pending_score 队列非空只评队列（定点读，
    零全量枚举）；队列空则全量扫描未评（先筛 id 再定点读，无逐条跳过刷屏）。
    面板不逐条刷评估行（进度条/百分比展示）：逐条进度经 on_progress 结构化
    写入 job.progress（前端进度条），output 只留结束汇总。
    """
    from contextlib import redirect_stdout

    from agentmemhub.scoring import run_score_incremental
    from agentmemhub.web import tasks

    def _do(emit, meta) -> str:
        w = _DualWriter(emit)
        last_done = [0]

        def on_progress(done: int, total: int) -> None:
            # 每条都更新（前端自算百分比平滑推进；终态 100% 由下方 set 兜底）
            if done == last_done[0]:
                return
            last_done[0] = done
            tasks.set_progress(meta["id"], {
                "done": done, "total": total,
                "pct": int(done * 100 / total) if total else 0,
                "label": "评分"})

        with redirect_stdout(w):
            r = run_score_incremental(base_url="", limit=limit, dry_run=dry_run,
                                      workers=4, on_progress=on_progress)
            tasks.set_progress(meta["id"], {
                "done": r["evaluated"], "total": r["evaluated"],
                "pct": 100 if not r["errors"] else 99, "label": "评分"})
            print(f"评分完成[{r.get('mode', '?')}]: evaluated={r['evaluated']} "
                  f"skipped={r['skipped']} "
                  f"positive={r['positive']} neutral={r['neutral']} "
                  f"negative={r['negative']} errors={r['errors']}"
                  + ("（dry-run，未写入）" if r["dryRun"] else ""))
        return w.getvalue()
    return _do


def _run_distill_fn(source: str, limit: int, dry_run: bool):
    """看板「蒸馏记忆」后台动作：切片 → LLM 提炼 → 同会话合并 → 去重投影。

    run_distill 的 on_progress 本就是逐行文本，直接接到 emit（无需 redirect_stdout）。
    """
    def _do(emit, meta) -> str:
        from agentmemhub import rag_bridge
        from agentmemhub.distill import run_distill
        r = run_distill(rag_bridge.settings(), source=source, limit=limit,
                        dry_run=dry_run, on_progress=emit)
        if r.get("error"):
            msg = f"蒸馏未执行：{r['error']}"
        else:
            msg = (
                f"会话 {r['conversations']} 个 · 切片 {r['slices']} 片"
                f"（幂等跳过 {r['skipped_done']} / 失败 {r['failed']}）\n"
                f"产出记忆 {r['memories_new']} 条 · 合并沉淀 {r['merged']} 个会话"
                f"（失败 {r['merge_failed']}）\n"
                f"投影 {r['projected']} 条 · 相似打标 {r['similar']} · "
                f"判重丢弃 {r['duplicate']}\n"
                f"脱敏 {r['sanitized']} 条 · 丢弃空壳 {r['dropped']} 条\n"
                f"耗时 {r['seconds']}s · 模型 {r['model']}"
                + ("（dry-run：未落库）" if r.get("dry_run") else ""))
        emit("\n" + msg)          # tasks.submit 不使用返回值，汇总必须走 emit
        return msg
    return _do


def _run_exclude_fn(items, turn_key: str = ""):
    """看板「批量排除记忆」后台动作：逐会话落标记 + 清索引（幂等）。"""
    from agentmemhub.store import Store

    def _run() -> None:
        st = Store()
        try:
            total_removed = 0
            for it in items:
                src, cid = it.source, it.id
                created = st.add_exclusion(src, cid, turn_key)
                removed = _purge_index(src, cid, turn_key or None)
                total_removed += removed
                print(f"[{src}] {cid} → 排除"
                      f"{'（整会话）' if not turn_key else '（轮次）'} "
                      f"{'新增' if created else '已存在'}，清理索引 {removed} 条")
            print(f"完成：{len(items)} 个会话，共清理索引 {total_removed} 条")
        finally:
            st.close()
    return _emit_task(_run)


def _run_clean_fn(cli, source: str):
    """看板「清洗数据」后台动作：先打印各源统计再执行删除（重建 FTS/计数）。"""
    from agentmemhub.store import Store

    def _run() -> None:
        store = Store()
        try:
            cli.run_clean(store, source=source or None, apply=True)
        finally:
            store.close()
    return _emit_task(_run)


def _run_rebuild_fn(mode: str):
    """看板「补向量」后台动作：内置引擎补嵌（逐轮进度）。"""
    from agentmemhub import rag_bridge

    def _run() -> None:
        r = rag_bridge.rebuild_embeddings(mode=mode,
                                          on_progress=lambda s: print(s))
        print(f"补向量完成({mode}): {r}")
    return _emit_task(_run)


def _run_wiki_retry_fn(out: str, stage: str, src: str, workers: int):
    """看板「LLM Wiki 补跑」后台动作：只重跑失败清单里未解决的项。

    与服务层 `agentmemhub.wiki` 共用同一份实现 —— CLI、面板、脚本三条入口
    走的是同一个补跑逻辑，不各写一份。
    """
    import json as _json

    from agentmemhub import wiki

    def _run(emit, _meta) -> str:
        def prog(line: str) -> None:
            emit(str(line))

        if stage == "l1":
            r = wiki.retry_failed(stage="l1", out_dir=out, workers=workers,
                                  on_progress=prog)
        elif stage == "l2":
            r = wiki.retry_failed(stage="l2", out_dir=out, src=src,
                                  workers=workers, on_progress=prog)
        else:
            r = wiki.retry_all(out_dir=out, src=src, workers=workers,
                               on_progress=prog)
        emit(_json.dumps(r, ensure_ascii=False, default=str))
        return "补跑结束：%s" % r

    return _run


def _wiki_out_guard(p: str, key: str) -> str:
    """wiki 产物目录必须落在配置的 `wiki.out_l1` / `wiki.out_l2` 同根之下。

    `wiki.update()` 会往这两个目录写 L1/L2 页与编译清单；网关层若原样透传，
    任意路径都能被写（`?l1=C:\\Windows`）。配置值是唯一可信来源 ——
    真要换目录试跑请走 CLI，不要在 HTTP 上开这个口子。
    """
    from pathlib import Path

    from fastapi import HTTPException

    from agentmemhub.config import config as _cfg

    raw = str(p or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail=f"{key} 不能为空")
    cfg_val = str((_cfg().wiki or {}).get(key) or "").strip()
    if not cfg_val:
        return raw                        # 没配就不设限（保持旧行为）
    root = Path(cfg_val).resolve().parent
    target = Path(raw).resolve()
    try:
        target.relative_to(root)          # 正常情形：与配置同根
        return raw
    except ValueError:
        pass
    # 相对路径允许（落在当前工作目录下，`wiki.update` 自己会建）；但它
    # resolve 后仍必须在本进程 CWD 之内 —— `../../etc` 这类逃逸照样拒。
    if not Path(raw).is_absolute():
        try:
            target.relative_to(Path.cwd().resolve())
            return raw
        except ValueError:
            pass
    from agentmemhub import logs
    logs.record(f"拒绝 wiki 产物目录：{key}={raw} 不在 {root} 之下", level="warn")
    raise HTTPException(
        status_code=400,
        detail=f"{key} 必须落在 {root} 之下（实际收到：{raw}）") from None


def _wiki_out_guard_any(p: str) -> str:
    """允许落在**任一已配置的** wiki 产物根下（`out_l1` / `out_l2`）。

    failures / retry 的 `out` 不分 L1/L2；align 还有 `l1` / `l2` 两个参数。
    不能直接拿某个 key 的未配置分支去套 —— 那个分支是「没配就不设限」。
    """
    from fastapi import HTTPException

    from agentmemhub.config import config as _cfg

    raw = str(p or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="out 不能为空")
    wiki = _cfg().wiki or {}
    keys = [k for k in ("out_l1", "out_l2")
            if str(wiki.get(k) or "").strip()]
    if not keys:
        return raw
    last = None
    for key in keys:
        try:
            return _wiki_out_guard(raw, key)
        except HTTPException as e:
            last = e
    raise last


def _wiki_db_guard(db: str) -> str:
    """align 的 `db` 只允许读配置的数据目录下的库（不让人按路径猜库）。"""
    from fastapi import HTTPException

    from agentmemhub.config import config as _cfg

    raw = str(db or "").strip()
    if not raw:
        return raw
    roots = [Path(_cfg().data_dir).resolve()]
    try:
        from agentmemhub import rag_bridge
        roots.append(Path(rag_bridge.settings().index_db).resolve().parent)
    except Exception:                     # noqa: BLE001 —— 配置不全时仍按 data_dir 判
        pass
    target = Path(raw).resolve()
    for root in roots:
        try:
            target.relative_to(root)
            return raw
        except ValueError:
            continue
    from agentmemhub import logs
    logs.record(f"拒绝 wiki 对齐 db：{raw} 不在配置的数据目录之下", level="warn")
    raise HTTPException(
        status_code=400,
        detail=f"db 必须落在配置的数据目录之下（实际收到：{raw}）")


def _is_loopback_host(host: str) -> bool:
    """Host 头是否指向本机回环（`localhost` / 127.0.0.0/8 / ::1）。

    只认回环：面板没有鉴权，任何非回环 Host 都没有「合法」的本地用途；
    允许外部主机名等于把 DNS rebinding 的口子留在门口。
    """
    h = str(host or "").strip().lower()
    if not h:
        return False
    try:
        hostname = urlsplit("//" + h).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    hostname = hostname.rstrip(".")
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _logged_task(name: str, fn) -> Any:
    """任务包装：开始/完成/失败写统一操作日志（web.log）；完整输出逐行落盘
    <data_dir>/tasks/<job_id>.log（页面关掉/进程中断也可追溯）。"""
    from agentmemhub import logs

    def _do(emit, meta) -> str:
        logs.record(f"开始：{name}（id={meta['id']}）")
        def emit_full(line: str) -> None:
            emit(line)                                  # 前端实时
            logs.append_task_line(meta["id"], line)     # 完整落盘
        try:
            text = fn(emit_full, meta)
            logs.record(f"完成：{name}（id={meta['id']}）\n"
                        + (text or "").strip()[-600:])
            return text
        except Exception as e:
            logs.record(f"失败：{name}（id={meta['id']}）→ {e}", level="error")
            raise
    return _do


def _submit_no_cancel(name: str, fn) -> Any:
    """提交一个**没有取消检查点**的长任务（`cancelable=False`）。

    `tasks.submit` 默认 `cancelable=True`，但取消只能靠任务自己在阶段边界检查
    `meta["should_stop"]()`。ingest / push / score / clean / exclude / distill /
    rebuild / wiki-retry 这几个任务的 `fn` 里**一次都没读过 meta**，于是：
      · 点「请求取消」不生效（旗标置了没人看）；
      · 任务其实**跑完了**，却被 `tasks._run` 的终态判定改成 `canceled`
        +「未跑完」——前端还因此不刷新列表（自动刷新只认 `done`）。
    对它们诚实的做法是不显示取消按钮、跑完就是 `done`。
    （`/api/wiki/update` 有四个检查点，仍走默认的可取消路径。）
    """
    from agentmemhub.web import tasks
    return tasks.submit(name, fn, cancelable=False)


def _tail_wiki_log(emit, stop, job_id: str = "") -> None:
    """把 `logs/wiki.log` 的新增进度事件实时 emit 出去（供长任务显示日志 + 进度条）。

    为什么用 tail 而不是给下层加回调（2026-10-18 实测确认）：
      · `wiki_compile` / `wiki_aggregate` 的进度**只写审计流**（`logs/wiki.log` 的
        `progress` / `call` / `domain_planned` / `run_*` 事件），没有 `on_progress` 参数；
      · `wiki.update(on_progress=...)` 这个参数**收了却从没调用过**（签名有、体内零调用）。
    与其为"一次展示"去改两个核心脚本模块，不如读它们**本来就在写的**权威流水 ——
    日志是既有的事实来源，任务日志与它同源也不会出现两套进度口径。

    `job_id` 给了就**顺带回填进度条**：进度消息里通常带 `[N/M]`（如 `[12/84]`），
    解析出来交给 `tasks.set_progress` —— 否则前端只能看到"已运行 N 秒"在涨、
    百分比永远是 0（用户实测："感觉过了很长时间，好像一直没有变化"）。

    `stop` 是 `threading.Event`：任务结束后置位，tail 线程自己退出。
    """
    import json as _json
    import re as _re
    from pathlib import Path as _Path

    from agentmemhub.logs import log_dir

    p = _Path(log_dir()) / "wiki.log"
    try:
        off = p.stat().st_size if p.exists() else 0
    except OSError:
        off = 0
    while not stop.wait(1.0):
        try:
            if not p.exists():
                continue
            if p.stat().st_size <= off:
                continue
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                f.seek(off)
                chunk = f.read()
                off = f.tell()
        except OSError:
            continue
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = _json.loads(line)
            except ValueError:
                continue
            ev = str(d.get("event") or "")
            if ev == "progress":
                msg = str(d.get("message") or "").strip()
                if not msg:
                    continue
                emit(msg)
                m = _re.search(r"\[(\d+)/(\d+)\]", msg)
                if m and job_id:
                    try:
                        from agentmemhub.web import tasks as _tasks
                        done, total = int(m.group(1)), int(m.group(2))
                        _tasks.set_progress(job_id, {
                            "done": done, "total": total,
                            "pct": round(done * 100.0 / total, 1) if total else 0,
                            "label": msg[:60]})
                    except Exception:      # noqa: BLE001 —— 回填失败不影响日志
                        pass
            elif ev == "call":
                tag = str(d.get("tag") or "").strip()
                if not tag:
                    continue
                if d.get("ok"):
                    emit("  ✓ %s %.0fs" % (tag, float(d.get("seconds") or 0)))
                else:
                    emit("  ✗ %s %.0fs  %s"
                         % (tag, float(d.get("seconds") or 0),
                            str(d.get("error") or "")[:90]))
            elif ev in ("run_start", "run_end", "run_aborted", "domain_planned",
                        "session_done", "manifest"):
                detail = {k: v for k, v in d.items()
                          if k not in ("ts", "event", "module", "line", "level",
                                       "usage", "msg")}
                emit("[%s] %s" % (ev, _json.dumps(detail, ensure_ascii=False)[:200]))


def _conv_to_dict(c: Any, *, excl_map: Optional[dict] = None) -> dict[str, Any]:
    """conversations row → 前端 camelCase 契约字段。

    excl_map：(source, id) → {"whole": bool, "turns": int}——R6 记忆排除态，
    供列表页渲染「整会话排除（红）/ 部分轮次排除（橙）」双色阶标记。
    不传则不带该字段（保持既有调用方形状不变）。
    """
    import json
    try:
        roles = json.loads(c["roles_json"]) if c["roles_json"] else []
    except Exception:
        roles = []
    d = {
        "source": c["source"],
        "id": c["id"],
        # 全局唯一会话 ID（递增、只增不减）：记忆报表 ↔ 会话报表的绑定键
        "sessionUid": c["session_uid"] if "session_uid" in c.keys() else None,
        "title": c["title"] or "",
        "cwd": c["cwd"] or "",
        "workspace": _workspace_of(c["cwd"]),
        "model": c["model"] or "",
        "createdAt": c["created_at"] or 0,
        "updatedAt": c["updated_at"] or 0,
        "eventCount": c["event_count"] or 0,
        "roles": roles,
    }
    if excl_map:
        st = excl_map.get((c["source"], c["id"]))
        if st and st.get("whole"):
            d["excl"] = "whole"
        elif st and st.get("turns"):
            d["excl"] = "partial"
            d["exclTurns"] = st["turns"]
    return d


def _event_to_short(e: Any, *, whole: bool = False,
                    excluded_turns: Optional[set] = None) -> dict[str, Any]:
    """Event → 前端短键压缩形状（键名与静态快照流水线一致）。

    whole/excluded_turns：R6 记忆排除态——前端据此渲染勾选与灰化。
    """
    d: dict[str, Any] = {"s": e.seq, "r": e.role}
    if e.time:
        d["t"] = int(e.time)
    if e.content:
        d["c"] = _clip(e.content, _CAP_CONTENT)
    if e.tool_name:
        d["tn"] = e.tool_name
    if e.tool_input is not None:
        import json as _json
        try:
            d["ti"] = _json.dumps(e.tool_input, ensure_ascii=False)
        except Exception:
            d["ti"] = str(e.tool_input)
    if e.tool_output:
        d["to"] = _clip(e.tool_output, _CAP_OUTPUT)
    if e.tool_status:
        d["ts"] = e.tool_status
    if e.reasoning:
        d["rs"] = _clip(e.reasoning, _CAP_REASONING)
    if e.patch_file:
        d["pf"] = e.patch_file
    if e.patch_diff:
        d["pd"] = _clip(e.patch_diff, _CAP_DIFF)
    if getattr(e, "shell_cwd", None):
        d["sw"] = e.shell_cwd
    if e.model:
        d["m"] = e.model
    # shell/tool_output 复用：role=shell 时 c 里已含命令文本（models.py 渲染层处理）
    if e.role == "shell" and getattr(e, "shell_cmd", None):
        d["sc"] = _clip(e.shell_cmd, _CAP_OUTPUT)
    if e.role == "shell" and getattr(e, "shell_output", None):
        d["so"] = _clip(e.shell_output, _CAP_OUTPUT)
    if e.parent_id:
        d["pid"] = e.parent_id
    # 记忆锚（前端轮次分组 / 注入标记 / 稳定 id）
    if getattr(e, "turn_key", None):
        d["tk"] = e.turn_key
    if getattr(e, "src_id", None):
        d["si"] = e.src_id
    if getattr(e, "is_system", None):
        d["sys"] = True
    # R6 记忆排除态（该事件所属轮次是否被排除；整会话排除时为 True）
    if whole:
        d["ex"] = True
    elif excluded_turns and getattr(e, "turn_key", None) in excluded_turns:
        d["ex"] = True
    return d


def create_app(db_path: Path | None = None):
    """创建 FastAPI 应用（独立于核心功能，serve 子命令调用）。"""
    import threading

    from fastapi import Body, FastAPI, File, Form, HTTPException, Query, UploadFile
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import JSONResponse
    from fastapi.staticfiles import StaticFiles

    from agentmemhub.web.aggregates import Aggregates

    # 本地单机管理面：一把全局锁串行化所有 DB 访问（跨线程连接 + 锁）
    _LOCK = threading.RLock()
    store = (Store(Path(db_path), check_same_thread=False) if db_path
             else Store(check_same_thread=False))
    agg = Aggregates(store)

    app = FastAPI(
        title="AgentMemHub Web",
        description="统一 Agent 会话库的查询与管理 API（本地只读+有限管理）",
        version="4.0.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def _same_site_guard(request, call_next):
        """拒绝跨站发起的写请求（CSRF）。

        本地面板不做鉴权的前提是「只绑 127.0.0.1」，但那**挡不住 CSRF**：
        浏览器里任意网页都能用 `<form method=POST action="http://127.0.0.1:8765/…">`
        发起简单请求（不带预检），副作用照样执行 —— 而这里的副作用是覆盖索引库、
        `rmtree` 产物目录、删投喂素材。

        判据：
          ① **所有方法**的 Host 必须是回环名（`localhost` / `127.0.0.0/8` / `::1`）。
             只校验 Origin 时，DNS rebinding 让攻击者域名解析到 127.0.0.1，
             `Origin` 与 `Host` 同为攻击者域名就自洽了（浏览器视角仍是同源）。
          ② 非只读方法、且浏览器**自己声明了来源**的请求校验同源。
             `curl` / CLI / MCP 不带这些头，放行（它们不是浏览器，没有 CSRF 面）。
        """
        host = (request.headers.get("host") or "").strip()
        if not _is_loopback_host(host):
            from agentmemhub import logs
            logs.record(
                "拒绝请求：Host 不在本机回环白名单（host=%s method=%s path=%s）"
                % (host or "<空>", request.method, request.url.path), level="warn")
            return JSONResponse({"detail": "拒绝请求：Host 不在本机回环白名单"},
                                status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = (request.headers.get("origin") or "").strip()
            site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if origin and origin not in ("http://" + host,
                                         "https://" + host):
                from agentmemhub import logs
                logs.record("拒绝跨站请求：Origin 不匹配（host=%s）" % host, level="warn")
                return JSONResponse({"detail": "拒绝跨站请求：Origin 不匹配"},
                                    status_code=403)
            if site and site not in ("same-origin", "none"):
                from agentmemhub import logs
                logs.record("拒绝跨站请求：Sec-Fetch-Site=%s" % site, level="warn")
                return JSONResponse({"detail": "拒绝跨站请求：Sec-Fetch-Site=%s" % site},
                                    status_code=403)
        return await call_next(request)

    def _invalidate():
        agg.invalidate()

    @app.get("/api/stats", summary="总览统计（会话/事件/来源分布）")
    def api_stats():
        """总览统计：会话数、事件数、来源与角色分布（面板顶部卡片用）。"""
        with _LOCK:
            return JSONResponse(agg.stats_bundle())

    @app.get("/api/bootstrap", summary="面板引导数据（来源、文件夹、统计一次拉齐）")
    def api_bootstrap():
        """前端一次性引导数据（不含事件流——事件按需加载）。形状与静态快照 window.__DASH__ 对齐。"""
        with _LOCK:
            bundle = agg.stats_bundle()
            source_colors = {s["source"]: s["color"] for s in bundle["stats"]["sources"]}
            role_colors = {r["role"]: r["color"] for r in bundle["stats"]["roles"]}
            models_map = agg.conv_models()   # P2: 从 events 反查补全缺失的 model
            excl_map = _exclusions_map(store)   # R6: 排除态（列表行双色阶标记）
            convs = []
            for i, c in enumerate(store.list_conversations()):
                d = _conv_to_dict(c, excl_map=excl_map)
                if not d["model"]:
                    d["model"] = models_map.get((d["source"], d["id"]), "") or ""
                d["idx"] = i
                d["searchText"] = ""     # 服务端搜索接管；保留字段兼容前端
                convs.append(d)
        return JSONResponse({
            "meta": {**bundle["meta"], "dbPath": str(store.db_path)},
            "stats": bundle["stats"],
            "conversations": convs,
            "sourceColors": source_colors,
            "roleColors": role_colors,
            "eventsByConv": {},      # v2: 事件改为抽屉打开时按需拉取
        })

    @app.get("/api/facets", summary="筛选项取值（来源 / 角色 / 时间范围）")
    def api_facets():
        with _LOCK:
            f = agg.facets()
            # facets 面向前端筛选器：workspaces 返回文件夹名（与 conversations.workspace 一致）
            f["workspaces"] = sorted({_workspace_of(w) for w in f["workspaces"]})
            return JSONResponse(f)

    @app.get("/api/folders", summary="按文件夹统计各 Agent 会话数")
    def api_folders(source: Optional[str] = Query(default="", description="限定某个 Agent 来源（留空=全部）")):
        with _LOCK:
            return JSONResponse({"folders": agg.folders(source or None)})

    @app.get("/api/conversations", summary="会话列表（筛选 + 分页）")
    def api_conversations(
        sources: Optional[str] = Query(default="", description="按 Agent 来源筛选，逗号分隔多选"),
        workspace: Optional[str] = Query(default="", description="按文件夹筛选，逗号分隔多选"),
        q: Optional[str] = Query(default="", description="关键字（会话标题 / 正文）"),
        days: int = Query(default=0, ge=0, description="近 N 天（0=不限，按 createdAt）"),
        dateFrom: Optional[float] = Query(default=None, description="精确起始时间戳（Unix 秒）"),
        dateTo: Optional[float] = Query(default=None, description="精确截止时间戳（Unix 秒）"),
        all_: bool = Query(default=False, alias="all", description="返回全部匹配项（不分页）"),
        page: int = Query(default=1, ge=1, description="页码，从 1 起"),
        page_size: int = Query(default=20, ge=1, le=100, description="每页条数（上限 100）"),
        sort: str = Query(default="updated", description="排序字段：updated|created|events|title"),
        order: str = Query(default="desc", description="排序方向：asc|desc"),
    ):
        src_filter = [s.strip() for s in (sources or "").split(",") if s.strip()]
        ws_filter = [w.strip() for w in (workspace or "").split(",") if w.strip()]
        with _LOCK:
            convs = store.list_conversations(src_filter[0] if len(src_filter) == 1 else None)
            models_map = agg.conv_models()   # P2: 从 events 反查补全缺失的 model
            excl_map = _exclusions_map(store)   # R6: 排除态
        items = []
        for c in convs:
            d = _conv_to_dict(c, excl_map=excl_map)
            if not d["model"]:
                d["model"] = models_map.get((d["source"], d["id"]), "") or ""
            items.append(d)

        if len(src_filter) > 1:
            items = [i for i in items if i["source"] in src_filter]
        if ws_filter:
            items = [i for i in items if i["workspace"] in ws_filter]
        # 时间段：精确区间（dateFrom/dateTo）优先；未传时回退近 N 天（days）
        if dateFrom is not None or dateTo is not None:
            lo = float(dateFrom) if dateFrom is not None else 0
            hi = float(dateTo) if dateTo is not None else float("inf")
            items = [i for i in items if i["createdAt"] and lo <= i["createdAt"] <= hi]
        elif days > 0:
            import time as _t
            cutoff = _t.time() - days * 86400
            items = [i for i in items if i["createdAt"] and i["createdAt"] >= cutoff]

        qtext = (q or "").strip()
        if qtext:
            try:
                with _LOCK:
                    hits = store.search(qtext, limit=5000)
                hit_ids = {h["conversation_id"] for h in hits}
            except Exception:
                hit_ids = set()
            low = qtext.lower()
            items = [
                i for i in items
                if i["id"] in hit_ids
                or low in i["title"].lower()
                or low in i["cwd"].lower()
            ]

        colmap = {"updated": "updatedAt", "created": "createdAt",
                  "events": "eventCount", "title": "title"}
        keyname = colmap.get(sort, "updatedAt")
        reverse = order.lower() != "asc"
        items.sort(key=lambda x: (x[keyname] is None, x[keyname]), reverse=reverse)

        if all_:
            return JSONResponse({"total": len(items), "items": items})
        total = len(items)
        start = (page - 1) * page_size
        page_items = items[start:start + page_size]
        return JSONResponse({
            "total": total,
            "page": page,
            "pageSize": page_size,
            "items": page_items,
        })

    @app.get("/api/conversations/{source}/{cid}/events", summary="会话事件流（按需分页）")
    def api_events(source: str, cid: str,
                   offset: int = Query(default=0, ge=0, description="从第几条事件开始（分页游标）"),
                   limit: int = Query(default=_MAX_EVENTS, ge=1, le=500, description="本次返回条数"),
                   turn: Optional[str] = Query(
                       default="", description="轮次锚：附带返回该轮次第一条事件的偏移 offset（没有则 null）")):
        """标准分页返回该会话事件流（按 seq 升序；前端倒序显示）。"""
        with _LOCK:
            conv = store.get_conversation(source, cid)
            if conv is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            events = store.get_events(source, cid)
        total = len(events)
        page_events = events[offset:offset + limit]
        whole, turns = store.exclusion_state(source, cid)   # R6 排除态
        shown = [_event_to_short(e, whole=whole, excluded_turns=turns)
                 for e in page_events]
        # 深链「记忆 → 会话」要定位轮次：轮次可能不在默认的尾页上，由服务端先给出它的
        # 事件偏移，前端才能加载正确的那一页（否则 locateTurn 在尾页 DOM 里找不到锚）。
        turn_offset: Optional[int] = None
        if turn:
            for i, e in enumerate(events):
                if getattr(e, "turn_key", "") == turn:
                    turn_offset = i
                    break
        return JSONResponse({
            "total": total,
            "offset": offset,
            "limit": limit,
            "capped": total > offset + limit,
            "events": shown,
            "exclusion": {"whole": whole, "turns": sorted(turns)},
            "turnOffset": turn_offset,
        })

    @app.delete("/api/conversations/{source}/{cid}", summary="删除会话（级联清索引并写墓碑）")
    def api_delete(source: str, cid: str):
        with _LOCK:
            try:
                n = store.delete_conversation(source, cid)
            except KeyError:
                raise HTTPException(status_code=404, detail="conversation not found")
            # R6 修复：索引库同步级联清理，否则已删会话仍可被记忆召回
            _purge_index(source, cid)
            _invalidate()
        return {"deleted": True, "source": source, "id": cid, "eventsRemoved": n}

    @app.patch("/api/conversations/{source}/{cid}/title", summary="修改会话标题（ingest 重写时保留）")
    def api_rename(source: str, cid: str, body: TitleIn):
        with _LOCK:
            ok = store.update_title(source, cid, body.title)
            if not ok:
                raise HTTPException(status_code=404, detail="conversation not found")
            _invalidate()
        return {"updated": True}

    # ------------------------------------------------------------------
    # R6 记忆排除：控制会话/轮次不写入记忆（意图存采集库，索引即时收敛）
    # ------------------------------------------------------------------

    @app.get("/api/exclusions/summary", summary="记忆排除概览（整会话 / 部分轮次）")
    def api_exclusions_summary():
        """全库排除统计（面板顶部展示「已排除 N 项」）。"""
        with _LOCK:
            rows = store.list_exclusions()
        return {
            "count": len(rows),
            "conversations": len({(r["source"], r["conversation_id"]) for r in rows}),
            "turns": sum(1 for r in rows if r["turn_key"]),
        }

    @app.get("/api/conversations/{source}/{cid}/memory-exclusion", summary="查询某会话的记忆排除态")
    def api_exclusion_get(source: str, cid: str):
        """该会话的排除清单 + 已入库记忆规模（抽屉渲染勾选态用）。"""
        with _LOCK:
            if store.get_conversation(source, cid) is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            rows = store.list_exclusions(source, cid)
            whole = any(not r["turn_key"] for r in rows)
            turns = [r["turn_key"] for r in rows if r["turn_key"]]
            indexed, removed = _index_counts(source, cid, turns, whole)
            # 每个已排除轮次的跨源副本（提示用户可一并排除）
            peer_map = {t: [{"source": s2, "id": c2}
                            for s2, c2 in store.peers_with_turn(source, cid, t)]
                        for t in turns}
        return {
            "whole": whole,
            "turns": turns,
            "indexedUnits": indexed,
            "removedUnits": removed,
            "peerTurns": peer_map,
        }

    @app.post("/api/conversations/{source}/{cid}/memory-exclusion", summary="添加记忆排除（turn_key 留空=整会话）")
    def api_exclusion_add(source: str, cid: str, body: ExclusionIn):
        """标记不写入：落意图 + 立即从索引移除（历史记忆即刻不再召回）。

        sync_peers：轮次排除时把同一 turn_key 的其他源副本一并排除。
        """
        with _LOCK:
            if store.get_conversation(source, cid) is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            created = store.add_exclusion(source, cid, body.turn_key, body.note)
            removed = _purge_index(source, cid, body.turn_key or None)
            peers: list[dict] = []
            if body.sync_peers and body.turn_key:
                for psrc, pcid in store.peers_with_turn(source, cid, body.turn_key):
                    store.add_exclusion(psrc, pcid, body.turn_key, body.note)
                    n = _purge_index(psrc, pcid, body.turn_key)
                    removed += n
                    peers.append({"source": psrc, "id": pcid, "unitsRemoved": n})
            _invalidate()
        return {"excluded": True, "created": created, "turnKey": body.turn_key,
                "unitsRemoved": removed, "peers": peers}

    @app.delete("/api/conversations/{source}/{cid}/memory-exclusion", summary="取消记忆排除")
    def api_exclusion_remove(source: str, cid: str, turn_key: str = ""):
        """取消标记。被移除的记忆需下次 sync 重新嵌入才会回到索引。"""
        with _LOCK:
            if store.get_conversation(source, cid) is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            ok = store.remove_exclusion(source, cid, turn_key)
            _invalidate()
        return {"excluded": False, "removed": ok, "turnKey": turn_key,
                "hint": "下次 sync（向量化）后该内容恢复召回"}

    # ------------------------------------------------------------------
    # 记忆索引网关：rag 后端为进程内直调（经 engine_request 派发），
    # 不碰本地采集库、不持 _LOCK；不可用时透明降级并回 503
    # ------------------------------------------------------------------

    @app.get("/api/engine/status", summary="记忆引擎状态")
    def api_engine_status():
        from agentmemhub import engine_api
        return JSONResponse(engine_api.daemon_status())

    @app.get("/api/health", summary="记忆库一致性巡检")
    def api_health():
        """记忆库一致性指标（只读）。引擎离线时 503。"""
        from agentmemhub import engine_api
        try:
            return JSONResponse(engine_api.engine_request(
                "GET", "/api/v1/health", timeout=15))
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"health check failed: {e}")

    @app.post("/api/health/reclaim", summary="回收孤儿投影（清理 units 已不存在的向量）")
    def api_health_reclaim():
        """回收滞留投影（幂等）——与蒸馏流程里自动执行的是同一个函数。"""
        from agentmemhub import engine_api
        try:
            return JSONResponse(engine_api.engine_request(
                "POST", "/api/v1/health/reclaim", timeout=60))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"reclaim failed: {e}")

    def _require_engine() -> dict:
        """引擎在线且鉴权可过则返回 overview；否则 503（detail 含原因）。"""
        from agentmemhub import engine_api
        try:
            return engine_api.engine_request("GET", "/api/v1/overview", timeout=15)
        except engine_api.EngineAuthError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception:
            raise HTTPException(status_code=503, detail="memory engine offline")

    @app.get("/api/engine/search", summary="语义检索记忆（三路融合召回 + 筛选）")
    def api_engine_search(q: str = Query(default="", min_length=1, description="检索词"),
                         top: int = Query(default=20, ge=1, le=50, description="返回条数上限（1~50）"),
                         kind: str = Query(default="", description="层级筛选（逗号多选）：page 知识页 / memory 记忆 / message 会话消息"),
                         origin: str = Query(default="", description="来源性质（逗号多选）：native 自有沉淀 / external 外部投喂"),
                         source: str = Query(default="", description="来源筛选（逗号多选）：zcode 等采集源 / mcp / memory / wiki")):
        """语义检索：返回 hits（含层级/来源/会话定位，前端可按层级·来源筛选）。

        `kind` / `origin` / `source` 是**结果层筛选**：引擎先按召回档凑候选，
        再在结果层过滤并截到 `top` —— 不能先截再滤，那会把想要的层级全滤没。
        单值 `origin` 同时透传引擎缩小候选池（引擎的 origin 过滤只收单值）。
        """
        from collections import Counter

        from agentmemhub import engine_api
        from agentmemhub import logs as _logs
        ov = _require_engine()
        kinds = {x.strip() for x in (kind or "").split(",") if x.strip()}
        origins = {x.strip() for x in (origin or "").split(",") if x.strip()}
        sources = {x.strip() for x in (source or "").split(",") if x.strip()}
        body: dict = {"agent": "hermes", "query": q}
        if len(origins) == 1:
            body["origin"] = next(iter(origins))
        try:
            # 标注调用方：**用户主动查询**希望"尽量不遗漏"，可以比 Agent 自动
            # 召回配得更宽松（对应 `rag.retrieval.callers.panel`）
            from agentmemhub.rag.config import retrieval_caller
            with retrieval_caller("panel"):
                res = engine_api.engine_request(
                    "POST", "/api/v1/memory/search", body=body, timeout=30)
        except engine_api.EngineAuthError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"engine query failed: {e}")

        def _keep(h: dict) -> bool:
            return ((not kinds or (h.get("kind") or "message") in kinds)
                    and (not origins or (h.get("origin") or "native") in origins)
                    and (not sources or (h.get("source") or "") in sources))

        matched = [h for h in (res.get("hits") or []) if _keep(h)]
        hits = [
            {"tier": h.get("tier"), "refKind": h.get("refKind"),
             "kind": h.get("kind") or "message",
             "origin": h.get("origin") or "native",
             "wikiPath": h.get("wikiPath") or "",
             "score": h.get("score"), "snippet": h.get("snippet") or "",
             "refId": h.get("refId"),
             # 会话定位（点击跳转到对应会话/轮次）
             "source": h.get("source") or "",
             "conversationId": h.get("conversationId") or "",
             "turnKey": h.get("turnKey") or "",
             "title": h.get("title") or "",
             "atomic": bool(h.get("atomic"))}
            for h in matched[:top]
        ]
        # 记忆操作事实流：面板检索同样留痕（与 MCP 检索同一条事实流，用 path 区分）
        try:
            _logs.audit_memory({
                "event": "read", "path": "http", "actor": "panel", "query": q,
                "top": top, "hits": len(hits), "matched": len(matched),
                "kinds": dict(Counter(h["kind"] for h in hits)),
            })
        except Exception:                   # noqa: BLE001 —— 审计旁路
            pass
        return JSONResponse({"query": q, "hits": hits, "matched": len(matched),
                             "injectedContext": res.get("injectedContext") or "",
                             "episodes": ov.get("episodes"),
                             "traces": ov.get("traces")})

    @app.post("/api/engine/feedback", summary="记忆反馈 👍/👎（状态式，可撤销）")
    def api_engine_feedback(traceId: str = Query(..., description="记忆 id（mcp_* / dst_* / msg:* 等）"),
                           polarity: str = Query(default="neutral", pattern="^(positive|negative|neutral)$", description="极性：positive / negative / neutral"),
                           magnitude: float = Query(default=1.0, description="强度（越大影响越显著）"),
                           channel: str = Query(default="explicit", description="反馈渠道：explicit（面板）/ implicit（行为推断）"),
                           state: bool = Query(default=True, description="状态式（面板默认）：一个 unit 一条当前表态，反复点不叠加"),
                           revoke: bool = Query(default=False, description="state=1 时取消该条反馈（干净回退到初始分）")):
        """记忆打分（面板 👍/👎）。

        state=true（面板默认）：**状态式可撤销**——同一 unit 只保留一条当前
        表态；再次点击同极性 = revoke 取消，回退到来源初始分（蒸馏 0.3 /
        Agent 写入 0.6）。这解决"反复点赞只是历史均值被稀释、且无法取消"。
        state=false：历史累加语义（上游同源，MCP memory_score 走它）。
        """
        from agentmemhub import logs, engine_api
        body = {"channel": channel, "polarity": polarity,
                "magnitude": magnitude, "traceId": traceId,
                "state": state, "revoke": revoke}
        try:
            res = engine_api.engine_request(
                "POST", "/api/v1/feedback", body=body, timeout=15)
        except engine_api.EngineAuthError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"engine feedback failed: {e}")
        # 手动打分成功 → 记入已评清单（重跑批量评分时跳过，不覆盖手动分）
        try:
            from agentmemhub.scoring import mark_scored
            mark_scored(traceId)
        except Exception:
            pass
        logs.record(f"记忆打分：trace={traceId} "
                    + ("取消反馈" if revoke else polarity)
                    + f"（状态式={state}，幅度 {magnitude}）")
        return JSONResponse({"ok": True, "traceId": traceId, "feedback": res})

    @app.get("/api/memories", summary="记忆报表（筛选 + 分页 + 溯源）")
    def api_memories(
        source: Optional[str] = Query(default="", description="Agent 来源（逗号多选）"),
        type: Optional[str] = Query(default="", description="类型多选：decision,fact,preference,lesson,manual"),
        status: str = Query(default="active", description="active=new+similar | all | 单值 | 逗号多值（面板下拉）"),
        conf: Optional[str] = Query(default="", description="置信度多选：high,medium,low"),
        q: Optional[str] = Query(default="", description="关键字（内容/主题 LIKE）"),
        conversationId: Optional[str] = Query(default="", description="按会话 id 筛选（会话→记忆联动）"),
        sessionUid: Optional[int] = Query(default=None, description="按全局会话 uid 筛选"),
        sort: str = Query(default="time", description="排序字段：time|value|type|confidence|status|source|conversation"),
        order: str = Query(default="desc", description="排序方向：asc|desc"),
        page: int = Query(default=1, ge=1, description="页码，从 1 起"),
        page_size: int = Query(default=20, ge=1, le=100, description="每页条数（上限 100）"),
        includeExpired: bool = Query(
            default=False, description="含已过期（TTL 到期）记忆"),
    ):
        """记忆报表数据源：蒸馏终稿（含归档可筛）+ Agent 手动写入的记忆。

        每条带完整溯源：来源会话（sessionUid/标题）、轮次锚（turnKey）、
        类型/主题/置信度、蒸馏模型与时间；并带记忆索引侧的定位与分值
        （unit_id / value / manual_value）——面板 ⭐ 加权与 👍👎 反馈即
        用 unit_id 定位（unit:<id> 是 resolve_unit_id 的稳定引用）。

        未投影的归档条目（merged/duplicate 等）unit_id 为 null，面板据此
        禁用加权（该条不在召回面上）。
        """
        import sqlite3 as _sq
        import time as _time

        from agentmemhub import rag_bridge, session_origin
        from agentmemhub.distill import DISTILLED_SRC_PREFIX
        st = rag_bridge.settings()
        # 跨库：蒸馏记忆/手动记忆在索引库，会话（sessionUid/标题）在采集库。
        # 采集库用本应用持有的 store（与面板各端点同源，勿用 rag 配置的路径）
        idx = _sq.connect(f"file:{Path(st.index_db).as_posix()}?mode=ro", uri=True)
        idx.row_factory = _sq.Row
        src = _sq.connect(f"file:{Path(store.db_path).as_posix()}?mode=ro", uri=True)
        src.row_factory = _sq.Row
        try:
            # 只读连接**不能**迁移：索引库可能还没跑过 `sync`（`expires_at` 列是
            # P1b-1 才加的）→ TTL 字段整体降级，否则报表会因"没跑过写迁移"
            # 直接 500（实测踩过：`no such column: m.expires_at`）。
            has_exp = any(r[1] == "expires_at" for r in idx.execute(
                "PRAGMA table_info(distilled_memories)"))
            exp_sel = " m.expires_at," if has_exp else " 0 AS expires_at,"
            # 采集库资产：source/id → (session_uid, title)
            conv_meta = {r["k"]: (r["uid"], r["t"]) for r in src.execute(
                "SELECT source || '/' || id AS k, session_uid AS uid, title AS t"
                " FROM conversations")}

            # 「来源会话」列排序需按会话标题（在采集库）→ ATTACH 采集库只读。
            # 失败（文件锁/路径异常）则降级：标题由 Python 侧兜底、该列不支持排序
            attached = True
            try:
                idx.execute("ATTACH DATABASE ? AS srcdb",
                            (f"file:{Path(store.db_path).as_posix()}?mode=ro",))
            except Exception:
                attached = False

            # 投影锚：units.src_id = 'dst_' || content_hash（distill 常量，
            # 非用户输入，f-string 插值安全）；未投影条目 LEFT JOIN 得 NULL
            _p = DISTILLED_SRC_PREFIX
            conv_d = (" LEFT JOIN srcdb.conversations c"
                      " ON c.source = m.source AND c.id = m.conversation_id"
                      if attached else "")
            conv_m = (" LEFT JOIN srcdb.conversations c"
                      " ON c.source = u.source AND c.id = u.conversation_id"
                      if attached else "")
            title_col = " c.title AS conversation_title" if attached \
                else " NULL AS conversation_title"
            distill_sel = (
                "SELECT 'distilled' AS origin, m.id, m.source, m.conversation_id,"
                " m.type, m.topic, m.content, m.confidence, m.status, m.model,"
                " m.created_at, m.turn_key, m.dedup_of, m.source_session_id,"
                + exp_sel +
                " u.id AS unit_id, v.value AS value,"
                " v.manual_value AS manual_value," + title_col
                + " FROM distilled_memories m"
                f" LEFT JOIN units u ON u.src_id = ('{_p}' || m.content_hash)"
                " LEFT JOIN unit_values v ON v.unit_id = u.id" + conv_d)
            manual_sel = (
                "SELECT 'manual' AS origin, u.id, u.source, u.conversation_id,"
                " 'manual' AS type, NULL AS topic, u.text AS content,"
                " NULL AS confidence, 'new' AS status, NULL AS model,"
                " u.time AS created_at, NULL AS turn_key, NULL AS dedup_of,"
                # units 表没有真实会话列（它是召回投影，只认虚拟分桶的
                # conversation_id）→ 手动路恒为 NULL，与蒸馏路列数对齐
                " NULL AS source_session_id,"
                # TTL 只存在于蒸馏账本（manual 路是 units 投影，没有到期概念）
                " NULL AS expires_at,"
                " u.id AS unit_id, v.value AS value,"
                " v.manual_value AS manual_value," + title_col
                + " FROM units u LEFT JOIN unit_values v ON v.unit_id = u.id"
                + conv_m + " WHERE u.source='memory'"
                # memory_save 落蒸馏表后（save_direct_memory，slice_key='mcp:<tid>'），
                # 同一条记忆会同时出现在 manual 路（units 投影）与蒸馏路 —— 面板
                # 只显示蒸馏行（元数据更全）。关联锚必须是 **legacy_id**（引擎存的
                # trace id，= memory_save 的 tid）：units.src_id 是内容锚
                #（content_anchor，另一套 hash），用它永远匹配不上（实测踩坑）。
                + " AND NOT EXISTS (SELECT 1 FROM distilled_memories dm"
                "   WHERE dm.slice_key = 'mcp:' || substr(u.legacy_id, 5))")

            where, args = [], []
            now_ts = int(_time.time())
            srcs = [x.strip() for x in (source or "").split(",") if x.strip()]
            if srcs:
                where.append(f"t.source IN ({','.join('?' * len(srcs))})")
                args += srcs
            types = [x.strip() for x in (type or "").split(",") if x.strip()]
            if types:
                where.append(f"t.type IN ({','.join('?' * len(types))})")
                args += types
            if status == "active":
                where.append("t.status IN ('new','similar')")
            elif status and status != "all":
                sts = [x.strip() for x in status.split(",") if x.strip()]
                if sts:
                    where.append(f"t.status IN ({','.join('?' * len(sts))})")
                    args += sts
            confs = [x.strip() for x in (conf or "").split(",") if x.strip()]
            if confs:
                where.append(f"t.confidence IN ({','.join('?' * len(confs))})")
                args += confs
            if conversationId:
                where.append("t.conversation_id=?")
                args.append(conversationId)
            if sessionUid is not None:
                # 全局会话 uid → (source, conversation_id) 集合（采集库反查）
                pair_keys = [k for k, (uid_, _t) in conv_meta.items()
                             if uid_ == sessionUid]
                pairs = [tuple(k.split("/", 1)) for k in pair_keys]
                if not pairs:
                    _live0 = ("(t.expires_at IS NULL OR t.expires_at = 0"
                              f" OR t.expires_at > {now_ts})")
                    all_total0 = idx.execute(
                        f"SELECT COUNT(*) FROM ({distill_sel} UNION ALL {manual_sel}) t"
                        f" WHERE t.status IN ('new','similar') AND {_live0}").fetchone()[0]
                    return JSONResponse({"items": [], "total": 0, "allTotal": all_total0,
                                         "page": page, "pageSize": page_size, "stats": {}})
                cond = " OR ".join(["(t.source=? AND t.conversation_id=?)"] * len(pairs))
                where.append(f"({cond})")
                args += [x for pr in pairs for x in pr]
            if (q or "").strip():
                # ESCAPE 字符用 \（Python 源码 '\\' → SQL 单字符）；like 值已由
                # 前端原样传入，%/_ 通配按字面处理（报表关键字不做通配语义）
                where.append("(t.content LIKE ? ESCAPE '\\' OR"
                             " IFNULL(t.topic,'') LIKE ? ESCAPE '\\')")
                like = f"%{(q or '').strip()}%"
                args += [like, like]
            wsql = (" WHERE " + " AND ".join(where)) if where else ""
            # TTL 过滤**不**放进公共 `where`：`stats.expired` 要的是"当前筛选
            # 条件下有多少条已过期"，它必须不带这条过滤（否则恒为 0 —— 实测踩过）。
            # 公共 where = 用户筛选条件；wsql_live = 用户筛选 + TTL 存活条件。
            _live = ("(t.expires_at IS NULL OR t.expires_at = 0"
                     f" OR t.expires_at > {now_ts})")
            _dead = ("t.expires_at IS NOT NULL AND t.expires_at > 0"
                     f" AND t.expires_at <= {now_ts}")
            if includeExpired or not has_exp:
                wsql_live = wsql
            else:
                wsql_live = (wsql + " AND " + _live) if wsql else " WHERE " + _live

            union = f"({distill_sel} UNION ALL {manual_sel})"
            titles = conv_meta
            # 排序字段 → SQL 表达式（表头点击列；confidence/status 用语义权重，
            # 而非字典序）。NULL 一律沉底；次级键保持稳定分页。
            _SORT_EXPR = {
                "time": "t.created_at",
                "value": "COALESCE(t.manual_value, t.value)",
                "type": "t.type",
                "source": "t.source",
                "confidence": "CASE t.confidence WHEN 'high' THEN 0"
                              " WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END",
                "status": "CASE t.status WHEN 'new' THEN 0 WHEN 'similar' THEN 1"
                          " WHEN 'merged' THEN 2 WHEN 'duplicate' THEN 3 ELSE 4 END",
                # 「来源会话」是**一列两语义**：蒸馏记忆按统一会话标题排，
                # MCP 直写记忆没有统一会话（conversation_id 是 direct-YYYY-MM-DD
                # 虚拟分桶）→ 退到写入会话（source_session_id），再退到分桶名。
                # 这样一列一个排序键，不必再单开 `session` 排序（面板也只有一列）。
                "conversation": "COALESCE(t.conversation_title,"
                                " t.source_session_id, t.conversation_id)",
            }
            key = sort if sort in _SORT_EXPR else "time"
            if key == "conversation" and not attached:
                key = "time"          # 采集库未附上：该列无法按标题排，回退时间
            direction = "ASC" if (order or "").lower() == "asc" else "DESC"
            nulls = ("(t.value IS NULL AND t.manual_value IS NULL) ASC, "
                     if key == "value" else "")
            order = f"{nulls}{_SORT_EXPR[key]} {direction}, t.origin, t.id"
            total = idx.execute(
                f"SELECT COUNT(*) FROM {union} t{wsql_live}", args).fetchone()[0]
            # 侧栏徽章要的是**全量**活跃条数，不随当前筛选变（否则筛一下
            # 会话徽章就跟着掉成 0 / 24）。allTotal = 全部活跃且未过期。
            all_total = idx.execute(
                f"SELECT COUNT(*) FROM {union} t"
                f" WHERE t.status IN ('new','similar') AND {_live}").fetchone()[0]
            items = [dict(r) for r in idx.execute(
                f"SELECT * FROM {union} t{wsql_live} ORDER BY {order}"
                " LIMIT ? OFFSET ?",
                args + [page_size, (page - 1) * page_size]).fetchall()]
            stats = {
                # 过期条数单独给：前端要拿它显示「含过期」开关上的角标，
                # 且它**不受** includeExpired 影响 —— "有 N 条过期了"这件事
                # 本身要一直可见，否则不勾开关就永远不知道有东西到期了。
                # 用公共 `wsql`（不带存活过滤）+ `_dead`，才是"当前筛选下"的过期数。
                "expired": (idx.execute(
                    f"SELECT COUNT(*) FROM {union} t"
                    + (wsql + " AND " if wsql else " WHERE ") + _dead,
                    args).fetchone()[0] if has_exp else 0),
                "byType": dict(idx.execute(
                    f"SELECT t.type, COUNT(*) FROM {union} t{wsql_live}"
                    " GROUP BY t.type", args).fetchall()),
                "byStatus": dict(idx.execute(
                    f"SELECT t.status, COUNT(*) FROM {union} t{wsql_live}"
                    " GROUP BY t.status", args).fetchall()),
                "bySource": dict(idx.execute(
                    f"SELECT t.source, COUNT(*) FROM {union} t{wsql_live}"
                    " GROUP BY t.source ORDER BY COUNT(*) DESC", args).fetchall()),
            }
            # 反馈状态（面板 👍/👎 高亮）与"有无真实会话"标记：
            # MCP 写入的原子记忆 conversation_id='mcp'（占位、无采集库会话），
            # 前端不得渲染成可点会话链接（否则跳转 404）
            uids = [it["unit_id"] for it in items
                    if it.get("unit_id") is not None]
            fb_map: dict = {}
            if uids:
                marks = ",".join("?" * len(uids))
                fb_map = {r[0]: r[1] for r in idx.execute(
                    "SELECT unit_id, polarity FROM unit_feedback"
                    " WHERE channel='explicit' AND id IN ("
                    "  SELECT MAX(id) FROM unit_feedback WHERE channel='explicit'"
                    f"   AND unit_id IN ({marks}) GROUP BY unit_id)", uids)}
            for it in items:
                key = f"{it['source']}/{it['conversation_id']}"
                uid_, title_ = titles.get(key, (None, ""))
                it["session_uid"] = uid_
                it["conversation_title"] = it.get("conversation_title") or title_
                it["has_conversation"] = key in titles
                it["fb_polarity"] = fb_map.get(it.get("unit_id"))
                # TTL 到期是**派生**字段（服务端算，不让前端各算一遍时区）：
                # expires_at 是 epoch 秒，0/NULL 都表示永不过期。
                exp_ = int(it.get("expires_at") or 0)
                it["expires_at"] = exp_
                it["expired"] = bool(exp_ and exp_ <= now_ts)
                # 项目桶（2026-11-14 起 MCP 直写记忆的 conversation_id 是项目编码
                # `--D-…--`）：给个可读名。否则面板只能显示一长串路径编码，
                # 或者落到"（MCP 写入 · 无会话）"——用户看不出这条属于哪个项目。
                cid_ = str(it.get("conversation_id") or "")
                it["project_name"] = (
                    session_origin.project_display_name(cid_)
                    if cid_.startswith("--") else "")
        finally:
            idx.close()
            src.close()
        return JSONResponse({"items": items, "total": total, "allTotal": all_total,
                             "page": page, "pageSize": page_size, "stats": stats})

    @app.post("/api/memories", summary="网页直接写入一条记忆（MCP 写入 / 手动写入）")
    def api_memory_write(payload: MemoryWriteIn):
        """网页写入：两种方式，与「记忆报表 → 检索记忆」的来源筛选口径一致。

        - `source="mcp"`：与 MCP `memory_save` **同一条路径**（`mcp_server._save`）：
          写召回 units + 蒸馏账本 + 投影/去重；可带 type/topic/TTL，可被 wiki 编译。
          `model` 记为 `memory_save(web)`，审计 path=http / actor=panel 以区分入口。
        - `source="manual"`：只写召回 units（`source='memory'`），列表里显示
          「手动写入」；不进蒸馏账本、不参与 wiki 编译（与历史手动写入一致）。
        """
        import time as _time

        from agentmemhub import logs as _logs
        from agentmemhub.rag.memstore import AGENT_IMPORTANCE_VALUES

        content = (payload.content or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="记忆内容不能为空")
        src = (payload.source or "").strip().lower()
        if src not in ("mcp", "manual"):
            raise HTTPException(status_code=400, detail="source 只能是 mcp 或 manual")
        importance = (payload.importance or "normal").strip().lower()
        if importance not in AGENT_IMPORTANCE_VALUES:
            raise HTTPException(status_code=400,
                                detail="importance 只能是 high / normal / low")
        value = AGENT_IMPORTANCE_VALUES[importance]
        tags = [str(t).strip() for t in (payload.tags or []) if str(t).strip()]

        if src == "mcp":
            from agentmemhub import mcp_server
            try:
                out = mcp_server._save({
                    "content": content, "importance": importance,
                    "tags": tags, "topic": payload.topic or "",
                    "type": payload.type or "fact",
                    "ttl_days": payload.ttl_days or 0, "_web": True,
                })
            except mcp_server._ToolError as e:
                # 按稳定错误码分类，不按文案里的 imported=0 猜：可重试的“写入未
                # 生效”也带 imported=0，却绝不是“内容已存在”，不能回 409。
                if e.code == mcp_server.ERR_DUPLICATE_CONTENT:
                    raise HTTPException(
                        status_code=409,
                        detail="内容与已有记忆相同（幂等去重），未重复写入")
                if e.code == mcp_server.ERR_MEMORY_WRITE_NOT_EFFECTIVE:
                    raise HTTPException(status_code=503, detail=str(e))
                raise HTTPException(status_code=400, detail=str(e))
            _logs.record(f"网页写入记忆（MCP 路径）：{content[:60]}")
            return JSONResponse({"ok": True, "source": "mcp", "message": out})

        # 手动写入：只写召回索引 units（与历史上“手动写入”条目同一形态）
        from agentmemhub import rag_bridge
        from agentmemhub.mcp_server import _trace_id
        tid = _trace_id(content)
        try:
            resp = rag_bridge.save_memory_trace(
                content, tid=tid, ts=int(_time.time() * 1000),
                value=value, priority=value, tags=tags)
        except Exception as e:                      # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"记忆写入失败：{e}")
        if int(resp.get("imported", 0) or 0) == 0:
            raise HTTPException(status_code=409,
                                detail="内容与已有记忆相同（幂等去重），未重复写入")
        _logs.record(f"网页手动写入记忆：{tid}（importance={importance}）")
        return JSONResponse({"ok": True, "source": "manual", "id": tid,
                             "message": "已写入手动记忆（只进召回索引，不进蒸馏账本/wiki）"})

    @app.get("/api/config", summary="统一配置只读视图（含 yaml 注释与生效覆盖）")
    def api_config_view():
        """把 `agentmemhub.yaml` 连同它的注释一起读给面板看。

        设计变更（2026-12-13，**推翻** 2026-10-23 的"只读"判断）：
        当初的理由是"写 yaml 会丢注释（`yaml.safe_dump` 整篇重写）"——
        前半句成立，推论错了：丢注释的是**整篇重排**，不是"写"本身。只要写回走
        文本级定点替换（`config_doc.set_value`，「行内只换值那一段」），再加三层
        保护（键白名单 `_CONFIG_META` / 值校验 / 落盘前自检 + `.bak` + 原子写），
        就能做到"只有那一行变、注释与键顺序全留"。见 `PUT /api/config`。

        仍然**不拆** `config/` 目录：拆目录解决的是"多来源合并"，而本项目已有
        四种继承形态（内置默认 / 集中式细分覆盖 / 就地覆盖 / 三层），再叠文件级
        合并会让"这个键到底哪来的"彻底失控。

        `env_overrides` 标出运行期会被环境变量顶掉的键（`active=True` 时文件里的
        值**不生效**），避免用户改完发现"没生效"被误判成 bug。
        `drift` 是 **example ↔ 本地** 的键集对比，只报告、不写文件。
        `schema` 是可编辑键的元数据（未登记的键一律只读）。
        """
        import os as _os

        from agentmemhub import config_doc
        d = config_doc.load_annotated()
        for o in d.get("env_overrides", []):
            v = _os.environ.get(o["env"], "")
            o["active"] = bool(v.strip())
            o["value"] = v
        d["config_env"] = _os.environ.get("AGENTMEMHUB_CONFIG", "")
        # 体检：example ↔ 本地。只报告不改文件 —— 升级后"哪些新键没跟上"
        # 靠人整篇覆盖/手工对照很容易漏，漏了还不报错（键安静地取默认值）。
        d["drift"] = config_doc.diff_example()
        from agentmemhub import config as _hub_cfg
        d["schema"] = _hub_cfg.editable_keys()
        return JSONResponse(_redact_config_view(d))

    @app.get("/api/config/schema", summary="可编辑配置键的元数据（JSON）")
    def api_config_schema():
        """面板据此决定哪些键可以就地编辑、哪些只读、以及要不要提示重启。

        **只暴露元数据，不暴露值** —— 这里没有密钥，前端拿它渲染
        「可编辑 / 锁定 / 重启生效」三态。未登记的键不在清单里（默认只读）。
        """
        from agentmemhub import config as _hub_cfg
        from agentmemhub import config_write as _cw
        return JSONResponse({"editable": _hub_cfg.editable_keys(),
                             "file": str(_cw.resolve_target())})

    @app.put("/api/config", summary="写回一个配置键（定点替换 + 备份 + 落盘前自检）")
    def api_config_put(payload: ConfigPutIn):
        """改**一个**键的值：其余字节一个不动，注释与键顺序全留。

        三层保护在 `config_write` 里：键白名单（`_CONFIG_META`，未登记即只读）
        → 值校验与规范化（类型/范围/enum，且**拒绝换行**：否则一个 `\\n` 就能
        往配置里插任意键）→ 落盘前自检（整篇仍可解析 + 该键读回等于新值 +
        行数不变），任一不过就**不写**。写入是「临时文件 → `os.replace`」，
        原文件先备份成 `<名>.bak`。

        `restart_required=true` 表示"面板自己的进程已按新值重置，但 MCP 服务端 /
        CLI / wiki 批次要重启才读到" —— 这不是缺陷，是把 yaml 当真相源的代价，
        UI 必须显式提示（否则会被当成"改了没生效"的 bug）。

        返回 `{ok, changed, path, old_raw, new_raw, restart_required, config_env,
        file, backup}`；`changed=false` 表示新值与原值相同（文件没动）。
        """
        from agentmemhub import config_write as _cw
        try:
            return JSONResponse(_cw.write_key(payload.path, payload.value))
        except _cw.ConfigWriteError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:                  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"配置写回失败：{e}")

    @app.get("/api/memories/{mid}", summary="单条记忆详情（含溯源，供 wiki 引用与时间线跳转）")
    def api_memory_detail(mid: int):
        """按 `distilled_memories.id` 取单条记忆的全文与完整溯源。

        wiki 页面正文里的 `[m<id>]` 就是这张表的主键 —— 面板据此把引用做成可点，
        读者从知识页一眼能落回"这条说法来自哪条记忆、哪次会话、哪一轮"。

        附加字段：
        - `session_uid` / `conversation_title` / `has_conversation`：来自采集库。
          MCP 直写的记忆 `conversation_id` 是占位值（`mcp`/`direct-*`），
          `has_conversation=false` —— 前端**不得**把它渲染成可点会话链接（会 404）
        - `unit_id` / `value` / `manual_value`：记忆索引侧定位与分值，与记忆报表
          同一套锚（`unit:<id>` 是稳定引用）
        - `merged_into`：`status != 'new'` 时指向被归并进的主记忆 id，让读者知道
          "你点的这条其实已经并到另一条了"，而不是以为它凭空消失
        """
        import sqlite3 as _sq
        import time as _time

        from agentmemhub import rag_bridge
        from agentmemhub.distill import DISTILLED_SRC_PREFIX
        st = rag_bridge.settings()
        idx = _sq.connect(f"file:{Path(st.index_db).as_posix()}?mode=ro", uri=True)
        idx.row_factory = _sq.Row
        src = _sq.connect(f"file:{Path(store.db_path).as_posix()}?mode=ro", uri=True)
        src.row_factory = _sq.Row
        try:
            # 同 `api_memories`：索引库可能还没迁移过（`expires_at` 是 P1b-1 才加的
            # 列），只读连接改不了表 → 缺列时把 TTL 字段降级成"永不过期"。
            has_exp = any(r[1] == "expires_at" for r in idx.execute(
                "PRAGMA table_info(distilled_memories)"))
            has_ignore = any(r[1] == "wiki_ignore_at" for r in idx.execute(
                "PRAGMA table_info(distilled_memories)"))
            exp_sel = " m.expires_at," if has_exp else " 0 AS expires_at,"
            ignore_sel = (" m.wiki_ignore_at," if has_ignore
                          else " NULL AS wiki_ignore_at,")
            row = idx.execute(
                "SELECT m.id, m.source, m.conversation_id, m.slice_key, m.turn_key,"
                " m.type, m.topic, m.content, m.confidence, m.status, m.dedup_of,"
                " m.content_hash, m.model, m.created_at,"
                + ignore_sel +
                " m.source_session_id,"
                + exp_sel +
                " u.id AS unit_id, v.value AS value, v.manual_value AS manual_value"
                " FROM distilled_memories m"
                f" LEFT JOIN units u ON u.src_id = ('{DISTILLED_SRC_PREFIX}' || m.content_hash)"
                " LEFT JOIN unit_values v ON v.unit_id = u.id"
                " WHERE m.id = ?", (mid,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail=f"记忆 #{mid} 不存在")
            out = dict(row)
            meta = src.execute(
                "SELECT session_uid, title FROM conversations"
                " WHERE source = ? AND id = ?",
                (out["source"], out["conversation_id"])).fetchone()
            out["session_uid"] = meta["session_uid"] if meta else None
            out["conversation_title"] = (meta["title"] or "") if meta else ""
            out["has_conversation"] = meta is not None
            out["merged_into"] = out["dedup_of"] if out["status"] != "new" else None
            exp_ = int(out.get("expires_at") or 0)
            out["expires_at"] = exp_
            out["expired"] = bool(exp_ and exp_ <= int(_time.time()))
        finally:
            idx.close()
            src.close()
        return JSONResponse(out)

    @app.post("/api/memories/{mid}/expire",
              summary="取消/续期一条记忆的过期时间（TTL）")
    def api_memory_expire(mid: int, payload: MemoryExpireIn):
        """面板「已过期」徽章上的两个动作（P1b-3）。

        到期只影响**召回面与 wiki 编译输入**，账本从不删行 —— 所以"取消过期"
        不是数据恢复，只是一次 `UPDATE`。两件事值得知道：

        - **续期从当前时刻算**，不叠加旧到期时间（理由见 `MemoryExpireIn`）。
        - **取消过期后投影不会立刻回来**：`expire_units` 早已把 `units` 里的
          双投影删掉，`sync` / 下一次增量会按 `_pending_projection` 补回。
          所以响应带 `needs_reproject`，面板提示"下次增量生效"——而不是
          假装立刻可召回（那会让用户以为按钮没反应）。
        """
        import sqlite3 as _sq
        import time as _time

        from agentmemhub import logs, rag_bridge
        from agentmemhub.distill import DISTILLED_SRC_PREFIX
        st = rag_bridge.settings()
        conn = _sq.connect(str(st.index_db), timeout=15.0)
        conn.row_factory = _sq.Row
        try:
            # 缺列时明确报错而不是让 SQL 抛 500：建列的迁移只有
            # `ensure_distill_schema` 会做（`sync` / 增量），得让用户知道跑什么。
            if not any(r[1] == "expires_at" for r in conn.execute(
                    "PRAGMA table_info(distilled_memories)")):
                raise HTTPException(
                    status_code=503,
                    detail="记忆索引尚未升级（缺 expires_at 列），先跑一次增量或 `sync`")
            row = conn.execute(
                "SELECT m.expires_at, u.id AS unit_id"
                " FROM distilled_memories m"
                f" LEFT JOIN units u ON u.src_id = ('{DISTILLED_SRC_PREFIX}'"
                "  || m.content_hash) WHERE m.id = ?", (mid,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail=f"记忆 #{mid} 不存在")
            act = (payload.action or "").strip().lower()
            new: int | None = None
            if act == "renew":
                days = int(payload.days or 0)
                if not 1 <= days <= 3650:
                    raise HTTPException(status_code=400,
                                        detail="续期天数须在 1~3650 之间")
                new = int(_time.time()) + days * 86400
            elif act != "clear":
                raise HTTPException(
                    status_code=400,
                    detail=f"action 只能是 clear 或 renew，收到 {payload.action!r}")
            conn.execute("UPDATE distilled_memories SET expires_at = ? WHERE id = ?",
                         (new, mid))
            conn.commit()
            needs_reproject = act in ("clear", "renew") and row["unit_id"] is None
            logs.record(f"记忆 TTL {act}：#{mid} → "
                        + (f"至 {new}" if new else "永不过期")
                        + ("（待重新投影）" if needs_reproject else ""))
            return JSONResponse({"ok": True, "id": mid, "action": act,
                                 "expires_at": new or 0,
                                 "needs_reproject": needs_reproject})
        finally:
            conn.close()

    @app.post("/api/engine/weight", summary="记忆手动加权 ⭐（锁定不衰减）")
    def api_engine_weight(traceId: str = Query(..., description="记忆 id"),
                         value: float | None = Query(default=None,
                                                     gt=0.0, le=1.0,
                                                     description="权重 (0,1]；0 不是加权而是归档，请走生命周期接口")):
        """手动加权：用户锁定某条记忆的价值分（0~1；不传=清除手动设定）。

        0 不再是“半归档入口”：它会只锁召回层、退不掉 wiki。要归档请走
        生命周期接口（双层退场）；这里只接受 (0, 1]。

        锁定后的分**优先于自动聚合值，且不随时间衰减**——用户意志优先于
        新陈代谢。value 与记忆来源初始分（Agent 主动写入 0.6 / 蒸馏 0.3）
        的关系：初始分只是起点，手动加权是用户对起点的覆盖。
        """
        import sqlite3 as _sq

        from agentmemhub import logs, engine_api
        from agentmemhub.rag import memstore
        from agentmemhub import rag_bridge
        if engine_api.auth_state() is None:
            raise HTTPException(
                status_code=503,
                detail="记忆索引不可用（检查 database/session_rag.db 与 models/）")
        st = rag_bridge.settings()
        conn = _sq.connect(str(st.index_db), timeout=15.0)
        try:
            uid = rag_bridge.resolve_unit_id(conn, traceId)
            if uid is None:
                raise HTTPException(status_code=404, detail=f"记忆不存在：{traceId}")
            r = memstore.set_manual_value(conn, uid, value)
        finally:
            conn.close()
        logs.record(f"记忆加权：trace={traceId} → "
                    + ("清除手动设定" if value is None else f"锁定 {value}"))
        return JSONResponse({"ok": True, "traceId": traceId, **r})

    @app.get("/api/engine/traces", summary="近期记忆轨迹")
    def api_engine_traces(limit: int = Query(default=8, ge=1, le=50, description="返回条数（1~50）"),
                         offset: int = Query(default=0, ge=0, description="跳过前 N 条（分页）")):
        """转发最近记忆列表（时间线，纯 SQL 侧）。"""
        from agentmemhub import engine_api
        _require_engine()
        try:
            res = engine_api.engine_request(
                "GET", f"/api/v1/traces?limit={limit}&offset={offset}&groupByTurn=1",
                timeout=15)
        except engine_api.EngineAuthError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"engine query failed: {e}")
        traces = [
            {"id": t.get("id"), "ts": t.get("ts"),
             "userText": (t.get("userText") or "")[:200],
             "agentText": (t.get("agentText") or "")[:200],
             "value": t.get("value"), "episodeId": t.get("episodeId"),
             "manualValue": t.get("manualValue")}
            for t in (res.get("traces") or [])
        ]
        return JSONResponse({"total": res.get("total"), "offset": offset,
                             "traces": traces})

    # ------------------------------------------------------------------
    # 记忆生命周期（M3）：候选 / 归档 / 恢复 / 冲突队列
    #
    # ⚠️ 归档与恢复**不复用** `/api/engine/weight`：那个只写 `unit_values`
    # （退召回层），退不掉 wiki 编译层 —— 正是 `memory-lifecycle.md` §11.5
    # 踩过的"归档了但 wiki 还在教旧结论"。这里统一经 `agentmemhub/lifecycle.py`，
    # 与 CLI 共用同一份实现，避免两处口径漂移。
    # ------------------------------------------------------------------

    def _lifecycle_ids(payload: dict) -> list[int]:
        raw = payload.get("ids")
        if not isinstance(raw, list):
            raise HTTPException(status_code=400, detail="ids 必须是整数数组")
        try:
            return [int(x) for x in raw]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 必须是整数数组")

    def _lifecycle_db():
        from agentmemhub.paths import index_db
        return index_db()

    @app.get("/api/lifecycle/summary",
             summary="记忆生命周期概览（候选/已归档/锁定/冲突）")
    def api_lifecycle_summary(days: int = Query(default=90, ge=1, le=3650)):
        """面板顶部的数字条：候选多少、已归档多少、冲突待处置多少。"""
        from agentmemhub import lifecycle
        try:
            return JSONResponse(lifecycle.summary(_lifecycle_db(), days=days))
        except Exception as e:                      # 索引库不可读 → 503 而非 500
            raise HTTPException(status_code=503, detail=f"生命周期概览失败：{e}")

    @app.get("/api/lifecycle/stale",
             summary="生命周期候选清单（已排除归档/锁定，带 tier）")
    def api_lifecycle_stale(days: int = Query(default=90, ge=1, le=3650),
                            limit: int = Query(default=200, ge=1, le=2000)):
        """候选 = 创建满 N 天 + 最近 N 天零命中的记忆，**排除用户已表过态的**。

        `tier` 只有两层（`conflict_old` / `never_hit`）——实测同源记忆价值分
        完全相同，没有更多可计算区分度（见 `memory-lifecycle.md` §12.3）。
        """
        from agentmemhub import lifecycle
        try:
            rows = lifecycle.stale_candidates(_lifecycle_db(), days=days,
                                              limit=limit)
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"候选清单失败：{e}")
        return JSONResponse({"days": days, "count": len(rows), "items": rows})

    @app.post("/api/lifecycle/archive",
              summary="归档记忆（召回 + wiki 双层退场，可逆）")
    def api_lifecycle_archive(payload: dict = Body(...)):
        """body：`{"ids": [unit_id...], "reason": "..."}`

        归档 = `manual_value=0`（召回退场）+ `wiki_ignore_at`（编译退场）
        + 按 `content_hash` 把双投影**一起锁**。响应是三段式
        （`changed` / `skipped` / `errors`），**部分失败必须能看见**。

        ⚠️ **不自动触发 wiki 重编**：align 会把它判成 `removed`，下次增量会重编
        受影响页面 —— 那笔花费由用户在面板上决定什么时候付。
        """
        from agentmemhub import lifecycle
        ids = _lifecycle_ids(payload)
        try:
            r = lifecycle.archive_units(_lifecycle_db(), ids, by="panel",
                                        reason=str(payload.get("reason") or ""))
        except ValueError as e:                     # 超过 MAX_BATCH
            raise HTTPException(status_code=400, detail=str(e))
        return JSONResponse({"ok": not r["errors"], **r})

    @app.post("/api/lifecycle/restore",
              summary="恢复归档（清 manual_value 与 wiki_ignore_at）")
    def api_lifecycle_restore(payload: dict = Body(...)):
        """body：`{"ids": [unit_id...]}`

        恢复后 align 会把该记忆判成 `added`，**下次增量会重编受影响页面**。
        """
        from agentmemhub import lifecycle
        ids = _lifecycle_ids(payload)
        try:
            r = lifecycle.restore_units(_lifecycle_db(), ids, by="panel")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return JSONResponse({"ok": not r["errors"], **r})

    @app.get("/api/lifecycle/archived",
             summary="已归档条目（最近归档在前，供恢复）")
    def api_lifecycle_archived(limit: int = Query(default=200, ge=1, le=1000)):
        """`manual_value = 0` 的条目。双投影已去重（保留 `dst_`）。"""
        from agentmemhub import lifecycle
        try:
            rows = lifecycle.archived_units(_lifecycle_db(), limit=limit)
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"已归档列表失败：{e}")
        return JSONResponse({"count": len(rows), "items": rows})

    @app.get("/api/lifecycle/conflicts",
             summary="冲突队列（带两侧正文摘要与规则证据）")
    def api_lifecycle_conflicts(
            status: str = Query(default="open",
                                description="open / superseded / kept_both / "
                                            "dismissed；空=全部"),
            limit: int = Query(default=50, ge=1, le=500)):
        from agentmemhub import lifecycle
        try:
            rows = lifecycle.list_conflicts(_lifecycle_db(), status=status,
                                            limit=limit)
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"冲突列表失败：{e}")
        return JSONResponse({"status": status, "count": len(rows),
                             "items": rows})

    @app.post("/api/lifecycle/conflicts/{conflict_id}/resolve",
              summary="处置一条冲突（superseded / kept_both / dismissed）")
    def api_lifecycle_resolve(conflict_id: int, payload: dict = Body(...)):
        """body：`{"action": "...", "reason": "..."}`

        `superseded` 会**归档旧方**（与 `/api/lifecycle/archive` 同一条底层路径）；
        另外两个只打标记。三者都可逆（归档走恢复接口）。
        """
        from agentmemhub import lifecycle
        action = str(payload.get("action") or "").strip()
        if action not in ("superseded", "kept_both", "dismissed"):
            raise HTTPException(
                status_code=400,
                detail="action 必须是 superseded / kept_both / dismissed")
        try:
            r = lifecycle.resolve_conflict(
                _lifecycle_db(), conflict_id, action,
                reason=str(payload.get("reason") or ""), by="panel")
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return JSONResponse(r)

    # ------------------------------------------------------------------
    # 数据操作后台任务（ingest / 写入记忆 / 评分 / 清洗 / 补向量）：耗时
    # 操作放后台线程，前端轮询状态；同一时刻只允许一个任务（避免并发写库）
    # ------------------------------------------------------------------

    @app.get("/api/admin/overview", summary="记忆操作四步现状总览（提取/清洗/蒸馏/写入）")
    def api_admin_overview():
        """「记忆操作」四个子页共用的只读现状快照。

        一次聚合：
        - ingest：开关、各 Agent 来源是否定位到数据源、库内会话数、上次提取
          水位与计数、按与 run_ingest 相同的口径算出的「新数据预判」；
        - clean：系统注入事件数（与 clean --dry-run 同源统计）；
        - distill：蒸馏记忆总数 / 来源分布 / 最近产出时间（索引库只读）；
        - push：向量化 units 数与健康巡检（engine_request /api/v1/health）。

        每段独立兜底 —— 任一探测失败只让该段为空/带 error，不拖垮整个接口。
        """
        import sqlite3
        from agentmemhub import adapters as _adapters
        from agentmemhub import engine_api, rag_bridge, watermarks
        from agentmemhub.config import config as _cfg

        wm_state = watermarks.load_state(_cfg().data_dir)
        last_ingest = wm_state.get("last_ingest") or {}
        wm_sources = last_ingest.get("sources") or {}
        consumed = wm_state.get("consumed") or {}

        # ---- 提取 ----
        ingest: dict[str, Any] = {
            "enabled": bool(getattr(_cfg(), "ingest_enabled", True)),
            "sources": [], "located": 0, "total": 0,
        }
        stored: dict[str, dict[str, float]] = {}
        store = Store()
        try:
            for row in store.list_conversations():
                stored.setdefault(row["source"], {})[str(row["id"])] = float(row["updated_at"] or 0)
        finally:
            store.close()
        try:
            all_adapters = list(_adapters.all_adapters())
        except Exception:
            all_adapters = []
        ingest["total"] = len(all_adapters)
        for a in all_adapters:
            src = a.source
            hist = wm_sources.get(src) or {}
            item: dict[str, Any] = {
                "source": src, "label": getattr(a, "label", "") or src,
                "located": False, "path": "", "convCount": len(stored.get(src) or {}),
                "lastTs": hist.get("ts"), "lastCounts": hist.get("counts"),
                "pending": None, "pendingState": "unlocated",
            }
            try:
                p = a.locate()
            except Exception:
                p = None
            if p is not None:
                item["located"] = True
                item["path"] = str(p)
                ingest["located"] += 1
                wm_ts = float(hist.get("ts") or 0)
                try:
                    fresh = a.source_freshness(p)
                    listed = a.list_sessions(p)
                except Exception:
                    fresh = None
                    listed = None
                force = bool(fresh is not None and wm_ts and fresh > wm_ts + 1.0)
                if listed is None or force:
                    item["pendingState"] = "full"
                else:
                    plan = {"added": 0, "updated": 0}
                    known_ts = stored.get(src) or {}
                    for entry in listed:
                        sid = str(entry.get("id"))
                        ts = entry.get("updated_at") or 0
                        if sid not in known_ts:
                            plan["added"] += 1
                        elif ts > known_ts[sid] + 5.0:   # 与 cli._MTIME_TOL 同口径
                            plan["updated"] += 1
                    item["pending"] = plan
                    item["pendingState"] = (
                        "updates" if (plan["added"] or plan["updated"]) else "none")
            ingest["sources"].append(item)

        # ---- 清洗 ----
        clean: dict[str, Any] = {"total": 0, "convs": 0, "sources": [],
                                 "lastTs": consumed.get("clean")}
        store = Store()
        try:
            rows = store.system_event_counts()
            clean["sources"] = [
                {"source": r["source"], "n": int(r["n"] or 0), "convs": int(r["convs"] or 0)}
                for r in rows]
            clean["total"] = sum(s["n"] for s in clean["sources"])
            clean["convs"] = sum(s["convs"] for s in clean["sources"])
        finally:
            store.close()

        # ---- 蒸馏 / 写入 ----
        distill: dict[str, Any] = {"memories": 0, "sources": [],
                                   "maxCreatedAt": None, "ok": False}
        push: dict[str, Any] = {"units": 0, "coverage": None, "engineOnline": False,
                                "healthy": None, "lastTs": consumed.get("push")}
        try:
            db = Path(rag_bridge.settings().index_db)
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                distill["memories"] = int(conn.execute(
                    "SELECT COUNT(*) FROM distilled_memories").fetchone()[0] or 0)
                distill["sources"] = [
                    {"source": r[0] or "", "n": int(r[1] or 0)}
                    for r in conn.execute(
                        "SELECT source, COUNT(*) FROM distilled_memories "
                        "GROUP BY source ORDER BY COUNT(*) DESC").fetchall()]
                distill["maxCreatedAt"] = conn.execute(
                    "SELECT MAX(created_at) FROM distilled_memories").fetchone()[0]
                distill["ok"] = True
            finally:
                conn.close()
        except Exception as e:
            distill["error"] = str(e)

        try:
            st = engine_api.daemon_status()
            push["engineOnline"] = bool(st.get("online"))
            sm = st.get("summary") or {}
            push["units"] = int(sm.get("traces") or 0)
            push["coverage"] = sm.get("coverage")
            if push["engineOnline"]:
                h = engine_api.engine_request("GET", "/api/v1/health", timeout=15)
                push["healthy"] = bool(h.get("healthy", h.get("ok")))
                push["units"] = int(h.get("units") or push["units"])
                push["issues"] = list(h.get("issues") or [])
        except Exception as e:
            push["error"] = str(e)

        return JSONResponse({"ingest": ingest, "clean": clean,
                             "distill": distill, "push": push})

    @app.post("/api/admin/ingest", summary="提取会话入库（长任务，默认会话级增量）")
    def api_admin_ingest(source: str = Query(default="", description="限定某个 Agent 来源（留空=全部）"),
                         sources: str = Query(default="", description="逗号分隔的 Agent 来源列表（给定时优先于 source）"),
                         full: bool = Query(default=False, description="整源重扫（忽略会话级增量）"),
                         signature: str = Query(default="", description="并发签名（防止重复提交）")):
        from agentmemhub import adapters, cli
        from agentmemhub import logs
        from agentmemhub.web import tasks
        known = [a.source for a in adapters.all_adapters()]
        if sources.strip():
            picked = [s.strip() for s in sources.split(",") if s.strip()]
        elif source.strip():
            picked = [source.strip()]
        else:
            picked = []
        unknown = [s for s in picked if known and s not in known]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"未知的 Agent 来源：{'、'.join(unknown)}")
        parts = ([f"全量重扫·{'、'.join(picked)}"] if (full and picked)
                 else (["全量重扫"] if full else ([f"{'、'.join(picked)}"] if picked else [])))
        name = f"提取会话{'（' + '|'.join(parts) + '）' if parts else ''}"
        job = _submit_no_cancel(name, _logged_task(
            name, _run_ingest_fn(cli, adapters, picked, signature, full)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.post("/api/admin/push", summary="向量化写入记忆索引（长任务）")
    def api_admin_push(source: str = Query(default="", description="限定某个 Agent 来源（留空=全部）")):
        """写入记忆：把采集库会话向量化写入记忆索引（后台任务）。"""
        from agentmemhub import cli, engine_api
        from agentmemhub import logs
        from agentmemhub.web import tasks
        if engine_api.auth_state() is None:
            raise HTTPException(status_code=503, detail="记忆索引不可用（检查 database/session_rag.db 与 models/）")
        name = f"写入记忆索引{'（' + source + '）' if source else ''}"
        job = _submit_no_cancel(name, _logged_task(name, _run_push_fn(cli, source)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.get("/api/admin/job", summary="查询当前长任务状态")
    def api_admin_job():
        from agentmemhub.web import tasks
        return JSONResponse({"job": tasks.status()})

    @app.post("/api/admin/job/cancel", summary="请求取消当前长任务（协作式）")
    def api_admin_job_cancel(job_id: str = Query(default="", description="任务 id（空=当前任务）")):
        """请求取消当前长任务。

        **不是立刻停**：`tasks.cancel()` 只置旗标，任务在下一个检查点（循环迭代）退出。
        这样做的理由写在 `web/tasks.py` 的模块 docstring 里 —— Python 无法安全终止
        线程，硬杀一个正在写 sqlite 事务的线程就是库损坏；而且单槽必须等线程真正
        结束才释放，否则"取消 + 立即提交新任务"会变成两个线程写同一份产物。
        """
        from agentmemhub import logs
        from agentmemhub.web import tasks
        out = tasks.cancel(job_id)
        if not out.get("ok"):
            raise HTTPException(status_code=409, detail=out.get("reason") or "无法取消")
        logs.record(f"请求取消任务：{out['id']}")
        return JSONResponse(out)

    @app.post("/api/admin/score", summary="LLM 批量评分（长任务；当前入口已隐藏）")
    def api_admin_score(limit: int = Query(default=0, ge=0, description="最多评多少条（0=全部）"),
                        dryRun: bool = Query(default=False, description="只评估不写分")):
        """LLM 批量自动评分历史记忆（后台任务，实时进度）。需记忆索引可用且已配置 LLM。"""
        from agentmemhub import cli, logs, engine_api
        from agentmemhub.web import tasks
        if engine_api.auth_state() is None:
            raise HTTPException(status_code=503, detail="记忆索引不可用（检查 database/session_rag.db 与 models/）")
        name = f"自动评分历史记忆{'（上限 ' + str(limit) + ' 条）' if limit else ''}"
        job = _submit_no_cancel(name, _logged_task(
            name, _run_score_fn(cli, limit, dryRun)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.post("/api/admin/clean", summary="清洗系统注入事件（长任务）")
    def api_admin_clean(source: str = Query(default="", description="限定某个 Agent 来源（留空=全部）")):
        """清洗数据：删除系统注入事件（后台任务，先打印统计再执行）。"""
        from agentmemhub import cli
        from agentmemhub import logs
        from agentmemhub.web import tasks
        name = f"清洗注入数据{'（' + source + '）' if source else ''}"
        job = _submit_no_cancel(name, _logged_task(
            name, _run_clean_fn(cli, source)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.post("/api/admin/exclude", summary="批量排除记忆（长任务）")
    def api_admin_exclude(body: "ExclusionBatchIn"):
        """批量设为不写入记忆（后台任务：落标记 + 逐会话清索引）。"""
        from agentmemhub import logs
        from agentmemhub.web import tasks
        name = f"批量排除记忆（{len(body.items)} 个会话）"
        job = _submit_no_cancel(name, _logged_task(
            name, _run_exclude_fn(body.items, body.turn_key)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.post("/api/admin/distill", summary="记忆蒸馏（长任务，幂等可重跑）")
    def api_admin_distill(source: str = Query(default="", description="限定某个 Agent 来源（留空=全部）"),
                          limit: int = Query(default=0, ge=0, description="最多处理多少个会话（0=全部，按正文量降序）"),
                          dryRun: bool = Query(default=False, description="只蒸馏不落库（预览产物与成本）")):
        """记忆蒸馏：LLM 把原始会话提炼为结构化记忆（后台任务，实时进度）。

        需 llm 段已配置；幂等（重跑跳过已完成切片），失败切片不登记、重跑可补。
        """
        from agentmemhub import logs, engine_api
        from agentmemhub.web import tasks
        if engine_api.auth_state() is None:
            raise HTTPException(
                status_code=503,
                detail="记忆索引不可用（检查 database/session_rag.db 与 models/）")
        name = ("记忆蒸馏" + ("（预览）" if dryRun else "")
                + (f"（{source}）" if source else ""))
        job = _submit_no_cancel(name, _logged_task(
            name, _run_distill_fn(source, limit, dryRun)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.post("/api/admin/rebuild", summary="补齐缺失向量（长任务，仅 repair）")
    def api_admin_rebuild(mode: str = Query(default="repair",
                                            pattern="^(repair)$",
                                            description="仅支持 repair=只补缺失向量；全量重嵌用 rag.cli reembed --model")):
        """补向量：给每个写入模型的缺失向量补嵌（后台任务，逐轮进度）。"""
        from agentmemhub import logs, engine_api
        from agentmemhub.web import tasks
        if engine_api.auth_state() is None:
            raise HTTPException(status_code=503, detail="记忆索引不可用（检查 database/session_rag.db 与 models/）")
        name = f"补向量（{mode}）"
        job = _submit_no_cancel(name, _logged_task(name, _run_rebuild_fn(mode)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    # ---- 知识库浏览（面板「wiki知识库」页）--------------------------------
    # 与上面这组"运维动作"（补跑/丢弃/触发器/批次）不同：这里是**读**，
    # 数据来自磁盘上的页面产物，不碰索引库、不触发任何重编。
    @app.get("/api/wiki/pages", summary="知识库页面清单（L2 蒸馏 + 外部投喂，按域分组）")
    def api_wiki_pages(
        origin: str = Query(default="",
                            description="native=蒸馏L2 | external=外部投喂 | 留空=全部"),
        domain: str = Query(default="", description="域（目录名）；留空=全部"),
        q: str = Query(default="", description="标题关键字"),
        page: int = Query(default=1, ge=1, description="页码，从 1 起"),
        page_size: int = Query(default=100, ge=1, le=500, description="每页条数"),
    ):
        """知识库页面清单 —— **以磁盘为准**（不查投影表）。

        为什么不用索引库：投影（`wiki --action index-pages`）是**运维动作、会滞后** ——
        2026-10-18 实测：磁盘 424 页 / 投影 399 行。面板要看的是**知识库本身**，
        不该随"有没有跑过投影"起落；"能不能被召回"是另一件事。
        """
        from agentmemhub.web import wiki_pages
        try:
            return JSONResponse(wiki_pages.list_pages(
                origin=origin, domain=domain, q=q,
                page=page, page_size=page_size))
        except wiki_pages.WikiPageError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/wiki/page", summary="读一页知识库正文（markdown → HTML）")
    def api_wiki_page(path: str = Query(...,
                                        description="页面绝对路径（必须在知识库根内）")):
        """读单页：返回 frontmatter + 原始 markdown + 渲染后的 HTML 片段。

        ⚠️ `path` **只允许在 `page_roots()` 之内** —— 面板是本地服务，
        但"能读任意路径"这种口子不该存在（`?path=C:\\Windows\\win.ini` 直接 400）。
        """
        from agentmemhub.web import wiki_pages
        try:
            return JSONResponse(wiki_pages.read_page(path))
        except wiki_pages.WikiPageError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/wiki/failures", summary="查询 LLM Wiki 失败清单（按原因分类）")
    def api_wiki_failures(out: str = Query(..., description="wiki 产出目录（失败清单在其下）"),
                          stage: str = Query(default="", description="l1 / l2；留空=全部阶段")):
        """查 LLM Wiki 编译的失败清单（结构化）。

        `needs_manual=True` 表示存在 quota/auth/model 这类**重试无意义**的错误，
        调用方应直接提示用户去处理，而不是继续补跑。
        """
        from agentmemhub import wiki
        out = _wiki_out_guard_any(out)
        return JSONResponse(wiki.failures_summary(out, stage))

    @app.post("/api/wiki/retry", summary="定向补跑 wiki 失败项（长任务）")
    def api_wiki_retry(out: str = Query(..., description="wiki 产出目录（失败清单在其下）"),
                       stage: str = Query(default="", description="l1 / l2；留空=按依赖顺序补两级"),
                       src: str = Query(default="", description="第二级补跑必需：第一级产出目录"),
                       workers: int = Query(default=0, ge=0, description="并发数（0=用配置）")):
        """定向补跑 wiki 失败项（后台任务，实时进度）。

        只重跑失败清单里**未解决**的目标，不全量重来。
        stage 留空 = 按依赖顺序补跑两级（第一级在前，它的产出是第二级的输入）。
        """
        from agentmemhub import logs, wiki
        from agentmemhub.web import tasks
        if stage == "l2" and not src:
            raise HTTPException(status_code=400,
                                detail="第二级补跑需要 src（第一级产出目录）")
        out = _wiki_out_guard_any(out)
        if src:
            src = _wiki_out_guard(src, "out_l1")
        name = f"LLM Wiki 补跑失败项（{stage or '全部'}）"
        job = _submit_no_cancel(name, _logged_task(
            name, _run_wiki_retry_fn(out, stage, src, workers)))
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}（id={job['id']}）")
        return JSONResponse({"job": job})

    @app.get("/api/wiki/align", summary="对齐审计：wiki 产物与索引库的差距（只读）")
    def api_wiki_align(out: str = Query(default="", description="单个产出目录（L1 或 L2）"),
                       stage: str = Query(default="", description="l1 / l2；留空=按目录全查"),
                       db: str = Query(default="", description="索引库路径；留空=用配置默认"),
                       l1: str = Query(default="", description="第一级产出目录（与 l2 一起给=两级对齐）"),
                       l2: str = Query(default="", description="第二级产出目录")):
        """审计 wiki 与 RAG 库的对齐状态：引用有效性、覆盖度、编译后库的变更。

        有编译清单（manifest_*.json）时能精确 diff 出 新增/变更/失去输入 的记忆
        与脏会话，并给出 `needs_recompile`；无清单则退回引用反推模式。
        只读操作，同步返回。

        **两级要看同步性就同时给 `l1` + `l2`**：两级产物分居两个目录，manifest 名
        固定是 `<目录>/manifest_<stage>.json`，只给一个 `out` 必然只能对上其中一级。
        返回里的 `consistency` 给出同步判定（`l1_ahead` = L2 落后、需要重编 L2）。
        三者都不给则按配置的 `wiki.out_l1` / `wiki.out_l2` 解析。
        """
        from agentmemhub import wiki
        if out:
            out = _wiki_out_guard_any(out)
        if l1:
            l1 = _wiki_out_guard(l1, "out_l1")
        if l2:
            l2 = _wiki_out_guard(l2, "out_l2")
        if db:
            db = _wiki_db_guard(db)
        return JSONResponse(wiki.align(out, stage, db, l1_dir=l1, l2_dir=l2))

    # ---- 待更新记忆的查看与删除（软删除=不进 wiki；硬删除=真删）----------
    # 与 align 的分工：align 回答"差多少"（只有 id 列表、且会截断），
    # 这一组回答"具体是哪几条、内容是什么" —— 让人能判断该不该删。
    # **边界**：只处理**尚未进 wiki** 的记忆。已进 wiki 的硬删会产生死引用，
    # 那属于 docs/memory-deletion.md 的范畴（墓碑 + 引用重映射），此处直接拒绝。

    @app.get("/api/wiki/pending", summary="待 wiki 更新的记忆明细（只读）")
    def api_wiki_pending(out: str = Query(default="", description="L1 产出目录；留空=用配置 wiki.out_l1"),
                         limit: int = Query(default=0, ge=0, description="最多返回几条（0=全部）")):
        from agentmemhub import wiki_pending
        # 省略 out 才表示“用配置”；一旦显式传入，就必须与其它 wiki 端点一样
        # 受产物根守卫约束。缺少这道闸时，伪造 manifest 能把整库记忆算成 added。
        if out:
            out = _wiki_out_guard_any(out)
        return JSONResponse(wiki_pending.pending(l1_dir=out, limit=limit))

    @app.post("/api/wiki/pending/drop", summary="删除待更新的记忆（soft=不进 wiki / hard=真删）")
    def api_wiki_pending_drop(payload: dict = Body(...)):
        """body：`{"ids": [...], "mode": "soft"|"hard", "confirm": bool, "out": "..."}`

        · `soft`：写 `wiki_ignore_at` 标记 —— 记忆**仍然存在、仍然能被召回**，
          只是不再参与 wiki 编译；可 `restore` 取消。
        · `hard`：真删（蒸馏表 + units 投影 + 向量），**不可恢复**，必须
          `confirm: true`。
        """
        from agentmemhub import wiki_pending
        try:
            ids = [int(x) for x in (payload.get("ids") or [])]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 必须是整数数组")
        out = str(payload.get("out") or "")
        if out:
            out = _wiki_out_guard_any(out)
        return JSONResponse(wiki_pending.drop(
            ids=ids, mode=str(payload.get("mode") or "soft"),
            confirm=bool(payload.get("confirm")),
            l1_dir=out))

    @app.get("/api/wiki/pending/ignored", summary="已软删除（不进 wiki）的记忆")
    def api_wiki_pending_ignored(out: str = Query(default=""),
                                 limit: int = Query(default=0, ge=0)):
        from agentmemhub import wiki_pending
        if out:
            out = _wiki_out_guard_any(out)
        return JSONResponse(wiki_pending.ignored(l1_dir=out, limit=limit))

    @app.post("/api/wiki/pending/restore", summary="取消软删除（重新变回待更新）")
    def api_wiki_pending_restore(payload: dict = Body(...)):
        """body：`{"ids": [...], "out": "..."}`"""
        from agentmemhub import wiki_pending
        try:
            ids = [int(x) for x in (payload.get("ids") or [])]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 必须是整数数组")
        out = str(payload.get("out") or "")
        if out:
            out = _wiki_out_guard_any(out)
        return JSONResponse(wiki_pending.restore(ids=ids,
                                                 l1_dir=out))

    @app.post("/api/wiki/update", summary="增量更新 wiki（长任务：只重编脏会话与受影响域）")
    def api_wiki_update(l1: str = Query(..., description="第一级产出目录"),
                        l2: str = Query(..., description="第二级产出目录"),
                        db: str = Query(default="", description="索引库路径；留空=用配置默认"),
                        workers: int = Query(default=0, ge=0, description="并发数（0=用配置）")):
        """RAG 库变化后的增量更新：只重编脏会话的 L1 页与受影响的 L2 域。

        前提：两级都有编译清单（manifest_*.json）。链路：
        align 定位脏会话 → L1 整页重编 → 域映射定位脏域 → L2 增量重编
        → linkfix → manifest 刷新。长任务，后台执行。
        """
        from agentmemhub import logs, wiki
        from agentmemhub.web import tasks
        l1 = _wiki_out_guard(l1, "out_l1")
        l2 = _wiki_out_guard(l2, "out_l2")
        name = "LLM Wiki 增量更新"

        # ⚠️ `tasks.submit` 的契约是 **`fn(emit, meta)`**（见 `web/tasks.py`），
        # 而 `_logged_task` 内部还会再调 `fn(emit_full, meta)` —— 所以这里
        # **必须收两个参数**。2026-10-18 实测事故：写成零参 lambda ⇒ 真机点
        # 「增量更新」立刻报 `lambda() takes 0 positional arguments but 2 were given`
        # （此前前端没接，这条路径从没被真实调用过，测试也覆盖不到）。
        def _run(emit, _meta):
            import json as _json
            import threading

            from agentmemhub import wiki_triggers
            emit("[i] 开始增量更新：L1=%s / L2=%s" % (l1, l2))
            # 进度来自 `logs/wiki.log`（下层只写审计流、没有回调参数，见 `_tail_wiki_log`）
            stop = threading.Event()
            th = threading.Thread(
                target=_tail_wiki_log,
                args=(emit, stop, (_meta or {}).get("id", "")),
                daemon=True)
            th.start()
            # 状态文件留痕：此前面板/CLI 直调 `wiki.update()` **完全不留痕**，
            # 「上次更新」一直显示上一轮（2026-10-19 实测：当天跑过，仍是 10-15）。
            # 标记与触发器路径共用同一套函数（`wiki_triggers.mark_update_*`）。
            wiki_triggers.mark_update_started("manual")
            r: dict = {}
            try:
                r = wiki.update(l1_dir=l1, l2_dir=l2, db=db, workers=workers,
                                should_stop=(_meta or {}).get("should_stop"))
            except Exception as e:              # noqa: BLE001 —— 留痕后原样抛给任务层
                wiki_triggers.mark_update_failed(e)
                raise
            finally:
                stop.set()
                th.join(timeout=2)
            # 只有**真的更新了**才刷新 `last_update_at`（空跑不算，否则触发器
            # 会误判"今天已经更新过"而跳过当天真正需要的更新）
            wiki_triggers.mark_update_finished(
                hook="manual", updated=bool((r or {}).get("updated")))
            if (r or {}).get("aborted"):
                emit("[!] " + str(r["aborted"]))
            emit(_json.dumps(r, ensure_ascii=False, default=str))
            return "增量更新结束"

        # 两小时上限：正常一轮（12 条新记忆）实测 L1 约 33 分钟 + L2 约 50 分钟，
        # 留一倍余量。超时不会杀线程，只在阶段边界收工（见 tasks.py）。
        job = tasks.submit(name, _logged_task(name, _run), timeout_s=7200)
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record(f"提交任务：{name}")
        return JSONResponse({"job": job})

    @app.get("/api/wiki/triggers", summary="查看 wiki 增量更新触发器的配置与状态")
    def api_wiki_triggers_get():
        """触发规则（时点档/定量阈值/每日首次）、当前状态与目标目录。

        规则修改走 PUT 本接口（运行时覆盖，优先级最高，不改动 yaml 文件）。
        检测本身挂在蒸馏写入时，没有后台定时任务。
        """
        from agentmemhub import wiki_triggers
        return JSONResponse(wiki_triggers.status())

    @app.put("/api/wiki/triggers", summary="编辑 wiki 增量更新触发规则")
    def api_wiki_triggers_put(patch: dict = Body(...)):
        """运行时覆盖触发规则（写入状态文件的 overrides 段）。

        可编辑字段：`enabled`、`schedule`（HH:MM 列表）、
        `dirty_memories`（脏记忆阈值）、`first_write_daily`。
        """
        from agentmemhub import wiki_triggers
        try:
            cfg = wiki_triggers.set_overrides(patch)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return JSONResponse({"config": cfg})

    @app.post("/api/wiki/trigger/run", summary="手动执行一次触发检测（可强制）")
    def api_wiki_trigger_run(force: bool = Query(default=False, description="绕过规则强制更新")):
        """立即做一次检测；命中规则（或 force）后在后台任务中执行增量更新。

        规则判定可能触发可达几十分钟的编译，绝不能占住请求线程（前端 60s
        超时后只会报“失败”，后端却仍在跑）。统一提交全局任务槽并返回 job。
        """
        from agentmemhub import wiki_triggers
        from agentmemhub.web import tasks

        def _run(emit, _meta):
            import json as _j
            emit("开始手动触发检测…")
            r = wiki_triggers.run_manual(force=force)
            emit("检测完成：" + str(r.get("action") or r.get("message") or "ok"))
            return _j.dumps(r, ensure_ascii=False, default=str)

        job = tasks.submit("手动触发 wiki 更新", _logged_task("手动触发 wiki 更新", _run),
                           timeout_s=7200)
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        return JSONResponse({"job": job})

    @app.post("/api/wiki/trigger/stop", summary="请求停止正在进行的 wiki 更新（阶段边界生效）")
    def api_wiki_trigger_stop():
        """置跨进程取消旗标；`wiki.update()` 在下个阶段边界收工。

        自动触发跑在 MCP 写入钩子线程、手动触发检测同步跑在请求线程 —— 都不在
        `web.tasks._CURRENT` 里，`/api/admin/job/cancel` 管不到它们。**不硬杀**：
        已写的页面和基线按 `wiki.update()` 的取消语义处理，下轮增量重算。
        """
        from agentmemhub import logs, wiki_triggers
        out = wiki_triggers.request_stop()
        if not out.get("ok"):
            raise HTTPException(status_code=409, detail=out.get("reason") or "无法请求停止")
        logs.record("请求停止 wiki 更新（下一个阶段边界收工）")
        return JSONResponse(out)

    # ---- 离线批处理（MiMo Batch API）----
    # 装配与动作都在 `agentmemhub/batch_ops.py`（与 CLI 共用），这里只做"HTTP 语义 +
    # 渲染"。⚠️ `batch-run` 是**长任务**（落盘含页面投影 + linkfix，实测 90 秒级）→
    # 走后台任务设施，调用方轮询 `/api/admin/job`。
    @app.get("/api/wiki/batch/status", summary="离线批处理：在飞任务状态（只读）")
    def api_wiki_batch_status():
        """在飞任务 + 厂商侧状态 + 进度 + `decide()` 建议。**只读**，不改状态。"""
        from agentmemhub import batch_ops
        try:
            return JSONResponse(batch_ops.status())
        except batch_ops.BatchOpsError as e:
            raise HTTPException(status_code=422, detail=str(e))

    @app.post("/api/wiki/batch/run", summary="离线批处理：推进一段（长任务）")
    def api_wiki_batch_run(
            deadline: float = Query(default=0.0, ge=0,
                                    description="等待厂商的预算秒数（0=不限时）"),
            offline_plan: bool = Query(default=False,
                                       description="细分也走离线（两段式）")):
        """**推进一段**：无在飞 → 提交轮；结果到位 → 交下一段 / 落盘。

        状态机自己判断该做哪一段，所以本接口可反复调（幂等、不会重复付费）。
        """
        from agentmemhub import batch_ops, logs
        from agentmemhub.web import tasks
        try:
            # 前置条件（目录 + 凭据）**在起任务之前**校验：否则只能得到"任务失败"
            batch_ops.precheck()
        except batch_ops.BatchOpsError as e:
            raise HTTPException(status_code=422, detail=str(e))
        name = "离线批处理：推进一段"

        def _run(emit, _meta):      # 同 `api_wiki_update`：tasks.submit 契约是 (emit, meta)
            import json as _json
            import threading
            emit("[i] 推进离线批处理（状态机自判段位）…")
            stop = threading.Event()
            th = threading.Thread(
                target=_tail_wiki_log,
                args=(emit, stop, (_meta or {}).get("id", "")),
                daemon=True)
            th.start()
            try:
                r = batch_ops.run(deadline_s=deadline, offline_plan=offline_plan)
            finally:
                stop.set()
                th.join(timeout=2)
            emit(_json.dumps(r, ensure_ascii=False, default=str))
            return "离线批处理推进结束"

        # 批量推进本身有 deadline 兜底，但**没接入**协作式取消（`batch_ops.run`
        # 内部没有可以安全收工的阶段边界）—— 标成不可取消，免得按钮点了没反应。
        job = tasks.submit(name, _logged_task(name, _run), cancelable=False)
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        logs.record("提交任务：%s" % name)
        return JSONResponse({"job": job})

    @app.post("/api/wiki/batch/cancel", summary="离线批处理：取消并作废所有在飞任务")
    def api_wiki_batch_cancel():
        """取消厂商侧任务并作废本地标记；覆盖的域回到待更新池。"""
        from agentmemhub import batch_ops
        try:
            return JSONResponse(batch_ops.cancel())
        except batch_ops.BatchOpsError as e:
            raise HTTPException(status_code=422, detail=str(e))

    @app.post("/api/wiki/batch/resubmit",
              summary="离线批处理：用原输入文件重提已终局任务")
    def api_wiki_batch_resubmit():
        """平台侧 `validation_failed` / `expired` 后，用**原输入文件**重建任务 ——
        不重跑 L1 编译与归域（那会白花一次实时的钱）。"""
        from agentmemhub import batch_ops
        try:
            return JSONResponse(batch_ops.resubmit())
        except batch_ops.BatchOpsError as e:
            raise HTTPException(status_code=422, detail=str(e))

    @app.get("/api/wiki/batch/checks", summary="离线批处理：检测流水（排障）")
    def api_wiki_batch_checks(limit: int = Query(default=50, ge=1, le=500)):
        """每次收割的流水（何时、跳过原因、结果、耗时）。

        队列快照只有"现在"、没有"历史" —— "上次什么时候查的、为什么没动"靠它。
        """
        from agentmemhub import batch_ops
        try:
            return JSONResponse(batch_ops.checks(limit=limit))
        except batch_ops.BatchOpsError as e:
            raise HTTPException(status_code=422, detail=str(e))

    @app.get("/api/snapshots", summary="列出可回滚快照（索引库 + wiki 产物）")
    def api_snapshots_list():
        """当前全部快照（最新在前）：id、时间、原因、包含部件、大小。

        一份快照 = 索引库整库（蒸馏表/units/评分/向量）+ wiki 产物全目录，
        回滚时作为整体恢复——所有跨库引用关系（dst_ 锚、[m<id>] 溯源、
        manifest 指纹）随之回到同一时点。

        `keep` = 生效的保留上限（配置 snapshot.keep，默认 5），超出自动删最旧。
        """
        from agentmemhub import snapshot
        return JSONResponse({"snapshots": snapshot.list_snapshots(),
                             "keep": snapshot.keep_count()})

    @app.post("/api/snapshots/create", summary="创建快照（同步，秒级）")
    def api_snapshots_create(reason: str = Query(default="", description="快照原因（记录在 meta）")):
        """手动创建一份快照。增量更新前会自动创建，此接口用于其它关键操作前。"""
        from agentmemhub import snapshot
        return JSONResponse(snapshot.create(reason=reason or "手动（面板）"))

    @app.post("/api/snapshots/restore", summary="回滚到指定快照（长任务）")
    def api_snapshots_restore(
            snapshot_id: str = Query(..., description="目标快照 id（见 /api/snapshots）"),
            wiki_only: bool = Query(default=False, description="只回滚 wiki 产物"),
            db_only: bool = Query(default=False, description="只回滚索引库")):
        """回滚 = SQLite 在线 backup 恢复索引库 + wiki 目录暂存后整体换名；
        动手前先自动保存当前状态为保护快照。

        在线恢复由 SQLite 协调 WAL/锁，真冲突返回 BUSY，不以 -wal/-shm
        文件存在与否猜占用，也没有 force 绕过入口。"""
        from agentmemhub import snapshot
        from agentmemhub.web import tasks

        if wiki_only and db_only:
            raise HTTPException(
                status_code=400,
                detail="wiki_only 与 db_only 互斥；只给一个，或都不给（= 全部回滚）")

        def _do(emit, meta) -> str:
            import json as _j
            emit(f"回滚到快照 {snapshot_id} …")
            # 不替换库文件、也无 force：SQLite backup API 正常走锁与 WAL，
            # 不会把别人旧连接里的页缓存变成静默混合库。
            r = snapshot.restore(snapshot_id, wiki_only=wiki_only, db_only=db_only)
            if not r.get("restored"):
                raise RuntimeError("回滚没有恢复任何部件")
            emit(f"已恢复：{r['restored']}")
            return _j.dumps(r, ensure_ascii=False)

        # 回滚**不可取消**：半途停下会留下"半个库 + 半个 wiki"，比跑完危险得多。
        job = tasks.submit(f"回滚快照（{snapshot_id}）", _logged_task("回滚快照", _do),
                           cancelable=False)
        if job is None:
            raise HTTPException(status_code=409, detail="已有任务在运行，请等待完成")
        return JSONResponse({"job": job})

    @app.get("/api/logs", summary="近期操作日志")
    def api_logs(limit: int = Query(default=100, ge=1, le=500, description="返回条数（上限 500）")):
        """统一操作日志（面板控制/任务执行的最近记录，内存 + JSONL 留痕）。"""
        from agentmemhub import logs
        return JSONResponse({"logs": logs.recent(limit)})

    # ---- 外部投喂（feed）----
    # 装配与动作都在 `agentmemhub/feed/service.py`（与 CLI 共用），这里只做
    # "HTTP 语义 + 渲染" —— 与 `batch_ops` 同一套分工，不在网关里重写流程。
    # ⚠️ 单条投喂是秒级 → 同步返回；**批量是长任务**（几百个文件、分钟级）→
    # 走后台任务设施，调用方轮询 `/api/admin/job`（与 `/api/admin/*` 同约定）。
    @app.get("/api/feed/formats", summary="投喂：当前允许的格式（看板渲染勾选项）")
    def api_feed_formats():
        """返回**生效清单 + 来源 + 三层原始值** —— 看板要能显示"这是谁定的"。"""
        from agentmemhub.feed import formats as F
        return JSONResponse(F.state())

    @app.put("/api/feed/formats", summary="投喂：调整允许的格式（写运行时覆盖）")
    def api_feed_formats_put(payload: FeedFormatsIn):
        """运行时覆盖（写状态文件，**不改用户的 yaml**）。

        `exts` 不传 = 清除覆盖回到 yaml/默认；传清单 = 只允许这些（后缀，大小写不敏感）。
        """
        from agentmemhub.feed import formats as F
        return JSONResponse(F.set_overrides(payload.exts))

    @app.post("/api/feed/add", summary="投喂：投喂一项（path / data / url / text 四种形态）")
    def api_feed_add(payload: FeedAddIn):
        from agentmemhub.feed import service as svc
        lines: list[str] = []
        r = svc.ingest_any(source=payload.input, value=payload.value,
                           filename=payload.filename, encoding=payload.encoding,
                           kind=payload.kind, force=payload.force,
                           dry_run=payload.dry_run, log=lines.append)
        # 失败也返回 200 + `ok=false`：投喂失败是**业务结果**不是传输错误，
        # 调用方要看的是 `error_kind`（决定处置），不该被 HTTP 状态码绕一层。
        return JSONResponse({**r, "log": lines})

    @app.post("/api/feed/upload", summary="投喂：直接上传文件字节（multipart）")
    async def api_feed_upload(file: UploadFile = File(...),
                              kind: str = Form(default=""),
                              force: bool = Form(default=False),
                              dry_run: bool = Form(default=False)):
        """二进制直传通道 —— 客户端不必自己 base64（大文件省 1/3 体积）。"""
        from agentmemhub.feed import service as svc
        blob = await file.read()
        lines: list[str] = []
        r = svc.ingest_any(source="data", value=blob,
                           filename=file.filename or "", kind=kind,
                           force=force, dry_run=dry_run, log=lines.append)
        return JSONResponse({**r, "log": lines})

    @app.post("/api/feed/scan", summary="投喂：扫描目录列可投喂项（只读，不写盘）")
    def api_feed_scan(payload: FeedBatchIn):
        """先给人看"哪些能进、哪些被格式挡掉、各多少"，再决定投不投。

        用户明确要求"先筛选再落库"，所以这一步与投喂**分开**。
        """
        from agentmemhub.feed import service as svc
        return JSONResponse(svc.scan_targets(
            roots=payload.roots or payload.paths,
            recursive=payload.recursive, limit=payload.limit))

    @app.post("/api/feed/batch", summary="投喂：批量投喂（**长任务**）")
    def api_feed_batch(payload: FeedBatchIn):
        import json as _json

        from agentmemhub.feed import service as svc
        from agentmemhub.web import tasks

        def run(emit, meta):
            job_id = meta["id"]

            def on_progress(done: int, total: int, label: str) -> None:
                tasks.set_progress(job_id, {
                    "done": done, "total": total,
                    "pct": int(done * 100 / max(1, total)), "label": label})
                if done:
                    emit("[%d/%d] %s" % (done, total, label))
                else:
                    emit("开始批量投喂：共 %d 项" % total)

            out = svc.ingest_batch(
                roots=payload.roots or None, paths=payload.paths or None,
                recursive=payload.recursive, force=payload.force,
                dry_run=payload.dry_run, limit=payload.limit,
                on_progress=on_progress, log=lambda s: emit(str(s)))
            for e in out["errors"][:50]:
                emit("[x] %s：[%s] %s" % (e["path"], e["error_kind"], e["error"][:120]))
            emit("完成：成功 %d / 幂等跳过 %d / 失败 %d（共 %d）%s"
                 % (out["ok"], out["skipped"], out["failed"], out["total"],
                    "（dry-run 未写盘）" if out["dryRun"] else ""))
            # 终态结构化结果（前端从 job.output 之外还能拿到机器可读的汇总）
            return _json.dumps({"total": out["total"], "ok": out["ok"],
                                "skipped": out["skipped"], "failed": out["failed"],
                                "dryRun": out["dryRun"],
                                "byExt": out["byExt"],
                                "errors": out["errors"][:50]},
                               ensure_ascii=False, indent=2)

        # 投喂批量跑的是"逐个素材转译+落库"，中途停下会让素材停在半转换态，
        # 所以不接协作式取消（用户要撤可用单个素材的"撤下"）。
        job = tasks.submit("feed-batch", run, cancelable=False)
        if job is None:
            raise HTTPException(status_code=409, detail="已有长任务在运行")
        return JSONResponse({"job": job})

    @app.get("/api/feed/list", summary="投喂：素材列表")
    def api_feed_list(status: str = Query(default="", description="按状态筛"),
                      low_quality: bool = Query(default=False, description="只列低质量/有告警"),
                      limit: int = Query(default=0, description="最多几条（0=全部）")):
        from agentmemhub.feed import service as svc
        return JSONResponse({"items": svc.list_materials(
            status=status, low_quality=low_quality, limit=limit)})

    @app.get("/api/feed/show/{doc_id}", summary="投喂：单条详情")
    def api_feed_show(doc_id: str):
        from agentmemhub.feed import service as svc
        m = svc.get_material(doc_id)
        if not m:
            raise HTTPException(status_code=404, detail="没有这条素材：%s" % doc_id)
        return JSONResponse(m)

    @app.get("/api/feed/content/{doc_id}",
             summary="投喂：转换后的正文（服务端渲染为 HTML）")
    def api_feed_content(doc_id: str):
        """把交付物 md 渲染成 HTML，供详情页直接展示。

        为什么服务端渲染而不是让前端取 md 自己转：面板里没有 markdown 渲染器，
        浏览页的正文一直是 `mdmini` 渲染好再返回的。再引一套前端渲染器，
        markdown 就有两处真相，必然漂移（本项目在"两处各写一份"上踩过多次）。
        """
        from fastapi import HTTPException

        from agentmemhub import mdmini
        from agentmemhub.config import config as _cfg
        from agentmemhub.feed import service as svc
        from agentmemhub.web import wiki_pages as _wiki_pages

        m = svc.get_material(doc_id)
        if not m:
            raise HTTPException(status_code=404, detail="没有这条素材：%s" % doc_id)
        kb = str(m.get("kb_path") or "").strip()
        if not kb:
            raise HTTPException(
                status_code=409,
                detail="这条素材还没有交付物（状态：%s）" % (m.get("status") or "未知"))
        # kb_path 来自登记表，登记表是**可写数据** —— 不能当可信输入直接用
        root = _cfg().feed_paths()["kb"].resolve()
        target = Path(kb).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="交付物路径越界：%s" % kb)
        if not target.is_file():
            raise HTTPException(status_code=404, detail="交付物文件不在了：%s" % kb)
        text = target.read_text(encoding="utf-8", errors="replace")
        # 交付物是「frontmatter + 正文」；frontmatter 是给下游读的溯源字段，
        # 直接丢给 mdmini 会渲染成一串 `---` 和 `title: ...` 段落（浏览页早就
        # 剥掉了，这里必须一致）。
        meta, body = _wiki_pages._split_frontmatter(text)
        return JSONResponse({
            "doc_id": doc_id,
            "title": m.get("title") or "",
            "chars": len(body),
            "frontmatter": meta,
            "html": mdmini.render(body, title=str(m.get("title") or "")),
        })

    @app.post("/api/feed/retry", summary="投喂：重转（来源不可达时自动回落原件）")
    def api_feed_retry(payload: FeedIdIn):
        from agentmemhub.feed import service as svc
        return JSONResponse(svc.retry(payload.doc_id, log=lambda *_: None))

    @app.post("/api/feed/retract", summary="投喂：撤下（可恢复；原件保留）")
    def api_feed_retract(payload: FeedIdIn):
        from agentmemhub.feed import service as svc
        return JSONResponse(svc.retract(payload.doc_id, log=lambda *_: None))

    @app.post("/api/feed/forget", summary="投喂：清除登记（purge=true 才连原件删）")
    def api_feed_forget(payload: FeedIdIn):
        from agentmemhub.feed import service as svc
        return JSONResponse(svc.forget(payload.doc_id, purge=payload.purge,
                                       log=lambda *_: None))

    @app.get("/api/feed/lint", summary="投喂：确定性体检（P0>0 表示数据不一致）")
    def api_feed_lint(with_index: bool = Query(default=True, description="是否检查投影")):
        from agentmemhub.feed import lint as L
        return JSONResponse(L.run_lint(with_index=with_index))

    # ---- 静态页面（index.html 由 StaticFiles html=True 自动兜底 /）----
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")

    return app
