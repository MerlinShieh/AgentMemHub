# -*- coding: utf-8 -*-
"""wiki 编译清单（manifest）：wiki 与 RAG 库对齐的锚点。

背景
====
wiki 是一次性离线编译的产物，而 RAG 库是活的：蒸馏继续写入、内容被修复截断、
会话被删除、投影被重算。此前 wiki 只知道自己"何时编译"（页面里的 `compiled_at`），
不知道自己"**基于哪些记忆的哪些版本**"建成 —— 于是库发生了什么变更，wiki 完全
无感知（实测：编译后真实库发生了 3 类变更、688 条内容改写、163 条输入恢复，
wiki 全部不知道，其中 163 条有效记忆至今没进 wiki）。

manifest 解决的就是这个：每次编译收尾写一份**输入快照**
（记忆 id → content_hash + 会话归属）。之后任何时刻做一次 diff 就能精确回答：

  · added    —— 库里新出现的输入记忆（该进 wiki 而没进的）
  · removed  —— 编译时是输入、现在不是了（被删除，或转成 merged/duplicate）
  · changed  —— 两边都有但 content_hash 不同（内容被改写）
  · 脏会话/脏主题 —— 上述变更落到了哪些会话（L1）/ 哪些主题域（L2）

设计取舍
========
· 口径统一为"全库 `status IN ('new','similar')`"—— L1 的选择口径本来如此；
  L2 的输入经 L1 页面传递，潜在可用集合也是同一批，因此两级 manifest 结构一致，
  diff 逻辑只写一份。
· 指纹现算 md5(content)，不用库里的 content_hash 字段 —— 表里没有 updated_at，
  而 content_hash 只在蒸馏写入时生成，此后绕过蒸馏链路的直接改库（实测：
  overlong 截断修复 UPDATE 了 688 条 content，hash 未重算）会让它失真漏报；
  自算指纹才保证"内容一变就能检测到"。
· diff 的 removed 再细分为 missing（真被删了）与 reclassified（状态迁移）——
  两者的处理方式不同：前者要把死引用从 wiki 里清掉，后者等着重编译时自然更新。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

#: 各阶段 manifest 的固定文件名（放在对应产出目录下）
MANIFEST_L1 = "manifest_l1.json"
MANIFEST_L2 = "manifest_l2.json"

VERSION = 1

#: align 报告里 id 列表的截断上限 —— 全量清单看 align_report，接口别吐几千条
_LIST_CAP = 200


def manifest_path(out_dir: Path | str, stage: str) -> Path:
    """某产出目录下某阶段的 manifest 路径。"""
    return Path(out_dir) / ("manifest_%s.json" % stage)


def _fingerprint(content: str | None) -> str:
    """内容指纹：现算 md5，**不用**库里的 content_hash 字段。

    content_hash 只在蒸馏写入时生成；此后任何绕过蒸馏链路的直接改库
    （实测：overlong 截断修复 UPDATE 了 688 条 content，hash 未重算）都会让
    它与真实内容脱钩 —— 拿它做变更检测会漏报。自算指纹才反映"内容现在是什么"。
    """
    return hashlib.md5((content or "").encode("utf-8")).hexdigest()


def snapshot_inputs(conn: sqlite3.Connection) -> tuple[dict[int, str], dict[str, list[int]]]:
    """一次查询拿到 编译输入快照 + 会话归属映射（只读口径，与两个脚本一致）。

    返回：
      inputs   : {mid: 内容指纹}       —— 全库 new/similar 的内容指纹
      sessions : {"source/cid": [mid, ...]}  —— 按会话分组（与 LLM 看到的顺序一致）

    **已标记 `wiki_ignore_at` 的记忆被排除**（软删除 = "不进 wiki"）：它们仍然
    存在、仍然可召回，只是不参与编译，所以也不会出现在 align 的待更新列表里。
    **已显式过期的（`expires_at` 已到）同理排除**（2026-12-13，TTL）——
    与 `scripts.wiki_compile._wiki_ignore_clause` **必须同一个口径**：两处不一致
    的话 align 会把「被编译侧忽略的记忆」判成待更新，或反过来漏报（软删那次事故
    就是编译侧没读这两道条件）。

    列的存在性**每次现查**（一次 PRAGMA，毫秒级）：迁移在写入侧
    （`distill.ensure_distill_schema`）保证，而本函数只读、可能先于迁移运行 ——
    列不存在说明从没人标记过，此时不过滤即为正确语义。刻意不缓存，避免
    "迁移已跑但缓存还记着没有该列"。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(distilled_memories)")}
    ignore = " AND wiki_ignore_at IS NULL" if "wiki_ignore_at" in cols else ""
    if "expires_at" in cols:
        ignore += (" AND (expires_at IS NULL OR expires_at = 0"
                   " OR expires_at > CAST(strftime('%s','now') AS INTEGER))")
    inputs: dict[int, str] = {}
    sessions: dict[str, list[int]] = {}
    for mid, content, src, cid in conn.execute(
            "SELECT id, content, source, conversation_id"
            " FROM distilled_memories WHERE status IN ('new','similar')" + ignore
            + " ORDER BY source, conversation_id, created_at, id"):
        inputs[mid] = _fingerprint(content)
        sessions.setdefault("%s/%s" % (src, cid), []).append(mid)
    return inputs, sessions


