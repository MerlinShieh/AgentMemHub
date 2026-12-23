"""AgentMemHub ↔ agentmemhub.rag 协议桥（R3）：以 /api/v1 端点语义在进程内实现（取代 HTTP 引擎）。

设计（详见 docs/rag-bridge-switch-plan.md）：
- 唯一接缝：engine_api.engine_request/auth_state/daemon_status 在 backend=rag 时
  派发进本模块——MCP 五工具、web 网关、cli 的调用方代码与响应形状零改动；
- trace 语义 = 轮次视图（units 按 turn_key 聚合），refId 解析序：
  legacy_id → src_id → 数字 unit_id（保证 memory_score 跨系统回指）；
- 引擎「存值不判值」：feedback 聚合调 rag.memstore（确定性算术），
  LLM 评分策略仍留 agentmemhub/scoring.py；
- 本模块不 import fastapi / 不触网 / 不起服务——纯进程内函数。
"""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from typing import Any, Optional

from agentmemhub.rag import memstore
from agentmemhub.rag.config import Settings, load_settings
from agentmemhub.rag.ingest import (
    ensure_bridge_schema,
    ensure_vec_table,
    open_index,
    write_models,
)
from agentmemhub.rag.memstore import (
    content_anchor,
    ensure_memstore_schema,
    put_feedback,
    set_user_feedback,
)
from agentmemhub.rag.runtime import get_active_embedder, get_embedder
from agentmemhub.rag.search import Hit, hybrid_search

_SETTINGS: Optional[Settings] = None
_SETTINGS_KEY: tuple[str, object] | None = None
_INJECTED = False


def _derive_settings() -> Settings:
    """以 `agentmemhub.yaml` 的 `rag.models` 为模型锚，但索引/源库路径跟随 data_dir。

    这样测试沙箱（AGENTMEM_HUB_DATA_DIR）与生产单一真源天然一致：
    index_db=<data_dir>/session_rag.db，source_db=config.db_path。
    """
    from agentmemhub import config
    from agentmemhub.paths import active_data_dir
    base = load_settings()                      # 校验 rag.models + 模型文件齐全
    cfg = config.config()
    data_dir = active_data_dir()
    return dataclasses.replace(
        base,
        root=data_dir.parent if base.root != data_dir else base.root,
        source_db=cfg.db_path,
        index_db=data_dir / "session_rag.db",
        log_dir=_hub_log_dir(),
    )


def _hub_log_dir():
    try:
        from agentmemhub import logs
        return logs.log_dir()
    except Exception:
        import pathlib
        return pathlib.Path("logs")


def settings() -> Settings:
    global _SETTINGS, _SETTINGS_KEY
    if _INJECTED and _SETTINGS is not None:
        return _SETTINGS
    # 配置 PUT 后 `config.reset()` 会换掉单例；只清 config 不够，这里必须
    # 跟着目录签名失效，否则同一进程仍会用旧数据目录与旧模型清单。
    from agentmemhub import config as hub_config
    cfg = hub_config.config()
    # 存对象本身而不是 id(cfg)：id 在对象回收后可被复用，会把旧 Settings
    # 错配给一份新配置。强引用只在当前缓存命中期间保留，旧对象随 key 替换释放。
    key = (str(cfg.data_dir), cfg)
    if _SETTINGS is None or _SETTINGS_KEY != key:
        _SETTINGS = _derive_settings()
        _SETTINGS_KEY = key
    return _SETTINGS


def configure(settings: Settings) -> None:
    """测试/启动期注入（tmp 沙箱隔离用），同时清空 embedder 缓存避免跨库串味。"""
    global _SETTINGS, _SETTINGS_KEY, _INJECTED
    _SETTINGS = settings
    _SETTINGS_KEY = None
    _INJECTED = True
    from agentmemhub.rag.runtime import reset_embedders
    reset_embedders()


def reset_settings() -> None:
    global _SETTINGS, _SETTINGS_KEY, _INJECTED
    _SETTINGS = None
    _SETTINGS_KEY = None
    _INJECTED = False


def _conn() -> sqlite3.Connection:
    conn = open_index(settings().index_db)
    conn.row_factory = sqlite3.Row
    ensure_bridge_schema(conn)
    ensure_memstore_schema(conn)
    return conn


# ── 标识与轮次视图 ─────────────────────────────────────────────────────

def resolve_unit_id(conn: sqlite3.Connection, ref: str) -> Optional[int]:
    """refId → unit id：legacy_id（mcp_*/trac_*）→ src_id → 数字 id。"""
    ref = str(ref or "").strip()
    if not ref:
        return None
    row = conn.execute(
        "SELECT id FROM units WHERE legacy_id=? OR src_id=? LIMIT 1",
        (ref, ref)).fetchone()
    if row:
        return int(row[0])
    if ref.startswith("unit:") and ref[5:].isdigit():
        row = conn.execute("SELECT id FROM units WHERE id=?",
                           (int(ref[5:]),)).fetchone()
        return int(row[0]) if row else None
    if ref.isdigit():
        row = conn.execute("SELECT id FROM units WHERE id=?", (int(ref),)).fetchone()
        return int(row[0]) if row else None
    return None


