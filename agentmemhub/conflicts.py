"""记忆冲突检测——发现「旧结论已被新结论取代」。

**两条识别路径**（按可靠性排序）：

1. **`wiki` 路径（首选，语义级）**：L2 跨会话聚合时，LLM 本来就在做矛盾识别与
   时效择优（`scripts/wiki_aggregate.py` 的 `_PAGE_RULES` 第 4/5 条），并把结论
   写成正文里的 `> ⚠️ 矛盾：…` / `> ⚠️ 取代关系：…` 引用块。本模块**解析这些
   已有产物**（零提示词改动、零产出风险），把判断沉淀成结构化数据。
   见 `parse_wiki_annotations()` / `ingest_wiki_annotations()`。
2. **规则层（兜底，覆盖从未进 wiki 的记忆）**：向量近邻 + 结构化槽位对比。

为什么优先走 wiki 路径：语义判断本来就由 LLM 做了，另建一套规则既重复又弱
（真实库实测：规则层只能可靠识别"同系列模型换代/唯一端口冲突"）。

⚠️ **两类"矛盾"必须分清**（实测教训）：
- `index.md` 与页面摘要里出现的"矛盾"是**叙述用词**（"内部数据矛盾"、
  "与核心规则自相矛盾"），不是标注 → 解析只认**引用块行首**的 `⚠️ 矛盾：`；
- LLM 也会写"二者并非矛盾，而是条件不同"——这类是**澄清而非冲突**，
  按 `_CLARIFY_MARKERS` 排除。

**只标记、不执行**：所有处置动作（归档/保留/忽略）由人工经 CLI 或面板确认，
归档复用 `memstore.set_manual_value(uid, 0.0)`（撤出召回面、可逆、零新表）。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional

#: 变更标记词：命中即说明这条记忆在描述"某事的改变"（新方通常是取代方）。
#: 中英文分开维护，词表可热改（与 feed 格式白名单同模式：从常量起步）。
CHANGE_MARKERS: tuple[str, ...] = (
    # 中文
    "改为", "改成", "改为用", "换成", "换用", "替换为", "取代", "替代为",
    "迁移到", "不再", "停止使用", "停用", "废弃", "弃用", "取消", "关闭",
    "已删除", "已移除", "回退到", "回滚到", "纠正", "更正", "其实不是",
    # 英文
    "deprecated", "removed", "no longer", "instead of", "replaced by",
    "reverted", "switched to", "migrated to",
)

#: 模型名（`owner/name`）的候选形态。**还要再过一道版本号筛**（见
#: `_MODEL_VERSION_RE`）：技术文本里 `owner/name` 满天飞——GitHub 仓库名
#: （`adbutils/pure-python-adb`）、分支名（`feat/memory-distillation`）、
#: 参数组合（`p1/p2`）都是这个形状，实测把它们当"模型"会让 evolution 类
#: 从 76 对暴涨到 1557 对且几乎全误报。只有 `owner/name` 且 name 带版本号
#: （`xiaomi/mimo-v2.6-flash`）才当作"模型"。
#: `(?<![\w/])` 另外防止把路径片段（`/etc/app.yaml`）误识别成模型名；
#: owner 段要求**字母开头**，否则 `0.873/0.659` 这种数值对被当成模型名
#: （真实库实测踩到：价值分对照表被判成"模型演进"）。
_MODEL_SHAPE_RE = re.compile(
    r"(?<![\w/])([a-z][\w.\-]*/[a-z0-9][\w.\-]*)\b", re.I)
_MODEL_VERSION_RE = re.compile(r"v?\d+\.\d+", re.I)

#: 带**主体名**的版本号：`Mobile_App_AutoTest v1.4.0` / `框架v3.0`。
#:
#: 为什么必须绑主体：裸版本号在不同主题的邻居之间毫无可比性。真实库实测
#: （2026-11-07，2173 条记忆）——只认裸版本号时 13 对里 12 对是误报：
#: `NextChat` vs `github-mcp-server`、`VoiceStudio v0.5.0` vs `NextChat`、
#: `v2.0.0 Release` vs `bge-small-zh-v1.5`，只是"都在聊某个版本号"而已。
#: 唯一正确的那对是 `Mobile_App_AutoTest v1.1.0` vs `... v1.4.0`——
#: **主体相同、版本不同**，这才是"同一事物的换代"。
_VERSIONED_EN_RE = re.compile(
    r"(?:(?<=[\s（(，,。:：、\"'`])|^)([A-Za-z][\w\-.]{1,40})\s+v(\d+\.\d+(?:\.\d+)*)",
    re.M)
_VERSIONED_ZH_RE = re.compile(r"([\u4e00-\u9fff]{2,8})\s*v(\d+\.\d+(?:\.\d+)*)")

#: **参数名词**：出现这些词说明文本在陈述"某个配置项的值"。
#:
#: 为什么需要它：光看"同单位数字不同"会把「M1 完成 106 条」vs「M3 完成 5 条」
#: 判成冲突。加了这个词表后，只有当**两条记忆都在说同一个参数**（都提到
#: "半衰期"/"端口"/"超时"…）才比较数值——这才是"同一属性的两个候选值"。
#:
#: ⚠️ 词表**只收"可量化且唯一"的配置参数**。真实库实测（2026-11-07）：
#: `预算`/`衰减`/`并发`/`批次`/`缓存`/`配额`/`频率` 这类词在技术笔记里
#: 几乎总指"某个统计口径"而不是"某个配置项"，把它们收进来会让
#: 「预算 8 次」vs「36/5 个片段」这种不同维度的数字被判成参数冲突。
#: 维护原则：**宁缺毋滥**——加词前先问"两条记忆都为这个词给过唯一数值吗"。
_PARAM_NOUNS: tuple[str, ...] = (
    "半衰期", "保鲜期", "端口", "维度", "超时", "阈值", "上限", "下限",
    "保留份数", "间隔", "权重上限", "重试次数",
)


def param_nouns(text: str) -> set[str]:
    """文本中出现的参数名词（用于判断两条记忆是否在说同一配置项）。"""
    return {n for n in _PARAM_NOUNS if n in (text or "")}


def _model_stem(value: str) -> str:
    """模型名的"词干"：剥掉版本片段，用于判断是否同一系列。

    `xiaomi/mimo-v2.5` 与 `xiaomi/mimo-v2.6-flash` → 都是 `xiaomi/mimo`
    （同一系列的两个版本 = 换代）；`z-ai/glm-5.2` 与 `qwen3.7/3.6` → 不同。
    """
    return re.sub(r"[-_.v]?\d+(?:\.\d+)*.*$", "", value).strip("/-._")


#: 中文主体黑名单：这些是**动词/泛名词**不是项目名。实测「AGENTS.md 记录 v1.3.2」
#: 会把"记录"抽成主体——不同主体之间不会互相比较（不会造成误报），但会污染
#: detail 证据，也会让"记录 v1.1" 与 "记录 v2.0" 这种巧合互相比较。
_VER_ZH_STOP = frozenset({
    "记录", "说明", "更新", "完成", "版本", "支持", "使用", "发布", "项目",
    "文档", "结构", "功能", "实现", "设计", "现在", "当前", "升级", "兼容",
})

#: 槽位抽取规则。**比 `search.extract_identifiers` 更细**：后者是为检索设计的
#: 高熵标识符（≥12 字符），而冲突检测要的是"同槽位的两个值"——端口只有 4 位、
#: 版本号 `2.6` 也只有 3 个字符，都会被它漏掉。
_SLOT_PATTERNS: dict[str, re.Pattern] = {
    # 不带主体名的裸版本号**不作为槽位**（见 _VERSIONED_EN_RE 的说明）
    # 端口：要吃掉中间的动词，否则「端口改为 9100」抽不到（实测踩到——
    # 这类表述恰恰是变更句最典型的形态）
    "port": re.compile(
        r"(?:端口|port)\s*(?:改为|改成|换成|为|是|[:=])?\s*(\d{2,5})", re.I),
    "num_unit": re.compile(
        r"(\d+(?:\.\d+)?)\s*(天|日|小时|分钟|秒|ms|条|个|维|%|MB|GB|KB|条/秒)",
        re.I),
    "path": re.compile(r"([A-Za-z]:\\[^\s，。；：、）)]+|/[\w.\-]+(?:/[\w.\-]+)+)"),
    "model": _MODEL_SHAPE_RE,
}

#: 硬冲突槽位：**只认端口**。端口是真正"一服务一值"的槽位。
#:
#: `path` 与数字类（"72.7 秒" vs "89 秒"）实测误报极高——它们在不同语境下
#: 天然不同，不构成矛盾。两者降级为 `detail` 里的证据，供人工判读。
#: `model` 同理不进硬冲突：换模型几乎总是"演进"（`mimo-v2.5` → `mimo-v2.6`
#: 是升级），把它当矛盾会让每条模型变更都淹没在"冲突"里。
_HARD_SLOTS = ("port",)

#: 硬冲突的**唯一值**要求：参与比较的槽位在两侧都必须只出现 1 个值。
#:
#: 2026-11-07 实测教训：真实库 2173 条记忆首扫出 1633 对 conflict，抽样
#: **全是误报**——长文本里罗列多个数字/路径（"3 分钟/11.6 条/4897 条"、
#: 多个目录），两侧集合必然不相交，于是被当成"同槽位不同值"。加这条后，
#: 只有"这条记忆在说**唯一一个**端口，那条说另一个端口"才进队列。
#: 代价：一条记忆提到两个端口时漏报——**宁可漏报不误报**，误报会让整个
#: 功能失去可信度（用户点开三条都是噪音就再也不用了）。
_UNIQUE_MAX = 1

#: 数字槽位的唯一值上限放宽到 2：真实记忆常写成"180 天半衰期 + 90 天保鲜期"
#: （一句话两个同类数字），按 1 会漏掉这类最重要的参数变更。配合"必须共享
#: 参数名词 + 新方含变更词"两个前置条件，误报风险可控。
_NUM_UNIQUE_MAX = 2

#: 默认只扫「记忆类」unit（与评分枚举、stale 报表同口径）。
_MEMORY_WHERE = (
    "(u.role='distilled' OR u.source='memory')"
    # 已归档（manual_value=0）不是活跃结论，不能继续制造“双方都已退场”的
    # 冲突噪音。过期投影本应已被 expire_units 删除，这里不重复假定。
    " AND NOT EXISTS (SELECT 1 FROM unit_values av WHERE av.unit_id=u.id"
    " AND av.manual_value=0)")


def ensure_conflicts_schema(conn: sqlite3.Connection) -> None:
    """建冲突表（幂等）。表放索引库：读写都走引擎连接，与 distill_hashes 同级。"""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS memory_conflicts(
  id INTEGER PRIMARY KEY,
  unit_new  INTEGER NOT NULL,
  unit_old  INTEGER NOT NULL,
  kind      TEXT NOT NULL,
  rule_hit  TEXT NOT NULL,
  similarity REAL,
  status    TEXT NOT NULL DEFAULT 'open',
  detail_json TEXT,
  detected_at INTEGER,
  resolved_at INTEGER,
  resolved_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mc_pair
  ON memory_conflicts(unit_new, unit_old);
CREATE INDEX IF NOT EXISTS idx_mc_status ON memory_conflicts(status);
""")


