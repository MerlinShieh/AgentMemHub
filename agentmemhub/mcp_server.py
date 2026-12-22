"""AgentMemHub MCP 记忆网关（stdio / Streamable HTTP 双传输）。

把本地记忆引擎的语义检索/读写包装成 MCP server，挂在
ZCode / OpenCode / Claude Code 等支持 MCP 的 Agent harness 上。

设计原则：
- 引擎随进程内直调，无守护进程、无端口；
  本网关**只转发请求、从不拉起或停止引擎**，引擎离线时返回明确错误。
- 业务复用 engine_api.engine_request（含自动登录），不写本地库：
  检索/写入全部实时走引擎 HTTP API。
- 协议层（JSON-RPC 处理）与传输层分离，两种传输共用同一份逻辑。

传输方式：
- **stdio**（默认）：`python -m agentmemhub mcp`，由 Agent host 拉起子进程
  使用；本地个人场景。可用 console script `agentmemhub-mcp`（PATH 内）。
- **Streamable HTTP**（--http）：`python -m agentmemhub mcp --http
  [--bind 0.0.0.0] [--port 9100]`，单 endpoint `POST /mcp`（JSON-RPC，
  非流式响应；GET 405、DELETE 结束会话）；一台机器常驻，局域网/团队
  多个客户端共享同一个记忆引擎。默认只绑 127.0.0.1，团队共享需显式
  `--bind 0.0.0.0`（按需自设访问控制）。

Tools:
- memory_search(query, topK)  语义检索历史记忆（转发 /api/v1/memory/search）
- memory_recent(limit)        最近记忆时间线（/api/v1/traces）
- memory_stats()              引擎在线状态与记忆概要
- memory_save(content, tags)  写入一条记忆（直写索引库 + 蒸馏表）
- memory_score(trace_id, p)   写后即评：打极性分（/api/v1/feedback）
- feed_add(input, value, …)   投喂外部素材（path / url / data / text 四种形态）
- feed_list(status, …)        列已投喂素材（按状态 / 低质量筛）
- feed_status(doc_id)         素材库健康快照；给 doc_id 看单条详情

⚠️ **feed 三个工具不依赖记忆引擎**（本地文件处理，与索引无关），其余五个依赖。
   新增而不改动既有五个的 schema 与返回格式 —— Skill 侧强依赖它们。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from agentmemhub import __version__ as _PKG_VERSION, engine_api

# ---- Streamable HTTP 软依赖 ----------------------------------------------
# fastapi 仅 --http 模式需要；stdio 模式不强制安装。顶部 import 是为了让
# FastAPI 能从模块全局命名空间解析 build_http_app 里的注解（函数内 import
# 不会注册到模块全局，否则注解会被当成查询参数）。
try:
    from fastapi import FastAPI  # noqa: F401
    from fastapi import Request  # noqa: F401
    _HAS_FASTAPI = True
except ImportError:
    _HAS_FASTAPI = False

SERVER_INFO = {"name": "agentmemhub-mcp", "version": _PKG_VERSION}

#: 引擎记忆空间的 agent 标识（与 web 网关 /api/engine/* 口径一致）
_AGENT = "hermes"

def _engine_hint() -> str:
    """引擎不可用时的提示（内置引擎随进程启动、无守护进程，多半是索引库或模型未就绪）。"""
    return ("记忆索引不可用——检查 database/session_rag.db 与 models/ 是否就绪；"
            "首次使用先跑 `agentmemhub sync` 建立索引")


def _auth_hint() -> str:
    return "记忆索引无鉴权面；若持续失败请检查索引库权限"


#: `_ToolError.code` 的稳定取值：程序化调用方按它分类，不按展示文案子串猜。
ERR_DUPLICATE_CONTENT = "duplicate_content"
ERR_MEMORY_WRITE_NOT_EFFECTIVE = "memory_write_not_effective"


class _ToolError(Exception):
    """工具级错误（以 isError 结果返回给模型，而不是协议错误）。

    `code` 只给内部程序化调用方分类（如面板映射 HTTP 状态码）；为空表示
    未分类。展示文案允许调整，调用方不得靠 `imported=0` 之类子串判断类别。
    """

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _clamp(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _trace_id(content: str) -> str:
    """内容锚：**同内容 ⇒ 同 id**（幂等的前提）。

    ⚠️ 曾经把毫秒时间戳拼进哈希（`mcp|{ts}|{content}`）—— 那样每次调用都产生
    新 id，`save_memory_trace` 按 `legacy_id` 的幂等检查**永远不命中**，同一内容
    写两次就插两行 `units`（`src_id` 相同、`legacy_id` 不同）。后果：记忆报表
    显示两条、归档只锁到其中一行（另一行仍被召回）。2026-12-08 审计发现。
    `ts` 仍作为 `units.time` 使用（时间语义另有其列，不该混进幂等键）。
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return "mcp_" + digest[:16]


# ---------------------------------------------------------------------------
# Tools（模块级函数：返回展示文本；错误抛 _ToolError）
# ---------------------------------------------------------------------------

def _search(args: dict) -> str:
    _t0 = time.time()               # 记忆操作审计用：本次检索耗时
    q = str(args.get("query", "")).strip()
    if not q:
        raise _ToolError("memory_search 需要 query 参数")
    top = _clamp(args.get("topK"), 1, 30, 8)
    org = str(args.get("origin") or "").strip().lower()
    if org not in ("", "native", "external"):
        raise _ToolError("origin 必须是 native | external（留空=全部）")
    try:
        body = {"agent": _AGENT, "query": q, "topK": top}
        if org:
            body["origin"] = org
        # 标注调用方 → 决定用哪一档召回严格度（对应 `rag.retrieval.callers.mcp`）。
        # Agent 的自动召回通常希望"少而准"，可以比面板查询配得更严。
        from agentmemhub.rag.config import retrieval_caller
        with retrieval_caller("mcp"):
            res = engine_api.engine_request("POST", "/api/v1/memory/search",
                                              body=body, timeout=30)
            ov: dict = {}
            try:
                ov = engine_api.engine_request("GET", "/api/v1/overview",
                                                 timeout=8)
            except Exception:
                pass
    except engine_api.EngineAuthError:
        raise _ToolError(_auth_hint())
    except Exception as e:
        raise _ToolError(f"引擎检索失败：{e}")

    hits = res.get("hits") or []
    # 记忆操作事实流：**读也要留痕**（"什么时候读了什么"与写入同样重要——
    # 排查"某条记忆为什么没被想起"时，要能区分"没写过"和"写了但没召回"）
    try:
        from collections import Counter
        from agentmemhub import logs as _logs
        _logs.audit_memory({
            "event": "read", "ts": round(time.time(), 3), "path": "mcp",
            "actor": _AGENT, "query": q,
            "top": top, "hits": len(hits), "origin_filter": org or "all",
            "kinds": dict(Counter((h.get("kind") or "message") for h in hits)),
            "elapsed_ms": int((time.time() - _t0) * 1000),
        })
    except Exception:                       # noqa: BLE001 —— 审计旁路
        pass
    scope = {"native": "（仅自有记忆沉淀）", "external": "（仅外部投喂）"}.get(org, "")
    shown = hits[:top]
    head = (f"记忆检索「{q}」{scope}：{len(shown)} 条命中"
            f"（引擎在线，episodes={ov.get('episodes')}, traces={ov.get('traces')}）")
    if len(hits) > len(shown):
        # 引擎实际返回更多（curate 只做相关度截断、不硬砍条数）——必须说清
        # "共多少 / 给了多少"，否则 Agent 会以为库里只有这几条（实测踩过：
        # 头部写"19 条命中"却只列 8 条）。
        head += (f"\n（引擎共返回 {len(hits)} 条，按相关度取前 {len(shown)} 条；"
                 f"需要更多可调大 topK）")
    lines = [head, ""]
    tier_label = {"page": "知识页", "memory": "记忆", "message": "对话"}
    for h in shown:
        kind = h.get("kind") or "message"
        origin = h.get("origin") or "native"
        src_tag = "自有" if origin == "native" else "投喂"
        path = f" → {h.get('wikiPath')}" if h.get("wikiPath") else ""
        lines.append(f"- [{tier_label.get(kind, kind)}·{src_tag}] "
                     f"score={h.get('score')} {h.get('title') or ''}{path}")
        lines.append(f"  {h.get('snippet') or ''}")
    ctx = (res.get("injectedContext") or "").strip()
    if ctx:
        lines += ["", f"引擎建议注入上下文：{ctx[:400]}" + ("…" if len(ctx) > 400 else "")]
    return "\n".join(lines)


