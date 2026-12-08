"""Hermes Agent Adapter。

数据位置（Windows）：%LOCALAPPDATA%\\hermes\\state.db
表结构：
    sessions(id, title, started_at, message_count, model, cwd, system_prompt, ...)
    messages(id, session_id, role, content, tool_calls, tool_name, reasoning_content,
             timestamp, token_count, ...)
role ∈ {user, assistant, tool}；assistant 可带 tool_calls(JSON) 与 reasoning_content。
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from agentmemhub.models import Event, normalize_role, _to_epoch, renumber
from .base import AgentAdapter


def _row_get(row: sqlite3.Row, key: str) -> Any:
    """sqlite3.Row 按列名取值；列不存在时返回 None（兼容 schema 差异）。"""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


class HermesAdapter(AgentAdapter):
    source = "hermes"
    label = "Hermes Agent"

    def candidate_paths(self) -> list[Path]:
        home = Path.home()
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        paths = [
            local / "hermes" / "state.db",
            home / ".hermes" / "state.db",
            home / ".hermes" / "state.sqlite",
        ]
        return paths

    def list_sessions(self, path: Path) -> Optional[list[dict[str, Any]]]:
        """轻量清单：`SELECT *` + `_row_get`（不读 messages，增量对比用）。

        此前写死 `SELECT id, last_activity_at, ended_at` —— 源库少任一列就整条
        SQL 报错，被 `except` 吞成 `None`（父类把它当"无清单能力"→ 每轮整源重扫，
        代价高但对正确性无害）。改成 `SELECT *` + 按名取值后，缺列只回落默认值。
        """
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT * FROM sessions").fetchall()
            finally:
                conn.close()
        except Exception:
            return None
        out: list[dict[str, Any]] = []
        for r in rows:
            sid = _row_get(r, "id")
            if sid is None:
                continue
            out.append({"id": str(sid),
                        "updated_at": (_to_epoch(_row_get(r, "last_activity_at"))
                                       or _to_epoch(_row_get(r, "ended_at")) or 0)})
        return out

    def load(self, path: Path, only_ids: Optional[set[str]] = None) -> list[dict[str, Any]]:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row

        sessions: list[dict[str, Any]] = []
        try:
            for s in conn.execute("SELECT * FROM sessions").fetchall():
                sid = s["id"]
                if only_ids is not None and str(sid) not in only_ids:
                    continue  # 增量：未变化会话不读 messages
                events = renumber(self._load_events(conn, sid, s))
                # ⚠️ 一律走 `_row_get`（2026-12-08 修）：本适配器是 8 个源里
                # **唯一**没跟上 schema 容错改造的。`sqlite3.Row[key]` 缺列抛
                # IndexError，而 `load()` 只有 try/finally ⇒ 异常穿到 `run_ingest`
                # ⇒ 整轮后续所有源不采、水位不落；走 `adapters.load_all` 则被
                # 吞成"该源 0 会话"（静默停更）。这正是 2026-10-26 那次整改要
                # 消灭的两种失效。缺列回落默认值，只有 `id` 缺失才跳过。
                sessions.append({
                    "source": self.source,
                    "id": sid,
                    "title": _row_get(s, "title") or "",
                    "cwd": _row_get(s, "cwd") or "",
                    "created_at": _to_epoch(_row_get(s, "started_at")),
                    "updated_at": (_to_epoch(_row_get(s, "last_activity_at"))
                                   or _to_epoch(_row_get(s, "ended_at"))),
                    "model": _row_get(s, "model") or "",
                    "session_key": _row_get(s, "chat_id") or _row_get(s, "session_key")
                                   or _row_get(s, "thread_id"),
                    "meta": {"chat_type": _row_get(s, "chat_type"),
                             "profile": _row_get(s, "profile_name"),
                             "system_prompt_hash": _row_get(s, "system_prompt_hash")},
                    "events": events,
                })
        finally:
            conn.close()
        return sessions

    def _load_events(self, conn: sqlite3.Connection, session_id: str,
                     sess: sqlite3.Row) -> list[Event]:
        events: list[Event] = []
        order = "timestamp, id"
        if any(r[1] == "sequence" for r in conn.execute("PRAGMA table_info(messages)")):
            order = "sequence, timestamp"
        msgs = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? ORDER BY {order}",
            (session_id,),
        ).fetchall()
        # 当前轮锚：最近一条 user 消息的 id
        turn_key: str | None = None
        for m in msgs:
            # 同样的容错纪律：除主键 `id` 外一律用 `_row_get`（缺列回落默认）。
            mid_raw = _row_get(m, "id")
            if mid_raw is None:
                continue                      # 主键缺失才跳过（其它 adapter 同口径）
            role = normalize_role(_row_get(m, "role") or "", default="assistant")
            ts = _to_epoch(_row_get(m, "timestamp"))
            raw = json.dumps(dict(m), ensure_ascii=False, default=str)
            msg_id = str(mid_raw)
            if role == "user":
                turn_key = msg_id
            kw = {"src_id": f"msg:{msg_id}", "turn_key": turn_key, "parent_id": msg_id}

            if role == "user":
                events.append(Event(role="user", time=ts,
                                    content=_row_get(m, "content") or "",
                                    raw_json=raw, **kw))
            elif role == "tool":
                events.append(Event(role="tool", time=ts,
                                    tool_name=_row_get(m, "tool_name") or "",
                                    tool_output=_row_get(m, "content") or "",
                                    tool_status="completed",
                                    tool_call_id=_row_get(m, "tool_call_id"),
                                    raw_json=raw, **kw))
            else:  # assistant
                events.append(Event(role="assistant", time=ts,
                                    content=_row_get(m, "content") or "",
                                    model=_row_get(sess, "model") or None,
                                    raw_json=raw, **kw))
                # 思维链
                _reasoning = _row_get(m, "reasoning_content")
                if _reasoning:
                    events.append(Event(role="reasoning", time=ts,
                                        content=_reasoning,
                                        reasoning=_reasoning,
                                        raw_json=raw, **kw))
                # 工具调用（assistant 发起）
                for tc in self._tool_calls(_row_get(m, "tool_calls")):
                    events.append(Event(role="tool", time=ts,
                                        tool_name=tc.get("name", ""),
                                        tool_input=tc.get("arguments"),
                                        tool_status="initiated",
                                        tool_call_id=tc.get("call_id") or tc.get("id"),
                                        raw_json=raw, **kw))
        return events

    @staticmethod
    def _tool_calls(tc: Any) -> list[dict]:
        if not tc:
            return []
        if isinstance(tc, str):
            try:
                tc = json.loads(tc)
            except Exception:
                return []
        if not isinstance(tc, list):
            tc = [tc]
        result = []
        for item in tc:
            if not isinstance(item, dict):
                continue
            fn = item.get("function") or {}
            if isinstance(fn, dict):
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = args
                result.append({
                    "name": fn.get("name", ""),
                    "arguments": args if isinstance(args, dict) else (str(args) if args else None),
                    "call_id": item.get("call_id") or item.get("id"),
                })
            else:
                result.append(item)
        return result