def _group_key(r: sqlite3.Row) -> str:
    # 蒸馏记忆（role='distilled'）与 Agent 原子记忆**各自成轮**：
    # 它们的正文是"一条结论"，不是一段对话。
    # 若按 turn_key 并进原对话轮，一次评分会覆盖同轮的多条记忆（实测一轮最多
    # 3 条蒸馏行），而且评的是对话质量而不是这条记忆本身的价值。
    if r["role"] == "distilled" or r["source"] == "memory":
        return f"unit:{r['id']}"          # 一条记忆一轮
    if r["turn_key"]:
        return f"t:{r['source']}/{r['conversation_id']}/{r['turn_key']}"
    return f"unit:{r['id']}"


def _rows_to_traces(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """units(+values) → TraceDTO 形状的轮次视图（ts 毫秒，对齐旧口径）。"""
    groups: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault(_group_key(r), []).append(r)
    out: list[dict[str, Any]] = []
    for g in groups.values():
        g.sort(key=lambda r: (r["seq"] or 0))
        users = [r for r in g if r["role"] == "user"]
        agents = [r for r in g if r["role"] == "assistant"]
        anchor = users[0] if users else g[0]
        user_text = "\n".join(r["text"] for r in users)
        agent_text = "\n".join(r["text"] for r in agents)
        if not user_text and not agent_text:
            # 组内既没有 user 也没有 assistant（蒸馏记忆这类「一条结论一轮」）：
            # 正文本身就是被评估对象，放进 agentText 让评分拿得到。
            # 缺了这一步，`role='distilled'` 的行会因两个字段都空而被
            # `turn_refs` 当空壳剔除 —— 蒸馏记忆就永远评不到。
            agent_text = "\n".join(
                r["text"] for r in g if (r["text"] or "").strip())
        vals = [r["value"] for r in g if r["value"] is not None]
        manuals = [r["manual_value"] for r in g if r["manual_value"] is not None]
        out.append({
            "id": anchor["legacy_id"] or anchor["src_id"] or f"unit:{anchor['id']}",
            "ts": int(anchor["time"] or 0) * 1000,
            "episodeId": anchor["conversation_id"],
            "sessionId": anchor["conversation_id"],
            "userText": user_text,
            "agentText": agent_text,
            # 评分输入形态：对话轮按「用户/助手」拼，记忆按「记忆内容」给 ——
            # 把一条蒸馏结论硬塞进「用户：… 助手：…」的模板会误导三轴判断。
            "kind": ("memory" if (anchor["role"] == "distilled"
                                  or anchor["source"] == "memory") else "dialogue"),
            "summary": (anchor["title"] or "")[:200],
            # 手动加权优先于自动聚合值（与 ValueStore.values 的读取口径一致）
            "value": manuals[0] if manuals else (vals[0] if vals else 0.0),
            "manualValue": manuals[0] if manuals else None,
            "source": anchor["source"],
            "conversationId": anchor["conversation_id"],
        })
    out.sort(key=lambda t: t["ts"], reverse=True)
    return out


_SELECT_TRACE = (
    "SELECT u.id, u.source, u.conversation_id, u.seq, u.role, u.turn_key,"
    " u.time, u.title, u.src_id, u.legacy_id, u.text, v.value, v.manual_value"
    " FROM units u LEFT JOIN unit_values v ON v.unit_id = u.id")


#: 非页面层的**字面证据**信号集合 —— 与页面层同源（`search._PAGE_LITERAL_SIGNALS`）。
#: 命中这些通道说明"查询词真的出现在文本里"，是拼错/近义查询下真相关的关键线索。
_LITERAL_SIGNALS = frozenset({"phrase", "ident", "fts"})


def _has_literal(h: dict) -> bool:
    """该条目是否命中字面通道（查询词真的出现在文本里）。"""
    return bool(set(h.get("signals") or ()) & _LITERAL_SIGNALS)


def safe_cutoff_hits(hits: list[dict], *, max_keep: int = 5,
                     floor_ratio: float = 0.7,
                     page_max_keep: int = 3,
                     literal_seats: int = 1) -> list[dict]:
    """终审：**高分优先 + 低分字面兜底**（与页面层同构）。

    **页面层准入**（kind='page'）：这里曾是页面刷屏的直接推手——给页面
    0.5×top 的宽松门限，并且**从 max_keep 之外把页面捞回结果**，等于"页面
    永远进结果"。实测（12 个真实查询）：12/12 出现页面、结果里平均 4.2 条
    是页面，与知识库无关的查询也整条全是页面。

    现在分两步：**该不该进结果**已由 `search.apply_page_policy` 用"证据类型"
    判定（分数不可用——页面融合分与相关性甚至反相关：相关页 0.21×top、
    噪声页 0.63×top）。所以这里对页面**不再套分数门限**，只执行配额，并且
    **不参与 `max_keep` 窗口截断**——页面分数天然低、排在末尾，按窗口切会
    正好把它切掉（实测：k=20 时页面掉出 `hits[:20]` 窗口而消失，k=8 时正常）。

    **非页面层的字面兜底席**（2026-09-22 补）：本函数此前对非页面只套一条
    乘性相对门限 `score ≥ floor_ratio × top`，而 **top 本身可能是噪声**——
    拼错查询 `windowsctrol` 的 top1 是完全无关的字面命中（1.238），门限因此
    被抬到 0.990，24 条候选只剩 4 条，真相关的「WindowsControl 项目架构与
    技术栈」(0.701，命中 fts+vec) 被白白切掉。而**同一批结果里页面**因为有
    字面兜底席，连 0.195 的真相关页都进了结果——**这个不对称本身就是缺陷**。

    所以规则与页面层对齐（用户验收标准同样是"不遗漏 > 排序靠前 > 噪声可容忍"）：
      ① 高分（≥ 门限）优先，但为字面兜底**留出席位**；
      ② 低分但命中字面通道的，用兜底席救回；
      ③ **只救有字面证据的**——低分且只有向量分的仍然切掉，否则等于取消门限。
    """
    if not hits:
        return []
    top = hits[0]["score"] or 0.0
    thr = floor_ratio * top
    pages = [h for h in hits if h.get("kind") == "page"][:page_max_keep]
    others = [h for h in hits if h.get("kind") != "page"]
    # 页面占名额（不是额外叠加），总数守恒 ≤ max_keep——否则调用方按 max_keep
    # 再截一次就会把末尾的页面切掉（面板 top 截断实测踩过）
    room = max(max_keep - len(pages), 0)

    high = [h for h in others if (h["score"] or 0.0) >= thr]
    low_lit = [h for h in others
               if (h["score"] or 0.0) < thr and _has_literal(h)]

    picked: list[dict] = []
    seen: set[tuple] = set()

    def take(lst: list[dict], cap: int) -> None:
        for h in lst:
            if len(picked) >= cap:
                return
            # 去重键：优先 refId（同一 unit 不重复入选）；**缺失时退回对象身份**。
            # 不能写成 `(h.get("refId"), h.get("kind"))` —— 那样所有没有 refId 的
            # 条目都成了同一个键 (None, None)，会被误判成重复而**静默只剩第一条**
            # （既有测试 test_safe_cutoff_hits_rules 当场抓到）。
            key = h.get("refId") or id(h)
            if key in seen:
                continue
            picked.append(h)
            seen.add(key)

    seats = min(max(literal_seats, 0), room)
    take(high, room - seats)      # ① 高分优先，给字面兜底留出席位
    take(low_lit, room)           # ② 低分但有字面证据的模糊匹配
    take(high, room)              # ③ 某一类不足时另一类补齐

    out = sorted(picked + pages, key=lambda h: -(h["score"] or 0.0))
    if out:
        return out
    # 兜底：非页面条目即使低于门限也保 1 条（"至少给一条"的既有语义）；
    # 一条都没有时不硬塞噪声页。
    return others[:1]


# ── 端点语义实现 ───────────────────────────────────────────────────────

#: 面板语义检索的默认返回上限。curate 只做「相关度截断」不做「硬砍到 5 条」——
#: 用户搜东西期望看到"有哪些相关"，5 条过少（R6 体验反馈）。
SEARCH_MAX_HITS = 20

#: 召回面上"同内容双投影"的两种前缀：Agent 直写落账（`mcp_`）与蒸馏投影（`dst_`）。
_PROJECTION_PREFIXES = ("mcp_", "dst_")


def _dedupe_projections(hits: list, refmap: dict) -> list:
    """把"同一条内容的双投影"合并成一条（保留分数最高的那份）。

    背景（2026-09-22 实测）：Agent 直写记忆在召回面有**两份内容相同**的单元 ——
    `mcp_<hash>`（`memory_save` 写引擎时产生）与 `dst_<hash>`（蒸馏 S4 投影）。
    后果有两个：

      · 结果里同一条**重复出现**（用户可见）；
      · 更麻烦的是它们**各占一个席位** —— 实测会把"低分字面兜底席"也吃掉，
        把别的条目挤出去。

    **两个判据都用**（任一命中即视为同一条）：

    ① **src_id 里的内容 hash 配对**。注意这依赖一个**未写在文档里的巧合**：
       `content_anchor()` 用**原始**内容算 `sha256[:16]`，而
       `distilled_memories.content_hash`（`fingerprint()`）用**规范化后**的内容 ——
       两者只在"入库时内容没被改动"时才相同。实测 114 条 `mcp_` 单元里
       **11 条 hash 分叉**（入库时 `sanitize.redact` 改动了内容），所以光靠 hash
       会漏。
    ② **正文归一化后比对**兜底 —— 实测配对成功的那些**正文 100% 相同**，
       正好补上 ① 漏掉的 11 条。跨会话同内容不会误伤：`dst_` 锚不含会话，
       同 hash 本来就只有一个投影行。

    只对 `kind == "memory"` 生效 —— 消息层/页面层的同文重复另有成因，不在本函数
    范围。`hits` 已按分数降序，所以保留的自然是分数高的那份（实测 `mcp_` 侧因
    Agent 写入基础分更高而胜出，符合预期）。
    """
    seen_key: set[str] = set()
    seen_text: set[str] = set()
    out: list = []
    for h in hits:
        if h.kind == "memory":
            src = (refmap.get(h.unit_id) or {}).get("srcId", "")
            key = ""
            for p in _PROJECTION_PREFIXES:
                if src.startswith(p):
                    key = src[len(p):]
                    break
            txt = " ".join((h.text or "").split())
            if (key and key in seen_key) or (txt and txt in seen_text):
                continue
            if key:
                seen_key.add(key)
            if txt:
                seen_text.add(txt)
        out.append(h)
    return out


def search(agent: str, query: str, *, k: int = SEARCH_MAX_HITS,
           curate: bool = True, origin: str = "",
           exclude_session: tuple[str, str] | None = None) -> dict:
    """POST /api/v1/memory/search 的 rag 实现（hits 形状对齐 RetrievalResultDTO）。

    额外带回会话定位信息（source/conversationId/turnKey/title），
    让面板能把命中项点开跳回对应会话的对应轮次；并带回**层级**（kind：
    page/memory/message）与**来源**（origin：native 自有沉淀 / external 外投）。
    origin 可用于只召回某一来源（空=全部）。
    """
    t0 = time.perf_counter()
    st = settings()
    vstore = memstore.ValueStore(st.index_db)
    # 候选宽度与相对阈值由**召回档位**（rag.retrieval.recall_level）统一给，
    # 这里不再自行推算，避免"代码里的隐式默认"与配置里的档位各说各话。
    hits = hybrid_search(
        st, query, k=k, expand_turns=False,
        exclude_session=exclude_session,
        value_provider=vstore,
        no_decay_ids=vstore.no_decay_ids,
        origin=origin,
        log=_log())
    refmap: dict = {}
    if hits:
        conn = _conn()
        try:
            marks = ",".join("?" * len(hits))
            for r in conn.execute(
                f"SELECT id, source, conversation_id, turn_key, title,"
                f" legacy_id, src_id FROM units WHERE id IN ({marks})",
                [h.unit_id for h in hits]):
                refmap[r["id"]] = {
                    "refId": r["legacy_id"] or r["src_id"] or f"unit:{r['id']}",
                    # src_id 用于"同内容双投影"去重（见 _dedupe_projections）
                    "srcId": r["src_id"] or "",
                    "source": r["source"],
                    "conversationId": r["conversation_id"],
                    "turnKey": r["turn_key"] or "",
                    "title": r["title"] or "",
                }
        finally:
            conn.close()
    # 同一条直写记忆在召回面有两份投影 → 先合并再成型（否则结果里重复、且各占席位）
    hits = _dedupe_projections(hits, refmap)
    dto_hits = []
    for h in hits:
        m = refmap.get(h.unit_id) or {}
        # 页面层（L2 知识页）：snippet 用摘要（聚合答案的要点，比截断正文更
        # 可读）；正文按 wikiPath 按需读（两阶段召回）。其余层保持原样。
        if h.kind == "page":
            snippet = h.summary or h.text[:200]
        else:
            snippet = (h.title + " | " if h.title else "") + h.text[:200]
        dto_hits.append({
            "tier": 2, "refKind": "trace",
            "refId": m.get("refId", f"unit:{h.unit_id}"),
            "score": round(h.score, 4),
            "snippet": snippet,
            # 会话定位（面板点击跳转用）；原子记忆（source='memory'）无会话
            "source": m.get("source", ""),
            "conversationId": m.get("conversationId", ""),
            "turnKey": m.get("turnKey", ""),
            "title": m.get("title", ""),
            "atomic": m.get("source") == "memory",
            # 知识层级（page/memory/message）：页面是聚合答案、记忆是具体
            # 结论、消息是原始细节——调用方据此决定呈现与是否下钻
            "kind": h.kind,
            "wikiPath": h.wiki_path or "",
            "summary": h.summary or "",
            # 数据来源：native=自有记忆沉淀 / external=外部投喂
            "origin": h.origin,
            # 命中的通道集合。字面通道（fts/ident/phrase）说明**查询词真的出现
            # 在文本里** —— 终审的"低分字面兜底席"靠它判定（见 safe_cutoff_hits）
            "signals": sorted(h.signals),
            # 内部用：生命周期命中统计要按 unit 记账，而 DTO 只带 refId。
            # 记录后立刻从响应里剔除（见下方）。
            "_uid": h.unit_id,
        })
    if curate:
        # 相关度截断：阈值与席位都来自**召回档位**（rag.retrieval.recall_level）
        # ——档位越高越宽松（详见 rag/config.py 的 RECALL_LEVELS）
        policy = st.page_policy
        profile = st.recall_profile
        # 档位给默认席位，但调用方显式要更多时必须满足（MCP topK 上限 30、
        # 面板 top=50）；否则“传了 k=30 仍只回 20 条”是静默截断。
        max_keep = max(int(k or 0),
                       int(profile.get("search_max_hits") or SEARCH_MAX_HITS))
        dto_hits = safe_cutoff_hits(
            dto_hits, max_keep=max_keep,
            floor_ratio=float(profile.get("curate_floor", 0.7)),
            page_max_keep=int(policy.get("max_in_results", 5)),
            literal_seats=int(profile.get("nonpage_literal_seats", 1)))
    # 命中统计必须记**最终返回**的这批（2026-12-08 修）。
    # 此前埋在 `hybrid_search` 出口，记的是**终审截断之前**的列表 —— 被
    # `safe_cutoff_hits` 切掉的条目也 `hit_count+1`、`last_hit_at` 刷新，于是：
    #   · 衰减续命锚点被"用户从没看见过的记忆"顶前；
    #   · `never_hit` 分层失真 ⇒ 本该被清理的条目永远进不了生命周期候选；
    #   · eval / bench 的查询也会计入（它们直接调 `hybrid_search`）。
    try:
        from agentmemhub.rag.recall_stats import record_hits
        record_hits(st.index_db, [d["_uid"] for d in dto_hits if "_uid" in d])
    except Exception as e:                       # 旁路：统计失败绝不影响检索
        _log().warning("召回命中统计失败（不影响检索结果）: %s", e)
    for d in dto_hits:
        d.pop("_uid", None)
    ctx = "\n".join(f"- {d['snippet'][:160]}" for d in dto_hits[:3])
    return {"hits": dto_hits, "injectedContext": ctx,
            "tierLatencyMs": {"rag": round((time.perf_counter() - t0) * 1000)}}


def traces_list(limit: int = 20, offset: int = 0) -> dict:
    """GET /api/v1/traces?groupByTurn=1 的 rag 实现（时间倒序轮次视图）。

    ⚠️ **offset 只能应用一次**（2026-12-08 修）：此前 SQL 用 `OFFSET offset*3`
    跳 unit、再对 trace 列表切 `[offset:offset+limit]` —— 双重跳，`offset>0`
    时返回的是"大约第 4×offset 条开始的窗口"，还可能凑不满 limit。
    现在改成"取足够覆盖 offset+limit 条 trace 的 unit 窗口，只在 trace 层切一次"。

    `total` 仍返回 **unit 总数**（不是 trace 数）—— 前端把它当"共有多少条记录"
    展示，翻页按 `nextOffset` 走。要精确 trace 数需要按 `_group_key` 聚合，
    成本与收益不成比例。
    """
    conn = _conn()
    try:
        total = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        # 每个 trace 平均约 1~3 个 unit；上界封顶避免深翻页退化成全表扫描
        fetch_n = min((offset + limit) * 3, 6000)
        rows = conn.execute(
            _SELECT_TRACE + " ORDER BY u.time DESC, u.id DESC LIMIT ?",
            (fetch_n,)).fetchall()
        traces = _rows_to_traces(rows)[offset:offset + limit]
        return {"traces": traces, "limit": limit, "offset": offset,
                "total": total, "nextOffset": offset + limit}
    finally:
        conn.close()


def save_memory_trace(
    text: str,
    *,
    tid: str = "",
    ts: int | None = None,
    value: float = 0.0,
    priority: float | None = None,
    tags: list[str] | None = None,
    origin: str = "native",
    embedder=None,
) -> dict:
    """写入一条 Agent 直写记忆（units + 多模型向量 + 可选初始分）。

    这是 MCP `memory_save` 的唯一写入口（v2.8 起不再经 bundle/HTTP 导入语义）：

    - **幂等**：`tid` 落 `legacy_id`，同 id 重放返回 `skipped`；不带 tid 则总是新增。
    - **多模型**：按 `rag.write.order` 逐模型嵌入并写各自向量表（与 `run_ingest`
      同语义）——只写 active 一个模型时，一旦配置换模型（而进程仍缓存旧 active），
      新记忆会落进另一张表、在召回侧"隐形"。
    - **origin 逐条可声明**：`external`=外部投喂 / 缺省 `native`=自有沉淀。Agent 用
      Read 读完 PDF/图片后把结论写回走的正是这条通路，不写 origin 会让外部知识被
      标成"自有沉淀"（2026-10-10 实测缺口）。取值非法回落 `native`，不写脏值。
    - **tags**：只透传（引擎不解释语义），存 JSON 数组文本供面板筛选与溯源。
    """
    text = (text or "").strip()
    if not text:
        return {"imported": 0, "skipped": 1}
    st = settings()
    conn = _conn()
    try:
        if tid and conn.execute("SELECT 1 FROM units WHERE legacy_id=?",
                                (tid,)).fetchone():
            # 与下面的内容级重复同因：这不是“重试稍后”的临时失败，而是
            # 召回侧已有同一条。调用方要据此继续检查账本，修复旧的半成功。
            return {"imported": 0, "skipped": 1, "reason": "duplicate_content"}
        # 内容级兜底（2026-12-08）：历史 `_trace_id` 把毫秒时间戳拼进了哈希，
        # 所以库里存在「同一内容多行」的存量（`src_id` 相同、`legacy_id` 不同）。
        # 幂等键改成内容锚之后，新写法还要挡住这些存量 —— 否则每写一次就再加
        # 一行，而归档按 `src_id` 只能锁到其中一行，另一行仍会被召回。
        _anchor = content_anchor(text)
        _dup = conn.execute(
            "SELECT id FROM units WHERE source='memory' AND src_id=?"
            " ORDER BY id LIMIT 1", (_anchor,)).fetchone()
        if _dup is not None:
            return {"imported": 0, "skipped": 1, "unit_id": int(_dup[0]),
                    "reason": "duplicate_content"}
        emb = embedder or get_active_embedder(st)
        ensure_vec_table(conn, st.active_spec)
        multi: list[tuple] = []
        for mid in st.write_order:
            s = st.model(mid)
            ensure_vec_table(conn, s)
            em = emb if mid == st.active_model else get_embedder(s, settings=st)
            multi.append((s, em.encode_passages([text])))
        tags_json = None
        if tags:
            tags_json = json.dumps([str(x) for x in tags], ensure_ascii=False)
        _origin = origin if origin in ("native", "external") else "native"
        from agentmemhub.memory_identity import canonical_hash
        _mem_hash = canonical_hash(text)
        ts_s = int((ts or time.time() * 1000) // 1000)
        with conn:
            # 先拿写锁再算 MAX(seq)：SELECT 与 INSERT 分开时两个进程会读到
            # 同一个最大值，后到者撞 UNIQUE(source, conversation_id, seq)。
            conn.execute("BEGIN IMMEDIATE")
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM units"
                " WHERE source='memory'").fetchone()[0]
            cur = conn.execute(
                "INSERT INTO units(source, conversation_id, seq, role,"
                " turn_key, src_id, time, title, text, chars, legacy_id,"
                " tags, origin, updated_at, memory_hash)"
                " VALUES('memory','mcp',?,'user','mcp',?,?,?,?,?,?,?,?,?,?)",
                (seq, _anchor, ts_s, "记忆", text, len(text),
                 tid or None, tags_json, _origin, int(time.time()), _mem_hash))
            for s, vecs in multi:
                conn.execute(
                    f"INSERT OR REPLACE INTO {s.vec_table}"
                    "(rowid, embedding) VALUES(?,?)",
                    (cur.lastrowid, bytes(vecs[0])))
            v = float(value or 0.0)
            if v:
                conn.execute(
                    "INSERT OR REPLACE INTO unit_values(unit_id, value,"
                    " r_human, priority, updated_at) VALUES(?,?,?,?,?)",
                    (cur.lastrowid, v, None,
                     float(priority if priority is not None else abs(v)),
                     int(time.time())))
        return {"imported": 1, "skipped": 0, "unit_id": cur.lastrowid}
    finally:
        conn.close()


def feedback(trace_id: str, polarity: str, *, magnitude: float = 1.0,
             channel: str = "explicit", state: bool = False,
             revoke: bool = False) -> dict:
    """POST /api/v1/feedback 的 rag 实现 + 会话级 r_task 滚动聚合。

    state=True：**面板状态式反馈**（先清后写；revoke=True 表示仅清除取消）——
    一个 unit 一条当前表态，反复点不叠加、可干净回退；
    默认 False：**历史累加**语义（上游同源，MCP memory_score / 批量评分沿用）。
    """
    conn = _conn()
    try:
        uid = resolve_unit_id(conn, trace_id)
        if uid is None:
            raise KeyError(f"trace 不存在: {trace_id}")
        if state:
            out = set_user_feedback(conn, uid, None if revoke else polarity,
                                    magnitude=magnitude, channel=channel)
        else:
            out = put_feedback(conn, uid, polarity, magnitude=magnitude,
                               channel=channel)
        src, cid = conn.execute(
            "SELECT source, conversation_id FROM units WHERE id=?",
            (uid,)).fetchone()
        if src != "memory":  # 会话轮次：滚动更新该会话均值分（原 episodes.r_task 语义位）
            r = conn.execute(
                "SELECT AVG(v.value) FROM units u JOIN unit_values v"
                " ON v.unit_id=u.id WHERE u.source=? AND u.conversation_id=?"
                " AND v.value<>0", (src, cid)).fetchone()[0]
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO conv_scores(source, conversation_id,"
                    " r_task, updated_at) VALUES(?,?,?,?)",
                    (src, cid, r, int(time.time())))
        out.update({"traceId": trace_id, "ok": True})
        return out
    finally:
        conn.close()


def rebuild_embeddings(mode: str = "repair", limit: int = 500,
                       offset: int = 0, on_progress=None) -> dict:
    """POST /api/v1/embeddings/rebuild 的 rag 实现。

    rag 写入即嵌入：repair = 给**每个配置模型**的向量表补缺失行；
    rebuild = 无需动作（全量重嵌是 reembed --model 的职责）。

    ⚠️ 必须逐个模型补，不能只补 active：各模型的缺失集合**不一样**
    （实测 small 全覆盖而 base 缺 1 条历史行 —— 写入侧修好之前落的那批）。
    只补 active 会让其余模型永久缺行，而召回是融合多路的，缺一路不会报错，
    只会让那部分内容在另一模型下"隐形"。
    """
    st = settings()
    if mode == "rebuild":
        # 此前这里**什么都不做却返回 `done: True`**（面板/CLI 显示"任务成功"）。
        # 全量重嵌是 `python -m agentmemhub.rag.cli reembed --model <id>` 的职责（按模型遍历全部
        # units，耗时长且可能花大钱），不该藏在一个"补缺失"的接口里。
        raise ValueError(
            "rebuild 模式已停用：全量重嵌请用 `python -m agentmemhub.rag.cli reembed --model <id>`；"
            "本接口只做 repair（补缺失向量）")
    conn = _conn()
    try:
        specs = write_models(st)
        for _s in specs:
            ensure_vec_table(conn, _s)
        updated = 0
        missing_total = 0
        if mode == "repair":
            for spec in specs:
                missing = [r[0] for r in conn.execute(
                    f"SELECT u.id FROM units u LEFT JOIN {spec.vec_table} v"
                    " ON v.rowid=u.id WHERE v.rowid IS NULL")]
                missing_total += len(missing)
                if not missing:
                    continue
                # active 模型直接用调用方可能已缓存的 embedder；其余现取
                emb = (get_active_embedder(st) if spec.id == st.active_model
                       else get_embedder(spec, settings=st))
                for chunk_i in range(0, len(missing), 64):
                    ids = missing[chunk_i:chunk_i + 64]
                    rows = conn.execute(
                        "SELECT id, text FROM units WHERE id IN (" +
                        ",".join("?" * len(ids)) + ") ORDER BY id", ids).fetchall()
                    vecs = emb.encode_passages([r[1] for r in rows])
                    with conn:
                        for (uid, _), v in zip(rows, vecs):
                            conn.execute(
                                f"INSERT OR REPLACE INTO {spec.vec_table}(rowid,"
                                " embedding) VALUES(?,?)", (uid, bytes(v)))
                            updated += 1
                    if on_progress is not None:
                        on_progress(f"补向量 {spec.id}: {updated}/{missing_total}")
        total = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        return {"processed": total, "updated": updated, "failed": 0,
                "done": True, "nextOffset": 0,
                "statsAfter": {"total": total,
                               "missing": max(0, missing_total - updated)}}
    finally:
        conn.close()


def overview() -> dict:
    """GET /api/v1/overview 的 rag 实现。"""
    st = settings()
    conn = _conn()
    try:
        units = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        convs = conn.execute(
            "SELECT COUNT(DISTINCT source||'/'||conversation_id) FROM units"
            " WHERE source<>'memory'").fetchone()[0]
        memory_units = conn.execute(
            "SELECT COUNT(*) FROM units WHERE source='memory'").fetchone()[0]
        vt = st.active_spec.vec_table
        has = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (vt,)).fetchone()
        vecs = conn.execute(f"SELECT COUNT(*) FROM {vt}").fetchone()[0] if has else 0
        return {"ok": True, "episodes": convs, "traces": units,
                "memory_units": memory_units, "skills": {"total": 0},
                "policies": 0, "worldModels": 0,
                "embedder": {"available": units == 0 or vecs > 0,
                             "model": st.active_model},
                "llm": {"available": _scoring_llm_available()},  # 探测 Hub 侧评分 LLM 配置
                "uptimeMs": 0,
                "rag": {"units": units, "vectors": vecs, "model": st.active_model,
                        "coverage": round(vecs / units, 4) if units else 1.0}}
    finally:
        conn.close()