def _recent(args: dict) -> str:
    limit = _clamp(args.get("limit"), 1, 30, 8)
    try:
        res = engine_api.engine_request(
            "GET", f"/api/v1/traces?limit={limit}&offset=0&groupByTurn=1", timeout=15)
    except engine_api.EngineAuthError:
        raise _ToolError(_auth_hint())
    except Exception as e:
        raise _ToolError(f"引擎读取失败：{e}")

    traces = res.get("traces") or []
    if not traces:
        return "记忆库为空——尚无已写入的记忆。"
    lines = [f"最近记忆（{len(traces)} 条）:", ""]
    for t in traces:
        ts = t.get("ts") or 0
        if ts > 1e12:      # 毫秒 → 秒
            ts = ts / 1000
        try:
            when = time.strftime("%m-%d %H:%M", time.localtime(ts))
        except Exception:
            when = ""
        user = (t.get("userText") or "").strip().replace("\n", " ")
        agent = (t.get("agentText") or "").strip().replace("\n", " ")
        lines.append(f"- [{when}] value={t.get('value')} {user[:80]}")
        if agent:
            lines.append(f"    ↳ {agent[:120]}")
    return "\n".join(lines)


def _stats(args: dict) -> str:
    st = engine_api.daemon_status()
    if not st["online"]:
        raise _ToolError(_engine_hint())
    lines = [f"记忆引擎：在线（{st['base_url']}）"]
    s = st.get("summary") or {}
    lines.append(f"- 记忆总量：episodes={s.get('episodes')}，traces={s.get('traces')}")
    lines.append(f"- 语义检索：{'可用（模型 ' + str(s.get('embedding_model')) + '）' if s.get('embedding_ready') else '未就绪'}")
    lines.append(f"- LLM 评分：{'可用' if s.get('llm_available') else '不可用'}")
    lw = st.get("lightweight")
    mode = "轻量" if lw is True else ("完整进化" if lw is False else "引擎自管")
    lines.append(f"- 记忆模式：{mode}")
    lines.append(f"- 鉴权：{'已通过' if (st.get('auth') or {}).get('authenticated') else '未登录'}")
    return "\n".join(lines)