def slots(text: str) -> dict[str, set[str]]:
    """抽取可比较的槽位值（每个槽位一个值集合，便于"交集为空"判定）。

    ⚠️ **`num_unit` 按单位分桶**（键形如 `num:天` / `num:条`）：不分桶时
    "3 分钟" 与 "4897 条" 会被当成同一槽位的两个值 → 实测在真实库上产生
    1633 对全误报（不同量纲的数字本来就没有可比性）。
    """
    out: dict[str, set[str]] = {}
    if not text:
        return out
    for key, pat in _SLOT_PATTERNS.items():
        for m in pat.finditer(text):
            val = m.group(1).strip().lower()
            if not val:
                continue
            if key == "num_unit":
                unit = (m.group(2) or "").strip().lower()
                out.setdefault(f"num:{unit}", set()).add(val)
            elif key == "model":
                # 只有 name 部分带版本号才算模型（排除仓库名/分支名/参数对）
                name = val.split("/", 1)[-1]
                if _MODEL_VERSION_RE.search(name):
                    out.setdefault("model", set()).add(val)
            else:
                out.setdefault(key, set()).add(val)
    # 带主体的版本号：槽位键带主体名（`ver:mobile_app_autotest`），
    # 只有主体相同才可比——这是精度最高的一类信号。
    for m in _VERSIONED_EN_RE.finditer(text):
        out.setdefault(f"ver:{m.group(1).lower()}", set()).add(m.group(2).lower())
    for m in _VERSIONED_ZH_RE.finditer(text):
        name = m.group(1).lower()
        if name in _VER_ZH_STOP:
            continue                      # 动词/泛名词不是主体
        out.setdefault(f"ver:{name}", set()).add(m.group(2).lower())
    return out