def build_manifest(stage: str, db_path: Path | str,
                   extra: dict[str, Any] | None = None,
                   *, drop_sessions: set[tuple[str, str]] | None = None,
                   drop_ids: set[int] | None = None) -> dict[str, Any]:
    """对某索引库做输入快照，生成 manifest 结构（不落盘）。

    剔除参数都是同一个原则：manifest 的语义是「**实际编译成了什么**」，而不是
    「库里现在有什么」。若把没编成的也写进去，下一次 align 会认为它已经编译过，
    这批脏数据就被**永久掩盖**（2026-09-21 线上实测：一次分组调用超时导致该会话
    此后再也不重编，而 align 一直报"库未变化"）。剔除后它下次仍显示为 added ——
    这是重试的唯一线索。

      · `drop_sessions`：**会话级**失败（`(source, conversation_id)`）的输入
      · `drop_ids`：**组级**失败 —— L1 是"会话 → 多个组 → 多个页"，逐组编译是
        fail-open 的（单组失败不影响其它组），所以会话整体算"成功"，但失败那几组
        的记忆其实没进任何页面。它们必须照样剔除，否则同样是静默丢失。
    """
    p = Path(db_path)
    conn = sqlite3.connect("file:%s?mode=ro" % p.as_posix(), uri=True)
    try:
        inputs, sessions = snapshot_inputs(conn)
    finally:
        conn.close()
    if drop_sessions:
        for s, c in drop_sessions:
            for mid in sessions.pop("%s/%s" % (s, c), None) or []:
                inputs.pop(mid, None)
    if drop_ids:
        for mid in drop_ids:
            inputs.pop(mid, None)
        drop = set(drop_ids)
        for key, mids in list(sessions.items()):
            kept = [m for m in mids if m not in drop]
            if kept:
                sessions[key] = kept
            else:
                sessions.pop(key, None)
    m: dict[str, Any] = {
        "version": VERSION,
        "stage": stage,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "src_db": str(p),
        "n_inputs": len(inputs),
        # json 的 key 必须是字符串，id 转成 str 存
        "inputs": {str(k): v for k, v in inputs.items()},
        "sessions": sessions,
    }
    if extra:
        m.update(extra)
    return m


def snapshot_state(db_path: Path | str) -> tuple[dict[int, str], dict[str, list[int]]]:
    """拿一份启动时的输入状态（供增量晋升；不把它当“最终库状态”）。"""
    conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).as_posix(), uri=True)
    try:
        return snapshot_inputs(conn)
    finally:
        conn.close()