def _save(args: dict) -> str:
    content = str(args.get("content", "")).strip()
    if not content:
        raise _ToolError("memory_save 需要 content 参数")
    # 网页面板的「MCP 写入」与 memory_save 走同一段逻辑，只区分入口：
    # 模型名/审计 actor 不同（内部开关，不属于 MCP 工具 schema）。
    web = bool(args.get("_web"))
    # 初始价值：Agent 用当前推理顺手给一个档位（可选），省掉为写入再外挂评分模型。
    # 用枚举而非连续分值——项目实证：Agent/LLM 对枚举的遵循率明显高于数字刻度。
    # 不传 = normal（= BASE_VALUE_AGENT_WRITE），与历史行为完全一致。
    # 引擎侧「存值不判值」，这里只是把策略层的判断翻译成起点值。
    from agentmemhub.rag.memstore import AGENT_IMPORTANCE_VALUES
    importance = str(args.get("importance") or "normal").strip().lower()
    if importance not in AGENT_IMPORTANCE_VALUES:
        raise _ToolError("importance 必须是 "
                         + " | ".join(AGENT_IMPORTANCE_VALUES))
    value = AGENT_IMPORTANCE_VALUES[importance]
    # 可选标签：只做透传（引擎不解释其语义），供面板筛选与溯源使用。
    # 非序列或空串一律忽略，避免写入脏数据。
    raw_tags = args.get("tags")
    tags = ([str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, (list, tuple)) else [])
    # 来源会话（溯源标签，**不参与分组**）：调用方显式传优先 → 推断兜底 → 留空。
    # 为什么三级：MCP server 是宿主级单例，DSH 的 tools/call 不带会话上下文，
    # 所以"谁在调我"它自己不知道；让 Agent 每次额外调 shell 去查要 ~3.3 秒，
    # 不值得。于是接受"拿得到就记、拿不到就空"，靠 Session 推断覆盖大多数场景。
    from agentmemhub import session_origin
    source_session = session_origin.normalize_source_session(
        args.get("source_session_id"))
    session_origin_kind = "param" if source_session else ""
    if not source_session:
        source_session = session_origin.infer_active_session()
        session_origin_kind = "inferred" if source_session else "none"
    # 项目桶（= wiki L1 的编译单位）：显式传入 > 活动推断 > 工作区 > 留空。
    # 与上面的来源会话是**两件事**：会话是溯源标签，项目是分组维度。
    #
    # 为什么中间加一层「活动推断」：DSH 会话 header 只记工作区根
    # （`D:\work`），而用户实际在子项目里干活
    # （`…\work\AgentMemHub`）。Agent 忘了传时，若只回退工作区，
    # 新记忆会和工作区桶里，与历史上按项目迁过去的那批**分裂**。
    # 活动推断是纯代码统计（解压会话日志数路径频次，实测 0.23s，有 60s 缓存），
    # **不调 LLM**——确定性任务用代码更准、更快、不花钱。
    source_project = session_origin.normalize_project(
        args.get("source_project"))
    project_origin_kind = "param" if source_project else ""
    if not source_project:
        sid_raw = (source_session.split(":", 1)[-1]
                   if source_session else "")
        if sid_raw:
            source_project = session_origin.infer_project_from_activity(
                session_id=sid_raw)
            if source_project:
                project_origin_kind = "activity"
    if not source_project:
        source_project = session_origin.infer_active_project()
        project_origin_kind = "workspace" if source_project else "none"
    # 可选主题标签：落蒸馏表 `topic` 列（面板分组与 wiki 正文前缀都用它）。
    # 截到 32 字是**宽进**——LLM 提炼那条路限 12 字，但 Agent 直写的内容常带
    # 项目名前缀，硬卡 12 会把「AgentMemHub 项目分桶」截成半句。
    topic = str(args.get("topic") or "").strip()[:32] or None
    # 可选「取代」：Agent 刚写下新结论、明确知道旧那条过时 → 写完顺手归档旧方。
    # 与 `conflicts.scan()` 的区别（系统猜 vs Agent 明说）见 declare_supersede。
    supersedes_raw = args.get("supersedes")
    supersedes: int | None = None
    if supersedes_raw not in (None, "", 0):
        try:
            supersedes = int(supersedes_raw)
        except (TypeError, ValueError):
            raise _ToolError("supersedes 必须是被取代记忆的数字 id")
        if supersedes <= 0:
            raise _ToolError("supersedes 必须是被取代记忆的数字 id")
    # **先验证、再写任何表**。旧顺序先写 units、后写账本，账本里的非法
    # type/TTL 被外层吞掉，调用方仍收到“写入成功”；TTL 也就永久失效了。
    from agentmemhub import distill as _distill
    conf_map = {"high": "high", "normal": "medium", "low": "low"}
    mem_type = str(args.get("type") or "fact").strip().lower() or "fact"
    ttl_days = args.get("ttl_days") or 0
    try:
        content, ttl_days = _distill.prepare_direct_memory(
            content, type_=mem_type, confidence=conf_map.get(importance, "medium"),
            ttl_days=ttl_days)
    except ValueError as e:
        raise _ToolError(f"记忆参数非法，未写入：{e}") from None
    ts = int(time.time() * 1000)
    tid = _trace_id(content)
    # 直写索引库（进程内直调，无 bundle / HTTP 导入语义）。
    # 幂等靠 tid 落 legacy_id；多模型向量、tags、origin、初始分由 bridge 一次写完，
    # 因此不需要再补一次 embeddings/rebuild（旧路径靠它补向量）。
    from agentmemhub import rag_bridge
    try:
        resp = rag_bridge.save_memory_trace(
            content, tid=tid, ts=ts, value=value, priority=value, tags=tags)
    except Exception as e:                      # 索引库写失败要明确报出
        raise _ToolError(f"记忆写入失败：{e}")
    imported = int(resp.get("imported", 0) or 0)
    skipped = int(resp.get("skipped", 0) or 0)
    if imported == 0 and resp.get("reason") != "duplicate_content":
        try:
            from agentmemhub import logs
            logs.record(f"memory_save 写入未生效 id={tid} imported=0 skipped={skipped}",
                        level="error", actor=("panel" if web else "mcp"), dest="cli")
        except Exception:
            pass
        raise _ToolError(
            f"记忆写入未生效（imported=0, skipped={skipped}），请稍后重试",
            code=ERR_MEMORY_WRITE_NOT_EFFECTIVE)
    # 同步一条蒸馏表记录：MCP 直写的记忆此前不进 distilled_memories —— 记忆
    # 报表看不见、wiki 编译输入（status IN new/similar）完全不可见。落表后
    # 报表与 wiki 才能覆盖 Agent 主动写入的记忆（投影由下次蒸馏统一补齐）。
    # 全程旁路：失败只记日志，不影响 memory_save 的返回。
    superseded_note = ""
    failure = ""
    saved = ""
    idx = None
    try:
        from agentmemhub.rag.ingest import open_index
        # 索引路径必须跟随 config.data_dir（rag_bridge.settings() 派生）：
        # 裸 load_settings() 永远指向默认 database/，设了 AGENTMEMHUB_CONFIG 指向
        # 另一套数据目录（如 slim 并存库）时会让 units 写 A 库、蒸馏账本写 B 库。
        _rs = rag_bridge.settings()
        idx = open_index(_rs.index_db)
        try:
            saved = _distill.save_direct_memory(
                idx, content=content, type_=mem_type,
                confidence=conf_map.get(importance, "medium"),
                # tid 形如 'mcp_<hash>'；面板去重与回填的口径是 'mcp:<hash>'
                #（substr 去掉 units.src_id 的 'mcp_' 前缀），这里必须对齐，
                # 否则 slice_key 变 'mcp:mcp_<hash>'，去重匹配不上 → 面板重复
                slice_key=f"mcp:{tid.removeprefix('mcp_')}",
                topic=topic,
                model=("memory_save(web)" if web else "memory_save(mcp)"),
                # 真实来源会话（`dsh:<会话 ID>`）；空串合法 —— 拿不到就留空，
                # 绝不猜一个错的（标错比标空更坏：溯源会指向无关会话）。
                source_session_id=source_session,
                # 项目桶：决定 cid。同项目记忆进同一桶，L1 才能合并同类项。
                source_project=source_project,
                # 显式过期：到期退出召回与 wiki，行不删（见 memory-lifecycle §15）。
                ttl_days=ttl_days,
                # 记忆操作事实流（logs/memory.log）的**协议层补充**：这些字段
                # 只有 Agent 侧拿得到（importance/tags/trace_id 都是入参），
                # 数据层记的是"落了哪条、内容是什么"。
                audit_extra={"path": ("http" if web else "mcp"), "trace_id": tid,
                             "importance": importance, "value": value,
                             "tags": tags, "actor": ("panel" if web else _AGENT),
                             # 显式过期（天）。0/缺省表示永久 —— 记原始入参而不是
                             # 算好的绝对时刻，日志里"我当初说的是 7 天"比
                             # "到期于某个 epoch"更好读。
                             "ttl_days": ttl_days,
                             # param | inferred | none —— memory.log 靠它统计
                             # 填充率与推断占比（不需要另开日志）
                             "source_session_origin": session_origin_kind,
                             "source_project_origin": project_origin_kind})
            # 落表即补齐检索面：来源初始分 + 增量投影（含跨会话去重判定），
            # 评分/加权/召回立即可用，不等下次蒸馏（阈值与蒸馏配置同源）。
            # Agent 直写的初始分再按 importance 档位精调（0.8/0.6/0.4）——
            # 投影默认只给来源语义分，importance 是 Agent 对重要性的明确判断
            # duplicate 也补齐投影：历史半成功状态（账本在、投影被清）应能
            # 通过重复提交自愈，而不是永远 imported=0。
            if saved in ("inserted", "revived", "duplicate"):
                from agentmemhub.rag.memstore import AGENT_IMPORTANCE_VALUES
                try:
                    _distill.backfill_base_values(idx)
                except Exception as e:          # noqa: BLE001 —— 派生价值回填是旁路
                    _note_bypass_failure(tid, e, "基础价值回填")
                pending = _distill._pending_projection(idx)
                if pending:
                    dedup = ((_rs.distill or {}).get("dedup")
                             or {}) if hasattr(_rs, "distill") else {}
                    _distill.project_memories(
                        idx, _rs, pending,
                        duplicate_threshold=float(
                            dedup.get("cosine_duplicate") or 0.92),
                        similar_threshold=float(
                            dedup.get("cosine_similar") or 0.80))
                idx.execute(
                    "UPDATE unit_values SET value=? WHERE unit_id IN"
                    " (SELECT u.id FROM units u JOIN distilled_memories dm"
                    "  ON u.src_id = 'dst_' || dm.content_hash"
                    "  WHERE dm.slice_key=?)",
                    (AGENT_IMPORTANCE_VALUES[importance],
                     f"mcp:{tid.removeprefix('mcp_')}"))
                # 必须显式提交：`sqlite3` 的隐式事务在 `close()` 时**回滚**。
                # 少了这一行，importance 档位（0.8/0.6/0.4）永远落不了库 ——
                # 实测 225 条记忆的 value 全是 0.6，"重要"标记从未生效。
                idx.commit()
        except Exception as e:                  # noqa: BLE001
            failure = str(e)
            _note_bypass_failure(tid, e, "蒸馏表同步")
        if not failure:
            # TTL 收割是写入成功后的旁路清理；它失败不能反过来把已经落账的
            # 记忆说成“没写进去”（否则 Agent 会重写，制造重复）。但必须留痕。
            try:
                _distill.expire_units(idx)
            except Exception as e:              # noqa: BLE001
                _note_bypass_failure(tid, e, "到期投影清理")
        # 声明式取代：新记忆已落地，再去归档它**明确取代**的那条旧记忆。
        # 放在 `saved` 判断之外——即便这次被判重复，Agent 说"旧的过时了"
        # 仍然成立，旧方依旧该退场；此时执行结果会随下面的重复错误一并返回，
        # 不能让调用方只看到"没写入"而不知道旧方已经归档。
        # 也放在上面那个 `except` 之外：蒸馏同步炸了不能连取代一起跳过，
        # 否则 Agent 只看到「记忆已写入」，会以为取代也成功了。
        if not failure and supersedes is not None:
            superseded_note = _apply_supersede(idx, tid, supersedes, topic)
    except Exception as e:                      # noqa: BLE001
        failure = str(e)
        _note_bypass_failure(tid, e, "旁路")
    finally:
        if idx is not None:
            idx.close()
    if failure:
        # 账本/投影失败绝不再伪装 imported=1 成功；也不启动 wiki 触发，
        # 不执行“取代”，否则调用方会把半成功误当成完整完成。
        if imported == 1:
            # 本次新建的召回投影若账本没能落地，补偿删掉它；否则调用方按
            # 失败重试时会先撞 imported=0，永远到不了账本修复路径。
            try:
                from agentmemhub import distill as _d
                from agentmemhub.rag.ingest import open_index
                from agentmemhub.rag.memstore import content_anchor
                _c = open_index(rag_bridge.settings().index_db)
                try:
                    _d.drop_unit_by_src_id(_c, content_anchor(content))
                    _c.commit()
                finally:
                    _c.close()
            except Exception as _ce:
                _note_bypass_failure(tid, _ce, "失败补偿")
        raise _ToolError(f"记忆写入未完成（不会按成功处理）：{failure}")
    # 只有本次真的新增/复活了账本行，才把召回面的 repeated-content 命中
    # 视为“请求完成”；两边都已存在时必须保留 imported=0，让 Agent 和面板
    # 能区分新写入与幂等重复（面板据此返回 409）。
    if saved in ("inserted", "revived"):
        imported = 1
    if imported == 0:
        # 重复写入仍按既有语义返回 imported=0 错误；但若上面的声明式取代已经
        # 执行，必须把结果附在错误里（可能已归档、待人工处理或未生效）。
        raise _ToolError(
            "记忆已存在，未重复写入（imported=0, skipped=1）" + superseded_note,
            code=ERR_DUPLICATE_CONTENT)
    # wiki 增量更新触发检测：挂在 MCP 写入时（用户定下的模型——每次写入
    # 过一遍检测，满足规则才触发，无后台定时任务）。异步 daemon 线程，
    # 不阻塞 MCP 响应；update 单飞行锁 + manifest 基线天然防重复。
    try:
        import threading as _th
        _th.Thread(target=_wiki_trigger_probe, daemon=True).start()
    except Exception:
        pass
    return (f"记忆已写入（id={tid}，imported={imported}）\n"
            f"内容：{content[:120]}" + ("…" if len(content) > 120 else "")
            + superseded_note)