def change_markers_hit(text: str) -> list[str]:
    """返回命中的变更标记词（保序去重）。"""
    low = (text or "").lower()
    hits: list[str] = []
    for m in CHANGE_MARKERS:
        if m.lower() in low and m not in hits:
            hits.append(m)
    return hits


def classify(new_text: str, old_text: str, *,
             similarity: float = 1.0) -> Optional[tuple[str, str, dict]]:
    """判定一对记忆的关系。返回 `(kind, rule_hit, detail)` 或 None。

    kind：`conflict`（同一配置项两个值，硬证据）/ `evolution`（版本/模型演进）。

    ⚠️ **判定纪律：宁可漏报，不误报**（2026-11-07 两轮真实库实测定案）：

    1. **`L1` 变更词不单独触发**。技术记忆几乎每条都在描述变更
       （"2026-10-07 从 X 改为 Y"），把"含变更词"当取代证据，实测一次扫描
       产出 1877 对几乎全是噪音。变更词只作为 `detail` 里的补充证据供人工判读。
    2. **只有"同一配置项的唯一值"才算硬冲突**，且只认 `port`（端口是真正
       一服务一值的槽位）。`path` / 数字类差异在长文本里太常见（"72.7 秒"
       vs "89 秒" 是不同场景的耗时，不是矛盾），实测误报率极高，一并降级
       为 detail 证据。
    3. **必须在高相似度区比对**（默认 ≥0.90）：冲突检测要找的是"几乎同一
       条结论、但关键值不同"，泛语义邻居之间比槽位没有意义。
    4. **文本相同直接不判**（调用方负责跳过）：相似度 1.0 且正文一致是
       重复投影/重复蒸馏，不是冲突。

    版本号/模型不同 → `evolution`：这是"同一主题后来换了"，值得提示但不是矛盾。
    """
    a, b = slots(old_text), slots(new_text)
    detail: dict[str, Any] = {"similarity": round(float(similarity), 4)}
    marks = change_markers_hit(new_text)
    if marks:
        detail["markers"] = marks          # 仅作证据，不单独触发
    if a or b:
        detail["slots_old"] = {k: sorted(v) for k, v in a.items()}
        detail["slots_new"] = {k: sorted(v) for k, v in b.items()}

    # ── 硬冲突：唯一端口的两个不同值 ──────────────────────────────────
    for key in _HARD_SLOTS:
        va, vb = a.get(key), b.get(key)
        if not va or not vb:
            continue
        if len(va) > _UNIQUE_MAX or len(vb) > _UNIQUE_MAX:
            continue
        if not (va & vb):
            return "conflict", f"l2:{key} {sorted(va)} ≠ {sorted(vb)}", detail

    # ── 数字参数变更：**必须共享参数名词**才算（"半衰期 30 天" vs "半衰期
    #    改为 180 天"）。这是知识库最有价值的一类冲突（配置/参数被改），
    #    但只在"两条都在说同一个参数"时才判——否则「M1 完成 106 条」vs
    #    「M3 完成 5 条」也会被算成冲突（实测 76 对全误报就是这么来的）。
    shared_nouns = param_nouns(old_text) & param_nouns(new_text)
    if shared_nouns and marks:
        for key in sorted(set(a) & set(b)):
            if not key.startswith("num:"):
                continue
            va, vb = a[key], b[key]
            if len(va) > _NUM_UNIQUE_MAX or len(vb) > _NUM_UNIQUE_MAX:
                continue
            if not (va & vb):
                detail["param_nouns"] = sorted(shared_nouns)
                return ("conflict",
                        f"l2:{'/'.join(sorted(shared_nouns))} "
                        f"{sorted(va)} ≠ {sorted(vb)}", detail)

    # ── 演进：同一主体的版本换代 ────────────────────────────────────
    # `ver:<主体>` 的键已绑定主体名，直接比较即可（裸版本号不参与）。
    for key in sorted(set(a) & set(b)):
        if not key.startswith("ver:"):
            continue
        va, vb = a[key], b[key]
        if not (va & vb):
            return "evolution", f"l2:{key} {sorted(va)} ≠ {sorted(vb)}", detail
    # `model` 差异只在**同一系列**内算换代（`mimo-v2.5` → `mimo-v2.6`）。
    # 跨系列（`glm-5.2` vs `qwen3.7/3.6`）不判——实测那类多是"推荐哪个模型"
    # 与"某通道用哪个模型"并存，不是换代。
    ma, mb = a.get("model"), b.get("model")
    if ma and mb and not (ma & mb):
        stems_a = {_model_stem(v) for v in ma}
        stems_b = {_model_stem(v) for v in mb}
        same = {x for x in stems_a if x and x in stems_b}
        if same:
            detail["model_old"] = sorted(ma)
            detail["model_new"] = sorted(mb)
            return ("evolution",
                    f"l2:model 同系列换代 {sorted(ma)} → {sorted(mb)}", detail)
    return None