def health() -> dict:
    """GET /api/v1/health 的 rag 实现：记忆库一致性指标（只读）。

    走 `_conn()`，因此顺带执行幂等 schema 迁移 —— 面板任一次调用都会把
    `units.updated_at` 的 NULL 行自愈补齐（旧进程写入的遗留）。
    """
    from agentmemhub import health as health_mod
    conn = _conn()
    try:
        return {"ok": True, **health_mod.collect(conn)}
    finally:
        conn.close()


def health_reclaim() -> dict:
    """POST /api/v1/health/reclaim 的 rag 实现：回收滞留投影（幂等）。

    与 `run_distill` 里自动执行的是同一个 `reclaim_stale_projections`，
    所以手动点一次和跑一次蒸馏效果一致，且可反复执行。
    """
    from agentmemhub import health as health_mod
    conn = _conn()
    try:
        return {"ok": True, **health_mod.reclaim(conn)}
    finally:
        conn.close()


_LLM_PROBE: tuple = (None, 0.0)


def _scoring_llm_available() -> bool:
    """评分 LLM 配置可用性（60s 缓存）：策略在 Hub 侧，stats 面板如实展示。"""
    global _LLM_PROBE
    now = time.time()
    if _LLM_PROBE[0] is not None and now - _LLM_PROBE[1] < 60:
        return _LLM_PROBE[0]
    try:
        from agentmemhub import scoring
        ok = bool(scoring.read_engine_llm())
    except Exception:
        ok = False
    _LLM_PROBE = (ok, now)
    return ok