def _note_bypass_failure(tid: str, err: Exception, where: str) -> None:
    """账本/投影旁路失败留痕；调用方随后必须返回明确失败，不得装作成功。"""
    try:
        from agentmemhub import logs
        logs.record(f"memory_save {where}失败 id={tid}: {err}",
                    level="error", actor="mcp", dest="cli")
    except Exception:
        pass


def _apply_supersede(idx: Any, tid: str, mem_id: int,
                     topic: Any = None) -> str:
    """把「新记忆 `tid` 取代 `mem_id`」落成 `superseded` 冲突并归档旧方。

    只返回一句给 Agent 的说明，**绝不抛异常**：取代是写入的附加动作，
    不能因为它把一条**已经落库**的记忆报成整体失败（Agent 会误以为没写进去
    而重写一遍，反而制造重复）。

    各类"没做成 / 无需再做"要区分清楚，否则 Agent 无法判断该不该补救：
      · 新记忆没有召回投影 → 索引库这一侧有问题，明说；
      · 找不到 `mem_id`      → id 传错了（多半是编的），明说；
      · 旧方已被手动加权     → 用户意志优先，交人工（`conflicts.resolve`
        的保护自动生效，这里只是把它的结论翻译成人话）；
      · 之前已经处置过       → 按冲突状态说明是已归档、保留双方还是误报，
        不能把“早已归档”误报成还在等人工处理。
    """
    from agentmemhub import conflicts

    reason = (f"memory_save 声明取代（{topic}）" if topic
              else "memory_save 声明取代")
    try:
        row = idx.execute("SELECT id FROM units WHERE src_id=? ORDER BY id",
                          (tid,)).fetchone()
        if row is None:
            return f"\n取代未生效：新记忆没有对应的召回投影（{tid}）"
        old_unit = conflicts.memory_unit_id(idx, mem_id)
        if old_unit is None:
            return f"\n取代未生效：找不到记忆 #{mem_id}（或其召回投影），请核对 id"
        out = conflicts.declare_supersede(
            idx, unit_new=int(row[0]), unit_old=old_unit, reason=reason)
    except Exception as e:                          # noqa: BLE001
        # 这里也可能发生在“重复提交 + supersedes”的错误返回里：此时本次并未
        # 新写入，但新记忆本身已存在。只说"不影响新记忆本身"，两种语境都成立。
        return f"\n取代处理失败：{e}（不影响新记忆本身）"
    cid = out.get("conflict_id")
    if not out.get("changed"):
        status = str(out.get("status") or "")
        if status == "superseded":
            return (f"\n被取代的记忆 #{mem_id} 此前已归档"
                    f"（冲突 #{cid}），本次无需重复处理")
        if status in ("kept_both", "dismissed"):
            label = ("此前已标记为两者都保留" if status == "kept_both"
                     else "此前已标记为误报")
            return (f"\n取代未执行：记忆 #{mem_id} {label}"
                    f"（冲突 #{cid}），本次未改动")
        return (f"\n取代待人工处理：记忆 #{mem_id} "
                f"{out.get('note') or '未被归档'}（冲突 #{cid}）")
    return (f"\n已归档被取代的记忆 #{mem_id}"
            f"（冲突 #{cid}，涉及 "
            f"{len(out.get('archived_units') or [])} 条召回投影）")


def _wiki_trigger_probe() -> None:
    """wiki 触发器检测（daemon 线程入口）——全程旁路，绝不影响 MCP 响应。

    ⚠️ 这条路径此前是 `except Exception: pass` **且丢弃返回值** —— 触发器在
    MCP 这条链路上出问题时一个字都不留（成功/失败/被跳过全都看不见，实测因此
    排查过一轮）。现在异常必须留痕：正常结果由 `on_memories_written` 内部的
    `trigger_check` / `trigger_update_*` 事件覆盖，这里只兜住"连它都没兜住"的。
    """
    try:
        from agentmemhub import wiki_triggers
        wiki_triggers.on_memories_written()
    except Exception as e:                  # noqa: BLE001 —— 兜底，但要留痕
        try:
            from agentmemhub import logs as _logs
            _logs.audit_wiki({"event": "trigger_error", "hook": "write",
                              "stage": "mcp_probe",
                              "error": "%s: %s" % (type(e).__name__, str(e)[:200])})
        except Exception:
            pass