def _knn_pairs(conn: sqlite3.Connection, vec_table: str, unit_id: int,
               k: int = 10) -> list[tuple[int, float]]:
    """用该 unit **库里已有的向量**做 KNN（不加载嵌入模型），返回 [(id, cosine)]。

    cosine 由 L2 距离换算：向量已归一化，d² = 2 - 2s ⇒ s = 1 - d²/2。
    """
    row = conn.execute(f"SELECT embedding FROM {vec_table} WHERE rowid=?",
                       (unit_id,)).fetchone()
    if not row or not row[0]:
        return []
    try:
        hits = conn.execute(
            f"SELECT rowid, distance FROM {vec_table}"
            f" WHERE embedding MATCH ? AND k = ?", (row[0], int(k) + 1)).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[tuple[int, float]] = []
    for rid, dist in hits:
        rid = int(rid)
        if rid == unit_id:
            continue
        # vec0 的 cosine 距离是 1-cos，不是 L2 平方距离；召回侧也按 1-d。
        sim = 1.0 - float(dist)
        out.append((rid, sim))
    return out


def _split_src(src_id: str | None) -> tuple[str, str]:
    """拆 src_id 前缀与内容标识：`dst_<h>` → ("dst", "<h>")。"""
    s = src_id or ""
    if "_" not in s:
        return "", s
    head, _, tail = s.partition("_")
    return head, tail


def _dual_projection(src_a: str | None, src_b: str | None) -> bool:
    """`mcp_<h>` 与 `dst_<h>` 是**同一内容的两份投影**，不是冲突。

    实测（2026-11-07 真实库）：Agent 直写记忆同时落 `mcp_` 与 `dst_` 两个
    unit，近邻检索里必然互相命中、相似度 1.000，且正文含"改为/废弃"等词就
    被判成演进——首扫 75 对全是这种噪音，而且 sim=1.0 让它们排在列表最前，
    用户第一眼看到的全是没有信息量的重复行。
    """
    pa, ha = _split_src(src_a)
    pb, hb = _split_src(src_b)
    if not (pa and pb and ha and ha == hb):
        return False
    return {pa, pb} <= {"mcp", "dst"} and pa != pb


def purge_dual_projections(conn: sqlite3.Connection) -> int:
    """清掉已记录的「双投影误报」（幂等自愈，规则收紧后可重修存量）。"""
    ensure_conflicts_schema(conn)
    rows = conn.execute(
        """SELECT c.id, un.src_id, uo.src_id FROM memory_conflicts c
             LEFT JOIN units un ON un.id=c.unit_new
             LEFT JOIN units uo ON uo.id=c.unit_old""").fetchall()
    dead = [r[0] for r in rows if _dual_projection(r[1], r[2])]
    if dead:
        marks = ",".join("?" * len(dead))
        conn.execute(f"DELETE FROM memory_conflicts WHERE id IN ({marks})", dead)
        conn.commit()
    return len(dead)


def reset(conn: sqlite3.Connection) -> int:
    """清空全部冲突记录（规则调整后重扫用；已处置记录也会清掉）。"""
    ensure_conflicts_schema(conn)
    n = conn.execute("SELECT COUNT(*) FROM memory_conflicts").fetchone()[0]
    conn.execute("DELETE FROM memory_conflicts")
    conn.commit()
    return int(n)


def detect_for_unit(conn: sqlite3.Connection, unit_id: int, *, vec_table: str,
                    k: int = 10, min_similarity: float = 0.90,
                    commit: bool = True) -> list[dict]:
    """对单个 unit 检候选冲突（新 unit 落库后调用）。返回新增的冲突记录。"""
    ensure_conflicts_schema(conn)
    from agentmemhub.rag.memstore import ensure_memstore_schema
    ensure_memstore_schema(conn)
    _mv = conn.execute("SELECT manual_value FROM unit_values WHERE unit_id=?",
                       (unit_id,)).fetchone()
    if _mv is not None and _mv[0] == 0:
        return []
    me = conn.execute(
        f"SELECT id, text, time, role, source, src_id FROM units WHERE id=?",
        (unit_id,)).fetchone()
    if me is None or not me[1]:
        return []
    my_text, my_time, my_src = me[1], int(me[2] or 0), me[5]
    found: list[dict] = []
    for rid, sim in _knn_pairs(conn, vec_table, unit_id, k):
        if sim < min_similarity:
            continue
        other = conn.execute(
            "SELECT id, text, time, role, source, src_id FROM units WHERE id=?",
            (rid,)).fetchone()
        if other is None or not other[1]:
            continue
        _ov = conn.execute("SELECT manual_value FROM unit_values WHERE unit_id=?",
                           (rid,)).fetchone()
        if _ov is not None and _ov[0] == 0:
            continue
        if not (other[3] == "distilled" or other[4] == "memory"):
            continue                      # 只跟记忆类比（消息层不是"结论"）
        if _dual_projection(my_src, other[5]):
            continue                      # 同内容双投影：不是冲突
        if (my_text or "").strip() == (other[1] or "").strip():
            continue                      # 正文完全一致：重复而非冲突
        o_time = int(other[2] or 0)
        # 方向：时间新的作为 unit_new；同时间按 id 大者为新
        if (o_time, rid) > (my_time, unit_id):
            new_id, new_text, old_id, old_text = rid, other[1], unit_id, my_text
        else:
            new_id, new_text, old_id, old_text = unit_id, my_text, rid, other[1]
        verdict = classify(new_text, old_text, similarity=sim)
        if verdict is None:
            continue
        kind, rule_hit, detail = verdict
        found.append(_insert_conflict(conn, unit_new=new_id, unit_old=old_id,
                                      kind=kind, rule_hit=rule_hit,
                                      similarity=sim, detail=detail))
    if commit and found:
        conn.commit()
    return [f for f in found if f.get("created")]