def advance_manifest(base: dict[str, Any] | None, stage: str, *,
                     before_inputs: dict[int, str],
                     before_sessions: dict[str, list[int]],
                     scope_sessions: set[str] | None = None,
                     drop_ids: set[int] | None = None,
                     extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """旧基线 + 本轮成功范围；绝不拿“收尾时的全库”盖住没编的东西。

    ``before_*`` 是启动时拿到的一份一致输入状态。仅把 ``scope_sessions``
    中这份状态里的输入晋升进基线：编译期间新写/改写的实时库内容不在其中，
    下一轮 align 仍会看到 added/changed。未成功或未运行的会话保留旧条目，
    其差异也继续可见。``scope_sessions=None`` 表示本轮覆盖全部会话。
    """
    base = base or {}
    old_inputs: dict[int, str] = {}
    for k, v in (base.get("inputs") or {}).items():
        try:
            old_inputs[int(k)] = v
        except (TypeError, ValueError):
            continue
    old_sessions: dict[str, list[int]] = {
        str(k): [int(x) for x in (v or [])]
        for k, v in (base.get("sessions") or {}).items()}
    drop = set(drop_ids or ())
    scope = (set(before_sessions) | set(old_sessions)
             if scope_sessions is None else set(scope_sessions))
    # 同一个 mid 可能刚把 conversation_id 改到新会话（迁移脚本原位改库）。
    # 若 scope 只含新会话，旧会话的陈旧条目也必须一起纳入清理，否则最终
    # manifest 会把同一条记忆记在两个 session 下。
    scoped_mids = {mid for ss in scope
                   for mid in (before_sessions.get(ss) or [])}
    scope |= {ss for ss, mids in old_sessions.items()
              if any(mid in scoped_mids for mid in mids)}
    inputs = dict(old_inputs)
    sessions = {k: list(v) for k, v in old_sessions.items()}
    for sess in scope:
        before_ids = [int(x) for x in (before_sessions.get(sess) or [])]
        # 进入本轮 scope 的旧条目全部先撤；失败项不重新加入（见 keep）。
        for mid in list(sessions.get(sess) or []):
            inputs.pop(mid, None)
            if mid in drop:
                sessions[sess].remove(mid)
                if not sessions[sess]:
                    sessions.pop(sess, None)
        keep = [mid for mid in before_ids if mid not in drop]
        for mid in keep:
            if mid in before_inputs:
                inputs[mid] = before_inputs[mid]
        if keep:
            sessions[sess] = keep
        else:
            sessions.pop(sess, None)
    for mid in drop:
        inputs.pop(mid, None)
    # 收尾以最终 sessions 为准重建本 scope 的 inputs：同一个 mid 从旧会话
    # 迁到新会话且两个会话都在本轮 scope 时，上面的逐会话 pop/add 受 set
    # 迭代顺序影响（可能先写新值、后 pop 旧会话把它删掉）。先把 scope 内
    # 已不存在的旧输入清掉，再按最终会话补回 before 值，结果与顺序无关。
    scope_old_mids: set[int] = set()
    for sess in scope:
        scope_old_mids.update(old_sessions.get(sess) or [])
    active_mids = {mid for mids in sessions.values() for mid in mids}
    for mid in scope_old_mids - active_mids:
        inputs.pop(mid, None)
    for sess in scope:
        for mid in sessions.get(sess) or []:
            if mid in drop:
                continue
            if mid in before_inputs:
                inputs[mid] = before_inputs[mid]
    m: dict[str, Any] = {
        "version": VERSION,
        "stage": stage,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "n_inputs": len(inputs),
        "inputs": {str(k): v for k, v in inputs.items()},
        "sessions": sessions,
    }
    if extra:
        m.update(extra)
    return m


def write_manifest(path: Path | str, manifest: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def load_manifest(path: Path | str) -> dict[str, Any] | None:
    """读 manifest；不存在或损坏返回 None（对齐审计要能区分'没有'与'坏'）。"""
    p = Path(path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# diff：manifest（编译时） ↔ 索引库（现在）
# ---------------------------------------------------------------------------

def diff_manifest(manifest: dict[str, Any], db_path: Path | str) -> dict[str, Any]:
    """对比 manifest 与当前库，产出结构化变更集 + 脏会话映射。

    返回（id 列表已截断到 `_LIST_CAP`，总数看 *total 字段）：
      added / changed / removed           : 变更记忆 id
      removed_missing / removed_reclassified : removed 的细分
      added_total / changed_total / removed_total
      dirty_sessions : {"src/cid": {"added":n, "changed":n, "removed":n}}
      current_inputs : 当前输入总数
    """
    cur_inputs, cur_sessions = _snapshot_of(db_path)
    # json 键是字符串 —— 统一回 int 再比较（坏键跳过），否则全部误判成 added/removed
    old: dict[int, str] = {}
    for k, v in (manifest.get("inputs") or {}).items():
        try:
            old[int(k)] = v
        except (TypeError, ValueError):
            continue
    old_sessions: dict[str, list] = manifest.get("sessions") or {}

    added = sorted(int(k) for k in cur_inputs if k not in old)
    removed = sorted(int(k) for k in old if k not in cur_inputs)
    changed = sorted(int(k) for k in old
                     if k in cur_inputs and cur_inputs[k] != old[k])

    # removed 细分：库中彻底消失 vs 只是状态不再是输入
    missing: list[int] = []
    reclassified: list[int] = []
    if removed:
        conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).as_posix(), uri=True)
        try:
            q = ",".join("?" * len(removed))
            rows = dict(conn.execute(
                "SELECT id, status FROM distilled_memories WHERE id IN (%s)" % q,
                removed).fetchall())
        finally:
            conn.close()
        for mid in removed:
            (reclassified if mid in rows else missing).append(mid)

    # 脏会话：变更记忆 → 会话归属（先查 manifest 里的旧归属，查不到用当前库的）
    mid_to_sess: dict[int, str] = {}
    for sess, mids in old_sessions.items():
        for mid in mids:
            mid_to_sess[mid] = sess
    for sess, mids in cur_sessions.items():
        for mid in mids:
            mid_to_sess.setdefault(mid, sess)

    dirty: dict[str, dict[str, int]] = {}
    for kind, ids in (("added", added), ("changed", changed), ("removed", removed)):
        for mid in ids:
            d = dirty.setdefault(mid_to_sess.get(mid, "?"),
                                 {"added": 0, "changed": 0, "removed": 0})
            d[kind] += 1

    def _cap(lst: list[int]) -> list[int]:
        return lst[:_LIST_CAP]

    return {
        "added": _cap(added), "changed": _cap(changed), "removed": _cap(removed),
        # 完整清单不能再被展示上限截断：待更新删除与增量编译都按它工作。
        # 与 `dirty_sessions_all` 同因——用截断版会把第 201 条起永久漏掉。
        "added_all": added, "changed_all": changed, "removed_all": removed,
        "removed_missing": _cap(missing), "removed_reclassified": _cap(reclassified),
        "added_total": len(added), "changed_total": len(changed),
        "removed_total": len(removed),
        # `dirty_sessions` 截断到 200，**只适合展示**（HTTP/CLI 输出别吐几千条）。
        # 完整清单另存 `dirty_sessions_all`：`wiki.update` 要按它逐个重编会话，
        # 用截断版会漏掉第 201 个之后的所有脏会话（2026-12-08 审计发现）。
        "dirty_sessions": dict(sorted(dirty.items())[:_LIST_CAP]),
        "dirty_sessions_all": dict(sorted(dirty.items())),
        "dirty_session_total": len(dirty),
        "current_inputs": len(cur_inputs),
    }


def _snapshot_of(db_path: Path | str) -> tuple[dict[int, str], dict[str, list[int]]]:
    conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).as_posix(), uri=True)
    try:
        return snapshot_inputs(conn)
    finally:
        conn.close()