def _score(args: dict) -> str:
    """Agent 评分：独立 `agent` 通道，不与面板人工状态的 `explicit` 混用。"""
    tid = str(args.get("trace_id") or args.get("traceId") or "").strip()
    if not tid:
        raise _ToolError("memory_score 需要 trace_id 参数")
    polarity = str(args.get("polarity") or "").strip().lower()
    if polarity not in ("positive", "neutral", "negative"):
        raise _ToolError("polarity 必须是 positive | neutral | negative")
    try:
        engine_api.engine_request(
            "POST", "/api/v1/feedback",
            body={"channel": "agent", "polarity": polarity,
                  "magnitude": 1.0, "traceId": tid},
            timeout=30)
    except engine_api.EngineAuthError:
        raise _ToolError(_auth_hint())
    except Exception as e:
        raise _ToolError(f"评分失败（trace 不存在或引擎异常）：{e}")
    try:
        from agentmemhub.scoring import mark_scored
        mark_scored(tid)          # 进入已评清单，后续批量重跑不再覆盖/稀释
    except Exception:
        pass
    try:
        from agentmemhub.scoring import sync_episode_r_task
        sync_episode_r_task(trace_ids=[tid])   # 同步所在 episode 的 r_task，viewer 评分标签即时可见
    except Exception:
        pass
    return f"已评分（{tid} → {polarity}，引擎已重算 value/priority）"


# ---------------------------------------------------------------------------
# feed 工具（外部投喂转译层）—— **不依赖记忆引擎**
#
# 为什么单列一组：feed 是**纯本地文件处理**（读文件 / 抓网页 → 转译 → 落旁路根），
# 与记忆索引毫无关系。而 `_tools_call` 对所有工具统一做"引擎在线"检查 ——
# 若罩住 feed，"索引不可用时连投喂都做不了"，荒谬。所以这三个工具跳过那道检查。
#
# ⚠️ **过程日志必须收集，绝不能 print**：MCP 走 stdio JSON-RPC，stdout 就是
# **协议流**；而 `feed/service.py` 的 `log` 默认值恰恰是 `print`（CLI 场景）。
# 照抄 CLI 的写法会把 `[+] 原件入 raw：…` 混进协议里，客户端解析直接失败。
# 这里一律收进返回文本 —— 既是隔离，也让模型看得到"跑到哪一步"。
# ---------------------------------------------------------------------------

#: 不依赖记忆引擎的工具（见上）
_ENGINE_FREE_TOOLS = frozenset({"feed_add", "feed_list", "feed_status"})


def _feed_svc():
    from agentmemhub.feed import service as feed_service
    return feed_service


def _log_sink(lines: list) -> Callable[..., None]:
    """把 feed 的过程日志收进列表（**绝不写 stdout**，见上面的警告）。"""
    def _sink(msg, *_a, **_kw):
        try:
            lines.append(str(msg))
        except Exception:                   # noqa: BLE001
            pass
    return _sink


def _render_feed_add(res: dict, lines: list) -> str:
    """投喂结果 → 可读文本（字段与 CLI / HTTP 的返回**同源**，不多不少）。"""
    if res.get("skipped") == "duplicate":
        out = ["已投喂过（内容未变，未重复入库）：%s"
               % (res.get("title") or res.get("doc_id"))]
    elif res.get("dry_run"):
        out = ["dry-run：一个字都没写。会认领转换器：%s"
               % (res.get("converter") or "（没有转换器能处理）")]
    elif res.get("ok"):
        out = ["投喂成功：%s" % (res.get("title") or res.get("doc_id"))]
    else:
        out = ["投喂失败：%s" % (res.get("error") or "未知原因")]
    if res.get("ok") and not res.get("dry_run"):
        out.append("  质量：%.2f" % float(res.get("quality") or 0.0))
    for key, label in (("doc_id", "doc_id"), ("kind", "格式"),
                       ("converter", "转换器"), ("raw_path", "原件"),
                       ("kb_path", "交付物"), ("error_kind", "失败分类")):
        v = res.get(key)
        if v:
            out.append("  %s：%s" % (label, v))
    for w in (res.get("warnings") or []):
        out.append("  ⚠️ %s" % w)
    if lines:
        out.append("")
        out.append("过程：")
        # 只留尾部若干行：工具结果该是结论，不是一整份日志
        out.extend("  " + ln for ln in lines[-14:])
    return "\n".join(out)


def _feed_add(args: dict) -> str:
    """投喂一条素材（路径 / URL / 二进制 / 正文 四种形态）。"""
    svc = _feed_svc()
    src = str(args.get("input") or args.get("source") or "").strip().lower()
    value = args.get("value")
    if not src:
        # 容错：没写 input 就按值的形态猜 —— URL 最明确，存在的文件次之，
        # 其余一律当正文（"我手上就是一段字"是最常见的用法）
        s = str(value or "")
        if "://" in s:
            src = svc.INPUT_URL
        elif s and Path(s).is_file():
            src = svc.INPUT_PATH
        else:
            src = svc.INPUT_TEXT
    if src not in svc.INPUTS:
        raise _ToolError("input 必须是 %s 之一（收到 %r）"
                         % (" / ".join(svc.INPUTS), src))
    lines: list = []
    res = svc.ingest_any(
        source=src, value=value,
        filename=str(args.get("filename") or ""),
        encoding=str(args.get("encoding") or ""),
        kind=str(args.get("kind") or ""),
        force=bool(args.get("force")),
        dry_run=bool(args.get("dry_run")),
        log=_log_sink(lines))
    return _render_feed_add(res, lines)


def _feed_list(args: dict) -> str:
    """列素材（可按状态 / 低质量筛）。"""
    svc = _feed_svc()
    status = str(args.get("status") or "").strip()
    rows = svc.list_materials(status=status,
                              low_quality=bool(args.get("low_quality")),
                              limit=_clamp(args.get("limit"), 1, 200, 20))
    if not rows:
        return ("素材库里没有符合条件的记录。%s"
                % ("（换个 status 试试，取值见 feed_status）" if status else ""))
    out = ["共 %d 条（上限 200）" % len(rows), ""]
    for r in rows:
        mark = "⚠️ " if (r.get("warnings")
                        or float(r.get("quality") or 1.0) < 0.5) else ""
        out.append("- %s[%s] %s · %s · 质量 %.2f · %s"
                   % (mark, r.get("status") or "?", r.get("title") or "（无标题）",
                      r.get("kind") or "-", float(r.get("quality") or 0.0),
                      r.get("doc_id") or ""))
    return "\n".join(out)


def _render_material(row: dict) -> str:
    """单条素材详情（三段路径、转换器、质量、告警都在）。"""
    out = ["素材 %s" % row.get("doc_id"),
           "  标题：%s" % (row.get("title") or "（无）"),
           "  格式：%s · 状态：%s"
           % (row.get("kind") or "-", row.get("status") or "-"),
           "  质量：%.2f" % float(row.get("quality") or 0.0),
           "  来源：%s" % (row.get("source_ref") or "-"),
           "  转换器：%s" % (row.get("converter") or "-")]
    for key, label in (("raw_path", "原件"), ("mirror_path", "镜像"),
                       ("kb_path", "交付物")):
        if row.get(key):
            out.append("  %s：%s" % (label, row[key]))
    ts = row.get("doc_time")
    if ts:
        out.append("  文档时间：%s"
                   % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts))))
    for w in (row.get("warnings") or []):
        out.append("  ⚠️ %s" % w)
    if row.get("error"):
        out.append("  失败：%s（%s）" % (row["error"], row.get("error_kind") or ""))
    return "\n".join(out)