def _insert_conflict(conn: sqlite3.Connection, *, unit_new: int, unit_old: int,
                     kind: str, rule_hit: str, similarity: float,
                     detail: dict) -> dict:
    """写入一条冲突（pair 唯一：已存在则不重复插，返回 created=False）。"""
    now = int(time.time())
    cur = conn.execute(
        "INSERT OR IGNORE INTO memory_conflicts(unit_new, unit_old, kind,"
        " rule_hit, similarity, status, detail_json, detected_at)"
        " VALUES(?,?,?,?,?,'open',?,?)",
        (unit_new, unit_old, kind, rule_hit, float(similarity),
         json.dumps(detail, ensure_ascii=False), now))
    created = bool(cur.rowcount)
    rid = cur.lastrowid if created else None
    if created:
        # 冲突检测是"系统自己做的判断"，必须留痕：事后要能回答
        # "这条冲突哪来的、按哪条规则判的、相似度多少"（docs/logging.md）。
        try:
            from agentmemhub.logs import audit_memory
            audit_memory({"event": "conflict_detected", "unit_new": unit_new,
                          "unit_old": unit_old, "kind": kind,
                          "rule_hit": rule_hit,
                          "similarity": round(float(similarity), 4),
                          "conflict_id": rid})
        except Exception:                       # noqa: BLE001 —— 审计不阻断检测
            pass
    return {"id": rid, "unit_new": unit_new, "unit_old": unit_old,
            "kind": kind, "rule_hit": rule_hit, "similarity": similarity,
            "created": created}


def scan(conn: sqlite3.Connection, *, vec_table: str, k: int = 10,
         min_similarity: float = 0.90, limit: int = 0,
         progress: Optional[Callable[[int, int], None]] = None) -> dict:
    """存量扫描：遍历记忆类 unit，逐条 KNN 找疑似冲突对。

    成本：每条一次 ANN 查询（毫秒级），2 万条约分钟级——纯 SQL，不加载模型。
    扫描前先做两件自愈：清掉双投影误报、跳过同 hash 投影对（见 `_dual_projection`）。
    """
    ensure_conflicts_schema(conn)
    from agentmemhub.rag.memstore import ensure_memstore_schema
    ensure_memstore_schema(conn)
    purged = purge_dual_projections(conn)
    rows = conn.execute(
        f"SELECT u.id FROM units u WHERE {_MEMORY_WHERE} AND u.text IS NOT NULL"
        " ORDER BY u.id").fetchall()
    ids = [int(r[0]) for r in rows]
    if limit:
        ids = ids[:limit]
    total = len(ids)
    stats = {"scanned": 0, "pairs": 0, "conflict": 0, "evolution": 0,
             "errors": 0, "purged_dual": purged}
    for i, uid in enumerate(ids, 1):
        try:
            found = detect_for_unit(conn, uid, vec_table=vec_table, k=k,
                                    min_similarity=min_similarity, commit=False)
        except Exception:                 # noqa: BLE001 —— 单条失败不中断全扫
            stats["errors"] += 1
            found = []
        stats["scanned"] += 1
        stats["pairs"] += len(found)
        for f in found:
            stats[f["kind"]] = stats.get(f["kind"], 0) + 1
        if progress is not None and (i % 200 == 0 or i == total):
            try:
                progress(i, total)
            except Exception:
                pass
        # 分批提交（2026-12-08）：整趟只 commit 一次会**分钟级持有 SQLite 写锁**，
        # 期间其他进程（MCP memory_save、面板长任务）在 busy_timeout(15s) 后
        # 直接写失败 —— 用户看到的是"记忆写入失败"，与扫描毫无可见关联。
        if i % 200 == 0:
            conn.commit()
    conn.commit()
    return stats


_COLS = ("c.id, c.unit_new, c.unit_old, c.kind, c.rule_hit, c.similarity,"
         " c.status, c.detail_json, c.detected_at, c.resolved_at, c.resolved_by")


def list_conflicts(conn: sqlite3.Connection, *, status: str = "open",
                   limit: int = 50) -> list[dict]:
    """列出冲突（带两侧正文摘要，面板/CLI 一眼可判）。"""
    ensure_conflicts_schema(conn)
    where, args = ("WHERE c.status=?", [status]) if status else ("", [])
    cur = conn.execute(
        f"""SELECT {_COLS},
                   un.src_id AS new_src, substr(un.text,1,200) AS new_text,
                   un.time AS new_time, uo.src_id AS old_src,
                   substr(uo.text,1,200) AS old_text, uo.time AS old_time
              FROM memory_conflicts c
              LEFT JOIN units un ON un.id=c.unit_new
              LEFT JOIN units uo ON uo.id=c.unit_old
              {where}
             ORDER BY c.similarity DESC, c.id DESC
             LIMIT ?""", args + [max(1, int(limit))])
    # 不依赖调用方的 row_factory（索引库连接由引擎维护，改它会有副作用）
    cols = [d[0] for d in cur.description]
    out: list[dict] = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        try:
            d["detail"] = json.loads(d.pop("detail_json") or "{}")
        except Exception:
            d["detail"] = {}
            d.pop("detail_json", None)
        out.append(d)
    return out