def probe() -> dict:
    """引擎就绪探测（代替 auth/daemon 探活）：库可开、schema 就绪即在线。"""
    try:
        ov = overview()
        return {"online": bool(ov.get("ok")), "backend": "rag", "summary": ov}
    except Exception as e:
        return {"online": False, "backend": "rag", "error": str(e)}


def all_traces() -> list[dict]:
    """全量轮次视图（scoring list_all_traces 的 rag 等价物，ts 升序）。"""
    conn = _conn()
    try:
        rows = conn.execute(_SELECT_TRACE + " ORDER BY u.time ASC, u.id ASC").fetchall()
    finally:
        conn.close()
    out = _rows_to_traces(rows)
    out.sort(key=lambda t: t["ts"])
    return out


def turn_refs(*, scorable_only: bool = True) -> list[str]:
    """全量轮次锚 id 列表（scoring list_trace_ids 的 rag 等价物）。

    `scorable_only=True`（默认）只返回**真能评的**：评分把 user/agent 正文
    截断后送 LLM，正文为空的条目进 `evaluate_trace` 第一句就
    `return "neutral"` —— 不烧 LLM 钱，但会被写进已评清单（`scored_traces.json`），
    并且让 `score --unscored-count` 的数字虚高。

    2026-10-29 实测：3867 条里 **1197 条**是这种空壳 —— wiki 页面 636、
    `dst_` 蒸馏投影 236（正文在 `distilled_memories`，`units.text` 为空）、
    纯工具轮次 325。剔除后 `--unscored-count` 从 3837 降到约 2670。

    判据只用「有没有正文」，不按 `source` 硬列：将来接新数据源不必回来改这里。
    显式点名评某条（`score --ids` / `--pending`）不受此限 —— 那是调用方的意图。

    **去重**：多个轮次组可能共享同一个 `legacy_id`（`_rows_to_traces` 拿锚点的
    legacy_id/src_id 当 trace id，不同会话里同源写入会撞），实测 2670 条里有
    302 条重复。不去重会让 `--unscored-count` 虚高、`score --all` 的进度分母也虚高
    （下游 `traces_by_ids` 是按 turn_key 去重的，同一 id 只会评一次）。
    """
    out: list[str] = []
    seen: set[str] = set()
    for t in all_traces():
        if scorable_only and not ((t.get("userText") or "").strip()
                                  or (t.get("agentText") or "").strip()):
            continue
        tid = t["id"]
        if tid in seen:
            continue
        seen.add(tid)
        out.append(tid)
    return out