def _feed_status(args: dict) -> str:
    """素材库健康概览；给 `doc_id` 时看单条详情。"""
    svc = _feed_svc()
    doc_id = str(args.get("doc_id") or "").strip()
    if doc_id:
        row = svc.get_material(doc_id)
        if not row:
            raise _ToolError("没有这条素材：%s" % doc_id)
        return _render_material(row)

    from agentmemhub.feed.base import QUALITY_WARN

    rows = svc.list_materials()
    counts: dict = {}
    for r in rows:
        k = str(r.get("status") or "?")
        counts[k] = counts.get(k, 0) + 1
    low = [r for r in rows
           if (r.get("warnings")
               or float(r.get("quality") or 1.0) < QUALITY_WARN)]
    out = ["投喂素材库：共 %d 条" % len(rows)]
    if counts:
        out.append("  状态：" + "、".join("%s %d" % (k, counts[k])
                                         for k in sorted(counts)))
    out.append("  需人工复核：%d 条（`feed_list` 带 low_quality=true 可看）" % len(low))
    try:
        from agentmemhub.feed import formats
        st = formats.state()
        allowed = st.get("allowed") or []
        out.append("  格式白名单：来源 %s，允许 %d 种（%s）"
                   % (st.get("source"), len(allowed),
                      "、".join(allowed[:12]) + ("…" if len(allowed) > 12 else "")))
    except Exception as e:                  # noqa: BLE001 —— 概览不该因一项失败而全废
        out.append("  格式白名单：读取失败（%s）" % str(e)[:80])
    try:
        # ⚠️ `with_index=False`：带索引的体检要打开**真实**索引库（`session_rag.db`）。
        # MCP 是长驻进程，这里只做"素材库自身"的健康检查；投影层是否残留请用
        # CLI `feed lint`（它会显式去查索引库）。
        lint = svc.lint(with_index=False)
        out.append("  产物体检：P0=%d（%s）"
                   % (lint.get("p0", 0),
                      "数据一致" if not lint.get("p0") else "有数据不一致，需修"))
        for i in (lint.get("issues") or [])[:5]:
            out.append("    [%s] %s: %s"
                       % (i.get("level"), i.get("kind"), i.get("detail")))
    except Exception as e:                  # noqa: BLE001
        out.append("  产物体检：跳过（%s）" % str(e)[:80])
    return "\n".join(out)


_TOOL_HANDLERS: dict[str, Callable[[dict], str]] = {
    # ── 记忆工具（依赖引擎）────────────────────────────────────────────
    "memory_search": _search,
    "memory_recent": _recent,
    "memory_stats": _stats,
    "memory_save": _save,
    "memory_score": _score,
    # ── feed 工具（**不依赖引擎**，见上面的说明）──────────────────────
    # 新增而不改动既有五个：Skill 侧强依赖它们的 schema 与返回格式
    "feed_add": _feed_add,
    "feed_list": _feed_list,
    "feed_status": _feed_status,
}

#: `note` 参数说明：Agent 补充的**意图**（为什么做这次操作）。
#: 调用本身（是什么、参数、结果、耗时）已由服务端在 _tools_call 自动记录，
#: 这个参数补充的是"为什么"——那部分只有 Agent 知道。
_NOTE_DESC = ("（可选）本次操作的意图/理由——为什么查这个、为什么值得记、"
              "为什么这样评分。只写入审计日志 logs/mcp.log，不参与检索与存储。")

_TOOLS: list[dict] = [
    {
        "name": "memory_search",
        "description": "从本地记忆引擎语义检索历史记忆。开始新任务、或用户问题涉及之前做过/讨论过的内容时调用。返回相关记忆条目（命中分/层级/摘要）与引擎建议注入上下文。引擎离线时返回明确错误。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索查询，自然语言描述想找的记忆主题"},
                "topK": {"type": "integer", "description": "返回条数（默认 8，最大 30）"},
                "origin": {
                    "type": "string",
                    "enum": ["native", "external"],
                    "description": (
                        "（可选）按数据来源筛选：native=自有记忆沉淀（会话蒸馏/Agent 直写/"
                        "自生成知识页），external=外部投喂（PDF/网页等素材）。"
                        "不传=两者都返回。返回结果每条的 origin 字段即其来源。"
                    ),
                },
                "note": {"type": "string", "description": _NOTE_DESC},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_recent",
        "description": "查看最近写入记忆引擎的若干条记忆（时间线）。用于快速了解近期积累了什么、或确认一次写入是否生效。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "条数（默认 8，最大 30）"},
                "note": {"type": "string", "description": _NOTE_DESC},
            },
        },
    },
    {
        "name": "memory_stats",
        "description": "查询记忆引擎在线状态、记忆总量（episodes/traces）、语义检索与 LLM 评分可用性、记忆模式与鉴权状态。任何会话开始时先调用它以确认记忆功能可用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": _NOTE_DESC},
            },
        },
    },
    {
        "name": "memory_save",
        "description": "把一条值得长期保留的事实/结论写入记忆引擎（独立于会话采集链路，即时入库并补向量）。适合在用户明确要求记住、或发现重要且可复用的结论时调用。写入成功返回 trace id；失败会明确报错。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要保存的记忆内容（一句话结论或事实，可含少量上下文）"},
                "importance": {
                    "type": "string",
                    "enum": ["high", "normal", "low"],
                    "description": (
                        "重要度档位（可选，不传=normal），决定记忆的初始价值分。"
                        "high=技术沉淀/踩坑解法/架构决策/关键配置变更，或用户明确要求记住的；"
                        "normal=一般结论；low=临时性、局部细节。"
                        "请直接用自己的推理判断即可，无需外挂评分模型。"
                        "注意这只是起点，后续仍由真实使用（召回/反馈）演化。"
                    ),
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选标签（如项目名、领域、技术栈），存库供面板筛选与溯源。"
                        "引擎不解释标签语义，纯透传。"
                    ),
                },
                "type": {
                    "type": "string",
                    "enum": ["decision", "fact", "preference", "lesson"],
                    "description": (
                        "（可选）记忆类型，不传=fact。decision=做出的决策/选型；"
                        "fact=事实/结论/技术沉淀；preference=偏好/约定；"
                        "lesson=踩坑/教训。落在蒸馏表供面板筛选与 wiki 编译。"
                    ),
                },
                "topic": {
                    "type": "string",
                    "description": (
                        "（可选）主题标签，落到蒸馏表的 topic 列（面板分组与 "
                        "wiki 正文前缀都用它）。给项目名或一句话概括即可，"
                        "如「嵌入模型切换」；不传就按正文渲染。"
                    ),
                },
                "supersedes": {
                    "type": "integer",
                    "description": (
                        "（可选）被这条记忆**取代**的旧记忆 id（就是 "
                        "memory_search 结果里的 id）。适用于「旧结论已过时、"
                        "我这条才是新的」：写入成功后旧那条会被**归档** ——"
                        "召回不再返回它、wiki 下次重编也不再含它（可逆，"
                        "面板能恢复；同时记一条 superseded 冲突留痕）。"
                        "旧方若已被手动加权，则拒绝自动归档、转人工处理。"
                        "**拿不太准是哪条就别传** —— 传错会归档一条无关记忆；"
                        "此时改用 note 说明，之后再人工处置。"
                    ),
                },
                "source_session_id": {
                    "type": "string",
                    "description": (
                        "（可选）来源会话 ID，仅用于溯源（记「这条记忆是从哪个"
                        "会话写出来的」），不参与分组与召回排序。"
                        "DSH 里就是环境变量 DSH_SESSION_ID 的值，形如 "
                        "`session-<uuid>` 或带来源前缀的 `dsh:session-<uuid>`。"
                        "**但不要为了填它专门多跑一次 shell 命令**"
                        "（DSH 每次 shell 调用固定约 3.3 秒，不值得）；"
                        "只在本次会话里**已经拿到过**这个值时才传。"
                        "不传时服务端会尝试自动推断，推断不出就留空——"
                        "留空完全正常，不影响写入与检索。"
                    ),
                },
                "source_project": {
                    "type": "string",
                    "description": (
                        "（可选）项目标识，决定这条记忆归入哪个项目桶（= wiki "
                        "L1 的编译单位）。可给工作目录路径（如 `D:\\work"
                        "\\AgentMemHub`，服务端按 DSH 规则编码成 "
                        "`--D-work-AgentMemHub--`）、"
                        "直接给编码、或给逻辑名（如 `dsh-dev`）。"
                        "**不传时服务端推断为当前会话的工作区**；推断不出则回退"
                        "按自然日分桶。同一项目的记忆进同一个桶，wiki 才能在 L1 "
                        "层合并同类项——这是「按项目而非按天分桶」的目的。"
                    ),
                },
                "ttl_days": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 3650,
                    "description": (
                        "（可选）**显式过期**天数：到期后这条记忆退出召回与 wiki，"
                        "但**不删除**（可在面板恢复）。缺省/`0` = 永不过期——"
                        "只有确实是短期结论（临时约定、待验证的猜测、某个 PR 的 "
                        "TODO）时才传，长期事实一律不传。上限 3650 天。"
                    ),
                },
                "note": {"type": "string", "description": _NOTE_DESC},
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_score",
        "description": "给已写入的记忆打极性分（写后即评）：positive=值得保留 / neutral=一般 / negative=无价值。通过 feedback 让引擎立即重算该记忆的 value/priority（检索排序生效）。用于 memory_save 之后紧接着评分已保存的记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trace_id": {"type": "string", "description": "memory_save 返回的 trace id"},
                "polarity": {"type": "string", "description": "positive | neutral | negative"},
                "note": {"type": "string", "description": _NOTE_DESC},
            },
            "required": ["trace_id", "polarity"],
        },
    },
    # ── feed（外部投喂转译层）：新增独立工具，**不动上面五个的契约** ──────
    {
        "name": "feed_add",
        "description": (
            "把外部素材投喂进知识库（外部投喂转译层）：统一转译成 markdown，发布到"
            "与自有 wiki **并列**的知识库页面层（origin=external），"
            "**不进**记忆 / 蒸馏 / wiki 编译。四种输入形态：path=本地文件路径；"
            "url=网页链接（含公众号）；data=**二进制数据**（调用方已 open/read 出来的"
            "字节，须配 filename，encoding 传 base64）；text=直接给正文。"
            "支持 md/txt · 网页 · PDF · DOCX · PPTX · XLSX · XMIND · CSV；"
            "格式不在白名单时会返回当前允许清单。同内容重复投喂返回「已投喂过」，不重复入库。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "enum": ["path", "url", "data", "text"],
                    "description": ("输入形态。不传则按 value 猜：含 :// 当 url、"
                                    "是存在的文件当 path、其余当 text"),
                },
                "value": {
                    "type": "string",
                    "description": "内容本身：路径 / URL / base64 字节 / 正文",
                },
                "filename": {
                    "type": "string",
                    "description": ("data 形态**必填**（扩展名是判格式与认领转换器的依据）；"
                                    "text 形态下兼作标题"),
                },
                "encoding": {
                    "type": "string",
                    "enum": ["base64", "utf-8"],
                    "description": "data 形态的字节编码方式（默认 utf-8）",
                },
                "kind": {"type": "string",
                         "description": "（可选）强制指定类型，一般不用传"},
                "force": {"type": "boolean",
                          "description": "（可选）同内容已投喂过也重跑"},
                "dry_run": {"type": "boolean",
                            "description": "（可选）只查重与认领转换器，一个字都不写"},
                "note": {"type": "string", "description": _NOTE_DESC},
            },
            "required": ["value"],
        },
    },
    {
        "name": "feed_list",
        "description": ("列出已投喂的素材（可按状态或低质量筛选）。"
                        "用来回答「我投过什么、哪些需要复核」以及确认一次投喂是否落库。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": ("（可选）received / converted / published / "
                                    "failed / retracted"),
                },
                "low_quality": {"type": "boolean",
                                "description": "（可选）只看质量低或有告警的"},
                "limit": {"type": "integer",
                          "description": "返回条数（默认 20，最大 200）"},
                "note": {"type": "string", "description": _NOTE_DESC},
            },
        },
    },
    {
        "name": "feed_status",
        "description": (
            "投喂素材库的健康快照：各状态计数、需人工复核的条数、当前格式白名单、"
            "产物体检（P0/P1）。给 doc_id 时改为看**单条**素材的详情"
            "（三段路径 / 转换器 / 质量 / 告警 / 失败原因）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string",
                           "description": "（可选）看这条素材的详情"},
                "note": {"type": "string", "description": _NOTE_DESC},
            },
        },
    },
]