def archive_unit(conn: sqlite3.Connection, unit_id: int, *, ts: int) -> dict:
    """把一条记忆**完整退场**：召回层 + wiki 编译层同时排除。

    两层各用各的闸（2026-11-07 修）：
    - `unit_values.manual_value = 0` → `apply_value_boost` 的 `v<=0` 硬剔除
      （召回不再返回它，清除加权即恢复）；
    - `distilled_memories.wiki_ignore_at = ts` → 编译输入排除
      （下次受影响页面重编时不再包含它）。

    **为什么必须双写**：只写 manual_value 时，召回层看不见它了，但
    `wiki_compile.load_memories()` 的输入只看 `status`，它照样被写进页面
    ——"归档了但 wiki 还在教旧结论"。而 align 基线（`build_inputs`）早就
    按 `wiki_ignore_at` 过滤，双写后 align 会把它判成 removed →
    下次增量更新自动重编受影响页面，无需手动 full-run。

    ⚠️ **还要连同双投影一起归档**（2026-11-07 实测踩到）：同一内容在 units
    里可能有两行——`dst_<h>`（蒸馏投影）与 `mcp_<h>`（Agent 直写落账），
    共享同一个 content_hash。只锁其中一行时，**另一行仍会被正常召回**
    （实测：归档 dst_ 后查"关键架构缺口修复"，mcp_ 那条照样排在结果第一）。

    返回 `{"distilled_tagged": bool, "archived_units": [id...]}`。
    """
    from agentmemhub.rag.memstore import set_manual_value

    cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
    if "memory_hash" not in cols:
        from agentmemhub.memory_identity import ensure_memory_identity_schema
        ensure_memory_identity_schema(conn)       # 仅直接调用时兜底；事务内须由调用方提前迁移
    row = conn.execute("SELECT src_id, memory_hash FROM units WHERE id=?",
                       (unit_id,)).fetchone()
    src = (row[0] if row else "") or ""
    mem_hash = (row[1] if row else "") or ""
    prefix, _, old_hash = src.partition("_")
    h = mem_hash or (old_hash if prefix in ("dst", "mcp") else "")
    targets = [unit_id]
    if h:
        # 双投影：另一侧那一行也必须一起退场，否则等于没归档。
        # **用 fetchall 而不是 fetchone**（2026-12-08 修）：`src_id` 上只有普通
        # 索引、没有唯一约束，历史上 `memory_save` 幂等键含时间戳时同一内容会
        # 落多行；`fetchone()` 只锁到其中一行，其余照样被召回。
        for r in conn.execute("SELECT id FROM units WHERE memory_hash=?",
                              (h,)).fetchall():
            if r[0] not in targets:
                targets.append(r[0])
    for uid in targets:
        # `commit=False`：召回层这一半**先不提交**，由调用方与 wiki 层一起提交。
        # 否则中途失败会留下"召回已退、wiki 没退"的半状态（§11.5 那个坑）。
        # `ensure=False`：调用方已迁移过 schema；这里的 DDL 会隐式提交、
        # 冲掉调用方的 SAVEPOINT。
        set_manual_value(conn, uid, 0.0, commit=False, ensure=False)

    tagged = False
    if h:
        # **表不存在**是合法的最小库（比如只有 units 的测试库/空库）——
        # 没有蒸馏行可退，跳过即可；但**表在、列缺**是配置/迁移没跑完，
        # 必须报错：那样归档只会退一半（召回退了、wiki 没退）。
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='distilled_memories'").fetchone()
        if has_tbl:
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(distilled_memories)")}
            if "wiki_ignore_at" not in cols:
                raise RuntimeError(
                    "distilled_memories 缺 wiki_ignore_at 列，无法完成双层归档；"
                    "先跑一次 distill（ensure_distill_schema 会补列）再归档")
            cur = conn.execute(
                "UPDATE distilled_memories SET wiki_ignore_at=?"
                " WHERE content_hash=? AND wiki_ignore_at IS NULL", (ts, h))
            tagged = bool(cur.rowcount)
    return {"distilled_tagged": tagged, "archived_units": targets}


def memory_unit_id(conn: sqlite3.Connection, mem_id: int) -> Optional[int]:
    """`distilled_memories.id` → `units.id` 入口（`dst_` 优先、`mcp_` 回落）。

    两套投影共享同一个 `content_hash`，而 `archive_unit()` 会按 hash 把两侧
    一起退场，所以这里只要找到**任意一行**当入口就够了。
    找不到（记忆没投影 / id 不存在）返回 `None`，由调用方决定是报错还是跳过。
    """
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
        if "memory_hash" in cols:
            row = conn.execute(
                "SELECT u.id FROM units u JOIN distilled_memories m"
                "  ON u.memory_hash = m.content_hash"
                " WHERE m.id=? ORDER BY u.id LIMIT 1", (int(mem_id),)).fetchone()
            if row:
                return int(row[0])
        row = conn.execute(
            "SELECT u.id FROM units u JOIN distilled_memories m"
            "  ON u.src_id IN ('dst_' || m.content_hash,"
            "                  'mcp_' || m.content_hash)"
            " WHERE m.id=? ORDER BY u.id LIMIT 1", (int(mem_id),)).fetchone()
    except (sqlite3.OperationalError, ValueError):
        return None
    return int(row[0]) if row else None