def sync_episode_r_task(trace_ids=None) -> dict:
    """兼容旧签名：rag 后端 conv_scores 在 feedback 时已滚动更新，此函数仅全量重建。"""
    return sync_conv_scores()


def unscored_traces(*, exclude_ids: set[str] | None = None,
                    limit: int | None = None) -> list[dict]:
    """评分枚举（取代 scoring 直连旧库）：无 value 的轮次视图，ts 升序。"""
    conn = _conn()
    try:
        rows = conn.execute(
            _SELECT_TRACE + " ORDER BY u.time ASC, u.id ASC").fetchall()
    finally:
        conn.close()
    traces = _rows_to_traces(rows)
    excl = exclude_ids or set()
    out = [t for t in traces if t["id"] not in excl and t["value"] == 0.0]
    return out[::-1][:limit] if limit else out[::-1]


def traces_by_ids(ids: set[str]) -> list[dict]:
    """定点读轮次视图（scoring 增量路径，取代旧库直读）。

    每个 id 先解析到 unit，再展开其所在轮次的全部 units——
    非锚点 unit（如轮内 assistant 消息）被引用时同样能取回完整轮。
    """
    conn = _conn()
    traces: list[dict] = []
    seen: set[str] = set()
    try:
        for raw in sorted({str(i) for i in ids if i}):
            uid = resolve_unit_id(conn, raw)
            if uid is None:
                continue
            row = conn.execute(
                "SELECT source, conversation_id, turn_key, role FROM units WHERE id=?",
                (uid,)).fetchone()
            # 与 `_group_key` 保持同一口径：蒸馏记忆是「一条记忆一轮」，
            # 不能按 turn_key 展开回原对话（否则 `score --ids <某条记忆>`
            # 会顺带评掉同轮的全部对话与其同伴记忆 —— 实测点 1 条评了 8 条）。
            if (row["turn_key"] and row["source"] != "memory"
                    and row["role"] != "distilled"):
                key = f"t:{row['source']}/{row['conversation_id']}/{row['turn_key']}"
                if key in seen:
                    continue
                seen.add(key)
                rows = conn.execute(
                    _SELECT_TRACE + " WHERE u.source=? AND u.conversation_id=?"
                    " AND u.turn_key=?",
                    (row["source"], row["conversation_id"], row["turn_key"])).fetchall()
            else:
                if f"unit:{uid}" in seen:
                    continue
                seen.add(f"unit:{uid}")
                rows = conn.execute(
                    _SELECT_TRACE + " WHERE u.id=?", (uid,)).fetchall()
            traces.extend(_rows_to_traces(rows))
    finally:
        conn.close()
    traces.sort(key=lambda t: t["ts"])
    return traces


def sync_conv_scores() -> dict:
    """全量重建 conv_scores（面板展示用；取代旧 sync_episode_r_task 全表 backfill）。"""
    conn = _conn()
    try:
        with conn:
            conn.execute("DELETE FROM conv_scores")
            conn.execute(
                "INSERT OR REPLACE INTO conv_scores(source, conversation_id, r_task,"
                " updated_at) SELECT u.source, u.conversation_id, AVG(v.value),"
                " ? FROM units u JOIN unit_values v ON v.unit_id=u.id"
                " WHERE v.value<>0 AND u.source<>'memory'"
                " GROUP BY u.source, u.conversation_id", (int(time.time()),))
        n = conn.execute("SELECT COUNT(*) FROM conv_scores").fetchone()[0]
        return {"conversations": n}
    finally:
        conn.close()


def _log():
    import logging
    return logging.getLogger("asrag.bridge")