# ---------------------------------------------------------------------------
# JSON-RPC / MCP 处理
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 调用审计：logs/mcp.log（Agent 侧记忆操作的事实记录，供溯源与查询）
#
# 为什么放在 _tools_call 而不是各工具内部：它是 stdio 与 Streamable HTTP
# **共用的唯一分发点**，包一层即 100% 覆盖，且五个工具零改动。
# 为什么不让 Agent 手动写日志：Skill 自己的记述是"这类依赖自觉的动作在高负载
# 下会漏触发"，而审计的价值全在完整性——漏一条就无法区分"没做"与"没记"。
# Agent 的**意图**（为什么）由可选参数 note 补充，随同一次调用一起落盘。
# ---------------------------------------------------------------------------

_AUDIT_TEXT_CAP = 400


def _audit_args(args: dict) -> dict:
    """审计用参数：正文只留摘要 + 字数。

    正文全文已在记忆库（凭结果里的 trace id 可回查），日志里再存一份既冗余，
    也让敏感内容二次落盘。
    """
    out: dict = {}
    for k, v in args.items():
        if k == "content" and isinstance(v, str):
            out["content_chars"] = len(v)
            out["content_head"] = v[:80]
        elif isinstance(v, str) and len(v) > 300:
            out[k] = v[:300] + "…"
        else:
            out[k] = v
    return out


def _audit_digest(text: str) -> dict:
    """从结果文本里轻量提取关键标识（提不到就留空，绝不影响主流程）。"""
    d: dict = {}
    m = re.search(r"\bid=(\S+?)[\s，,、)）]", text)
    if m:
        d["trace_id"] = m.group(1)
    m = re.search(r"(\d+)\s*条命中", text)
    if m:
        d["hits"] = int(m.group(1))
    return d