def declare_supersede(conn: sqlite3.Connection, *, unit_new: int,
                      unit_old: int, reason: str = "",
                      by: str = "mcp") -> dict:
    """**Agent 主动声明**「新记忆取代旧记忆」：直接落到 `superseded` 并归档旧方。

    与 `scan()` 的区别：那条路是**系统**用规则 + 向量去猜，猜完等人工处置；
    这条路是 **Agent 自己说**的——它刚写下新结论，明确知道旧的那条过时了。
    所以不需要人工介入，但仍要**留痕且复用同一张表**：面板的生命周期视图、
    `conflicts stats`、wiki 标注解析看的都是 `memory_conflicts`。

    防护与人工处置**完全一致**（内部复用 `resolve()` 的 `superseded` 分支）：
    旧方若已被手动加权（用户意志），拒绝归档，冲突留在 `open` 等人工处理。

    返回 `resolve()` 的结果，另加 `conflict_id`。
    """
    from agentmemhub.rag.memstore import ensure_memstore_schema

    ensure_conflicts_schema(conn)
    unit_new, unit_old = int(unit_new), int(unit_old)
    if unit_new == unit_old:
        raise ValueError("不能自己取代自己")
    rows = conn.execute("SELECT id, src_id FROM units WHERE id IN (?,?)",
                        (unit_new, unit_old)).fetchall()
    src_by_id = {int(r[0]): (r[1] or "") for r in rows}
    if len(src_by_id) < 2:
        raise ValueError("取代关系里的单位不存在")
    h_new = src_by_id[unit_new].partition("_")[2]
    h_old = src_by_id[unit_old].partition("_")[2]
    if h_new and h_new == h_old:
        # 同一内容的 dst_/mcp_ 两行是**双投影**，不是两条不同的记忆
        raise ValueError("两条是同一内容的双投影，不构成取代关系")
    ensure_memstore_schema(conn)          # 归档要写 unit_values
    info = _insert_conflict(conn, unit_new=unit_new, unit_old=unit_old,
                            kind="agent_declared", rule_hit="supersedes",
                            similarity=0.0,
                            detail={"reason": reason[:200], "by": by})
    cid = info["id"]
    if cid is None:                       # 同一对已有记录：按它的状态决定
        row = conn.execute(
            "SELECT id, status FROM memory_conflicts"
            " WHERE unit_new=? AND unit_old=?", (unit_new, unit_old)).fetchone()
        if row is None:                   # 理论上不可能；宁可报错也不静默
            raise RuntimeError("取代关系写入失败（冲突行缺失）")
        cid, status = int(row[0]), row[1]
        if status != "open":
            return {"conflict_id": cid, "id": cid, "status": status,
                    "changed": False, "note": "这对记忆已处置过"}
    out = resolve(conn, cid, "superseded",
                  reason=reason or "agent declared", by=by)
    out["conflict_id"] = cid
    return out


def resolve(conn: sqlite3.Connection, conflict_id: int, action: str, *,
            reason: str = "", by: str = "cli") -> dict:
    """处置一条冲突。

    - `superseded`：**归档旧方**——召回层（`manual_value=0`）与 wiki 编译层
      （`wiki_ignore_at`）**双写**，两层同时退场、均可逆。
      旧方若已有其他手动加权，拒绝自动覆盖并要求人工处理（用户意志优先）。
    - `kept_both`：两者都保留（标记已确认，不再报告）。
    - `dismissed`：误报（记原因，同对不再重复报告）。
    """
    from agentmemhub.rag.memstore import ensure_memstore_schema

    ensure_conflicts_schema(conn)
    ensure_memstore_schema(conn)      # 空库首次处置时 unit_values 可能还不存在
    row = conn.execute(
        "SELECT id, unit_new, unit_old, status FROM memory_conflicts WHERE id=?",
        (conflict_id,)).fetchone()
    if row is None:
        raise KeyError(f"冲突不存在: {conflict_id}")
    _id, unit_new, unit_old, status = row
    if status != "open":
        return {"id": conflict_id, "status": status, "changed": False,
                "note": "该冲突已处置过"}
    if action not in ("superseded", "kept_both", "dismissed"):
        raise ValueError(f"非法 action: {action!r}")

    now = int(time.time())
    tagged = False
    archived_units: list[int] = []
    if action == "superseded":
        old_manual = conn.execute(
            "SELECT manual_value FROM unit_values WHERE unit_id=?",
            (unit_old,)).fetchone()
        if old_manual and old_manual[0] not in (None, 0, 0.0):
            return {"id": conflict_id, "status": "open", "changed": False,
                    "note": f"旧方 #{unit_old} 已手动加权为 {old_manual[0]}，"
                            "归档会覆盖用户意志；请先清除加权或改选 kept_both"}
        arch = archive_unit(conn, unit_old, ts=now)
        tagged = arch["distilled_tagged"]
        archived_units = arch["archived_units"]
    conn.execute(
        "UPDATE memory_conflicts SET status=?, resolved_at=?, resolved_by=?,"
        " rule_hit=rule_hit||? WHERE id=?",
        (action, now, by, (f" | resolved:{action}" + (f" ({reason})" if reason else "")),
         conflict_id))
    conn.commit()
    return {"id": conflict_id, "status": action, "changed": True,
            "unit_new": unit_new, "unit_old": unit_old,
            "old_archived": action == "superseded",
            "distilled_tagged": tagged,
            "archived_units": archived_units}


def stats(conn: sqlite3.Connection) -> dict:
    """冲突总量与分状态统计（面板/CLI 概览）。"""
    ensure_conflicts_schema(conn)
    rows = conn.execute(
        "SELECT status, COUNT(*) FROM memory_conflicts GROUP BY status").fetchall()
    by_status = {r[0]: int(r[1]) for r in rows}
    return {"total": sum(by_status.values()), "by_status": by_status}


# ══════════════════════════════════════════════════════════════════════
# wiki 路径：解析 L2 页面里已有的矛盾/取代标注（语义级判断的沉淀）
# ══════════════════════════════════════════════════════════════════════

#: 只认**引用块行首**的标注。真实产物实测的两种形态：
#:   `> ⚠️ 矛盾：发布记录称 tag v2.0.0 与 main 一致于 6b657c6 [m4350][m4351]，而…`
#:   `> ⚠️ 取代关系：早期跨库合并用 Python 双连接 [m4363]；…改为 SQL 内 ATTACH [m4370]。`
#:
#: 为什么必须锚定行首的 `>`：`index.md` 与页面摘要里"矛盾"是**叙述用词**
#: （"内部数据矛盾"、"与核心规则自相矛盾"），全文匹配会把它们全算成标注
#: （实测 179 个含"矛盾"的页面里，真正的标注远少于此）。
#:
#: ⚠️ 空白必须用 `[ \t]*` 而不是 `\s*`：`\s` 包含换行，会让 `\s*[：:]` 跨过
#: 行尾、把**下一行**的引用块内容当成这条标注的正文（实测踩到——标注正文
#: 里混进了 `> - 事实：…` 这种续行，导致编号归属全错）。
_WIKI_ANNOT_RE = re.compile(
    r"^[ \t]*>[ \t]*⚠️[ \t]*(矛盾|取代关系)[ \t]*[：:][ \t]*(.+?)[ \t]*$", re.M)

#: 记忆引用编号（正文里的 `[m123]`）。
_MREF_RE = re.compile(r"\[m(\d+)\]")

#: 澄清性表述：LLM 常写"二者并非矛盾，而是条件不同"/"两者实为一致，后者更具体"
#: ——那是**解释**不是冲突，直接跳过（实测这类占标注的一小部分但很显眼）。
_CLARIFY_MARKERS: tuple[str, ...] = (
    "并非矛盾", "不是矛盾", "并非对立", "并不矛盾", "并非冲突",
    "不是冲突", "并不冲突", "并不对立", "二者并非", "两者并非",
    "并非取代", "不是取代",
    "实为一致", "本质一致", "实为同一", "是同一事件", "同一事件",
    "两者一致", "二者一致", "是一致的", "相一致的",
)


def parse_wiki_annotations(l2_dir: Path | str) -> list[dict]:
    """解析 L2 页面正文里的矛盾/取代标注（**纯文本解析，不碰库**）。

    跳过 `index.md`（目录索引，不是知识页）。返回：
    `[{page, kind, kind_raw, text, refs: [int...], clarified: bool}]`

    `kind`：`conflict`（矛盾）/ `evolution`（取代关系）。
    `clarified=True` 表示这条是"并非矛盾，而是…"的澄清，调用方应跳过。
    """
    root = Path(l2_dir)
    out: list[dict] = []
    if not root.exists():
        return out
    for md in sorted(root.rglob("*.md")):
        if md.name == "index.md":
            continue
        try:
            text = md.read_text(encoding="utf-8")
        except Exception:
            continue
        for m in _WIKI_ANNOT_RE.finditer(text):
            raw_kind, body = m.group(1), m.group(2).strip()
            if not body:
                continue
            refs = [int(x) for x in _MREF_RE.findall(body)]
            clarified = any(k in body for k in _CLARIFY_MARKERS)
            out.append({
                "page": str(md.relative_to(root)).replace("\\", "/"),
                "kind": "evolution" if "取代" in raw_kind else "conflict",
                "kind_raw": raw_kind,
                "text": body[:500],
                "refs": refs,
                "clarified": clarified,
            })
    return out


def _mem_units(conn: sqlite3.Connection, mem_ids: list[int]) -> dict[int, dict]:
    """`m<id>` → {unit_id, time} 映射（经 distilled_memories.content_hash）。"""
    if not mem_ids:
        return {}
    marks = ",".join("?" * len(mem_ids))
    try:
        rows = conn.execute(
            f"SELECT m.id, m.content_hash, m.created_at, u.id, u.time"
            f"  FROM distilled_memories m"
            f"  LEFT JOIN units u ON u.src_id = 'dst_' || m.content_hash"
            f" WHERE m.id IN ({marks})", mem_ids).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[int, dict] = {}
    for mid, _h, created, uid, utime in rows:
        out[int(mid)] = {"unit_id": int(uid) if uid else None,
                         "time": int(utime or created or 0)}
    return out


def ingest_wiki_annotations(conn: sqlite3.Connection,
                            l2_dir: Path | str) -> dict:
    """把 L2 标注落进 `memory_conflicts`（**语义级判断的沉淀**）。

    方向判定：一条标注涉及多个 `[mN]` 时，按记忆的**时间戳**排序——早的作
    `unit_old`、晚的作 `unit_new`（L2 正文只表达"这两条冲突/后者取代前者"，
    不保证顺序，用时间判定比猜措辞可靠）。

    返回统计：`{pages_scanned, annotations, clarified, mapped, unresolved,
    inserted, skipped}`——`unresolved` 是"标注里找不到可用记忆对"的条数，
    用来量化**解析率**。
    """
    ensure_conflicts_schema(conn)
    anns = parse_wiki_annotations(l2_dir)
    stats_out = {"annotations": len(anns), "clarified": 0, "mapped": 0,
                 "unresolved": 0, "ambiguous": 0, "inserted": 0,
                 "skipped": 0, "fetched_unmapped": 0}
    for a in anns:
        if a["clarified"]:
            stats_out["clarified"] += 1
            continue
        uniq = sorted(set(a["refs"]))
        if len(uniq) < 2:
            # 只引了 0/1 条**不同**编号：无法确定"谁取代谁"
            # （`[m4501][m4501]` 这种同一条重复两次也算一条，实测出现过）
            stats_out["unresolved"] += 1
            continue
        if len(uniq) > 2:
            # 3 条以上编号：LLM 常按"甲方证据 [a][b] vs 乙方证据 [c]"来写，
            # 只取最早/最晚是**武断的**——实测会把同侧的两条证据判成对立
            # （"模型选择倾向" vs "默认模型配置" 这种不冲突的对被凑成一对）。
            # 这类留给人工/LLM 复核，不自动落表。
            stats_out["ambiguous"] += 1
            continue
        mapping = _mem_units(conn, uniq)
        usable = [(mid, info) for mid, info in mapping.items()
                  if info["unit_id"] is not None]
        if len(usable) < 2:
            stats_out["fetched_unmapped"] += 1
            stats_out["unresolved"] += 1
            continue
        stats_out["mapped"] += 1
        usable.sort(key=lambda x: (x[1]["time"], x[0]))
        old_mid, old_info = usable[0]
        new_mid, new_info = usable[-1]
        detail = {"page": a["page"], "kind_raw": a["kind_raw"],
                  "text": a["text"], "refs": a["refs"],
                  "mem_old": old_mid, "mem_new": new_mid}
        rec = _insert_conflict(
            conn, unit_new=new_info["unit_id"], unit_old=old_info["unit_id"],
            kind=a["kind"], rule_hit=f"wiki:{a['page']}",
            similarity=0.0, detail=detail)
        if rec["created"]:
            stats_out["inserted"] += 1
        else:
            stats_out["skipped"] += 1
    conn.commit()
    return stats_out