def _audited(name: str, args: dict, fn: Callable[[dict], str]) -> str:
    """执行工具并写审计（call + result 两条，以 call_id 关联）。

    记两条而不是一条：只记结果的话，"发起了却没有返回"（超时、进程被杀）就
    完全无迹可寻——而那恰恰是审计最该抓到的情况。
    """
    from agentmemhub.logs import audit_mcp

    cid = uuid.uuid4().hex[:12]
    t0 = time.perf_counter()
    base = {"kind": "mcp", "call_id": cid, "tool": name, "agent": _AGENT}
    audit_mcp({**base, "ts": round(time.time(), 3), "phase": "call",
               "args": _audit_args(args)})
    try:
        text = fn(args)
    except Exception as e:
        audit_mcp({**base, "ts": round(time.time(), 3), "phase": "result",
                   "ok": False,
                   "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                   "error": f"{type(e).__name__}: {e}"[:300]})
        raise
    audit_mcp({**base, "ts": round(time.time(), 3), "phase": "result", "ok": True,
               "elapsed_ms": round((time.perf_counter() - t0) * 1000),
               "digest": _audit_digest(text),
               "result_head": text[:_AUDIT_TEXT_CAP]})
    return text


def _err(mid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": code, "message": message}}


class MCPHandler:
    """一次 stdio 会话：逐行读 JSON-RPC 请求，逐行回响应（可注入流做测试）。"""

    def __init__(self, stdin=None, stdout=None):
        self._in = stdin or sys.stdin
        self._out = stdout or sys.stdout

    def run(self) -> None:
        for line in self._in:
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            reply = self._dispatch(line)
            if reply is not None:
                self._out.write(json.dumps(reply, ensure_ascii=False) + "\n")
                self._out.flush()

    def _dispatch(self, line: str) -> Optional[dict]:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return _err(None, -32700, "Parse error")
        return self._dispatch_msg(msg)

    def _dispatch_msg(self, msg: Any) -> Optional[dict]:
        """JSON-RPC 消息 → 响应（stdio 与 Streamable HTTP 共用）。"""
        if not isinstance(msg, dict) or "method" not in msg:
            return _err(msg.get("id") if isinstance(msg, dict) else None,
                        -32600, "Invalid Request")
        mid = msg.get("id")
        method = msg["method"]
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if mid is None:                       # 通知：不回复
            self._notify(method, params)
            return None
        try:
            return {"jsonrpc": "2.0", "id": mid,
                    "result": self._handle(method, params)}
        except _ToolError as e:
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": str(e)}],
                               "isError": True}}
        except LookupError as e:
            return _err(mid, -32601, str(e))
        except Exception:
            return _err(mid, -32603, "Internal error")

    def _notify(self, method: str, params: dict) -> None:
        pass    # notifications/initialized 等通知无需动作

    def _handle(self, method: str, params: dict) -> Any:
        if method == "initialize":
            ver = params.get("protocolVersion") or "2024-11-05"
            return {"protocolVersion": ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": _TOOLS}
        if method == "tools/call":
            return self._tools_call(params)
        raise LookupError(f"unknown method: {method}")

    def _tools_call(self, params: dict) -> dict:
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        fn = _TOOL_HANDLERS.get(name)
        if fn is None:
            raise LookupError(f"unknown tool: {name}")

        def _run(a: dict) -> str:
            # 引擎未运行时**记忆工具**统一返回明确指引（网关不代管引擎生命周期）。
            # feed 工具**跳过这道检查**：它们是本地文件处理，与索引是否就绪无关 ——
            # "索引没建好就不能投喂"没有任何道理（投喂产物落在旁路根，本来也不进索引）。
            if name not in _ENGINE_FREE_TOOLS and engine_api.auth_state() is None:
                raise _ToolError(_engine_hint())
            return fn(a)

        # 审计包在引擎可用性检查**之外**：Agent 试图操作但引擎离线，同样是
        # 必须留痕的事实（否则"没做"与"做了但失败"无从区分）。
        return {"content": [{"type": "text", "text": _audited(name, args, _run)}]}


def _force_utf8_stdio() -> None:
    """把 stdio 切到 UTF-8（MCP 协议规定 UTF-8）。

    Windows 上 ``sys.stdin``/``sys.stdout`` 默认走 locale 编码（cp936）：
    不强制时中文会在 stdio 上损坏——客户端发来的 UTF-8 中文被按 cp936
    解码（读进来就已损坏，语义检索会直接报 tokenizer 错），服务端写出的
    中文被编成 cp936（对端按 UTF-8 解成乱码）。
    只对支持 ``reconfigure`` 的文本流生效，测试注入的 StringIO 不受影响。
    """
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


def run_stdio() -> None:
    """stdio 传输：逐行读 stdin，逐行写响应（Agent host 拉起子进程）。"""
    _force_utf8_stdio()
    MCPHandler().run()


# ---------------------------------------------------------------------------
# Streamable HTTP 传输：单 endpoint POST /mcp（非流式 JSON 响应）
# 依赖 fastapi/uvicorn（属于 [web] extra）；stdio 模式不需要它们
# ---------------------------------------------------------------------------

def _http_err(mid: Any, code: int, message: str, status: int):
    from fastapi.responses import JSONResponse
    return JSONResponse(_err(mid, code, message), status_code=status)


def build_http_app():
    """构造 Streamable HTTP MCP server（POST /mcp；GET 405；DELETE 结束会话）。"""
    if not _HAS_FASTAPI:
        raise RuntimeError("--http 需要 web 依赖：uv pip install -e '.[web]'")
    import uuid

    from fastapi import FastAPI, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse, Response

    app = FastAPI(title="AgentMemHub MCP (Streamable HTTP)",
                  version=SERVER_INFO["version"],
                  docs_url=None, openapi_url=None)
    handler = MCPHandler()
    _sessions: set[str] = set()      # 宽松会话簿：记录但不强制校验

    @app.post("/mcp")
    async def mcp_post(request: Request):
        ctype = request.headers.get("content-type") or ""
        if "application/json" not in ctype:
            return _http_err(None, -32600,
                             "Content-Type must be application/json", 415)
        try:
            msg = json.loads((await request.body()).decode("utf-8"))
        except Exception:
            return _http_err(None, -32700, "Parse error", 400)
        if not isinstance(msg, dict) or "method" not in msg or "jsonrpc" not in msg:
            return _http_err(msg.get("id") if isinstance(msg, dict) else None,
                             -32600, "Invalid Request", 400)
        sid = request.headers.get("mcp-session-id")
        if msg.get("method") == "initialize":
            sid = sid or uuid.uuid4().hex
            _sessions.add(sid)
        # 工具调用/引擎请求是阻塞 IO，放线程池避免卡事件循环
        reply = await run_in_threadpool(handler._dispatch_msg, msg)
        if reply is None:                 # 通知（如 notifications/initialized）
            return Response(status_code=202)
        headers = {"Mcp-Session-Id": sid} if sid else {}
        return JSONResponse(reply, headers=headers)

    @app.get("/mcp")
    def mcp_get():
        # 无服务器主动推送：GET SSE 流不支持，明确 405
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})

    @app.delete("/mcp")
    def mcp_delete(request: Request):
        sid = request.headers.get("mcp-session-id")
        if sid:
            _sessions.discard(sid)
        return Response(status_code=204)

    return app


def run_http(host: str = "127.0.0.1", port: int = 9100) -> None:
    """常驻 Streamable HTTP 服务：一台机器共享记忆引擎给多个客户端。"""
    try:
        import uvicorn
    except ImportError:      # pragma: no cover
        raise SystemExit("--http 需要 web 依赖：uv pip install -e '.[web]'")
    uvicorn.run(build_http_app(), host=host, port=port, log_level="info")


def _harvest_probe() -> None:
    """启动时顺手**收割一次异步任务**（daemon 线程，绝不阻塞 MCP 初始化）。

    离线批次是异步的（等厂商 18 分钟 ~ 24 小时），完成后总要有人回读 + 落盘。项目
    刻意**不做常驻轮询、没有 daemon**，所以把它挂在"进程启动"这种天然事件上 ——
    用户每次开 DSH 都会顺带检查一次。队列空时它零成本立即返回（只读一次本地文件）。

    异常一律吞掉：收割是旁路，绝不能影响 MCP 的启动与响应。
    """
    try:
        from agentmemhub import wiki_triggers
        wiki_triggers.harvest_now()
    except Exception:                       # noqa: BLE001 —— 旁路
        pass


def main() -> None:
    """stdio 入口（python -m agentmemhub mcp_server / console script）。"""
    # 用局部导入而不是模块级别名：`mcp_server` 里的 `_th` 只在别的函数内部导入过，
    # 模块级并没有这个名字 —— 而 `tests/test_console.py` 有一条"包内不得有未定义
    # 全局名"的静态检查会（正确地）拦下它。
    import threading
    threading.Thread(target=_harvest_probe, daemon=True).start()
    run_stdio()


if __name__ == "__main__":
    main()
