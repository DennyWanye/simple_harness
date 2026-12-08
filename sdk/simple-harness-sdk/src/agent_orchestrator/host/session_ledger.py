# SPDX-License-Identifier: Apache-2.0
"""Atomic session records and durable event cursors; no usage is settled here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from simple_harness.execution.content_store import OBJECT_DDL
from simple_harness.execution.tool_observations import (
    OBSERVATION_DDL,
    append_observation,
    error_detail,
)
from simple_harness.providers.redaction import SecretRedactor

from ..storage.chat_turn_bindings import DDL as CHAT_TURN_DDL

_EDGE_DDL = """
CREATE TABLE IF NOT EXISTS session_audit_edges(
 seq INTEGER PRIMARY KEY,
 relation TEXT NOT NULL CHECK (relation IN ('consumes','authorized_by')),
 source_session_id TEXT NOT NULL, source_id TEXT NOT NULL,
 target_session_id TEXT NOT NULL, target_id TEXT NOT NULL,
 observed_at REAL NOT NULL,
 UNIQUE(relation,source_session_id,source_id,target_session_id,target_id)
) STRICT;
CREATE TRIGGER IF NOT EXISTS session_audit_edges_no_update BEFORE UPDATE ON session_audit_edges
BEGIN SELECT RAISE(ABORT, 'immutable session audit edge'); END;
CREATE TRIGGER IF NOT EXISTS session_audit_edges_no_delete BEFORE DELETE ON session_audit_edges
BEGIN SELECT RAISE(ABORT, 'immutable session audit edge'); END;
"""

#: 合同里稳定暴露的错误码（AgentOS 合同 5.4）。其余码是本 SDK 原有的，保持不变。
ERROR_CODES = (
    "not_found_or_forbidden",
    "invalid_argument",
    "idempotency_conflict",
    "stale_version",
    "session_busy",
    "capacity_exceeded",
    "budget_exhausted",
    "authorization_required",
    "authorization_revoked",
    "request_expired",
    "cancelled",
    "active_work",
    "unsupported_capability",
    "incompatible_store_version",
    "owner_conflict",
    "cursor_expired",
    "effect_unknown",
    "provider_unavailable",
    # 成功收口被验收记录拦住；结构事实未收口仍是 active_work
    "acceptance_incomplete",
)

#: 同身份重试可能成功的码；其余码换 command_id 重试也不会变成功。
RETRYABLE_CODES = frozenset({"session_busy", "busy", "capacity_exceeded", "provider_unavailable"})


class SessionError(RuntimeError):
    """一个被拒绝的会话请求：``code`` 稳定；``safe_message`` 不含密钥与别人的内容。"""

    def __init__(self, code: str, message: str = "", *, retryable: bool | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        # 公开错误只使用稳定码，避免供应商响应或其他会话正文随异常穿透。
        self.safe_message = code
        self.retryable = (code in RETRYABLE_CODES) if retryable is None else retryable

    def public(self) -> dict[str, Any]:
        return {"code": self.code, "retryable": self.retryable, "safe_message": self.safe_message}


def encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(encoded(value).encode()).hexdigest()


async def observed_thread_call(
    invoke: Callable[[], Any], late: Callable[[asyncio.Future[Any]], None]
) -> Any:
    # 超时只取消等待方；同步工具仍在原线程运行。保留 Future，真实返回后再记观察。
    pending = asyncio.create_task(asyncio.to_thread(invoke))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        pending.add_done_callback(late)
        raise


class SessionLedger:
    def __init__(
        self,
        path: Path,
        session_id: str,
        identity: dict[str, Any],
        *,
        content_root: Path | None = None,
        redactor: SecretRedactor | None = None,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id
        self.path = path.resolve()
        self.content_root = (
            content_root.parent.resolve() / content_root.name
            if content_root is not None
            else self.path.parent / "content"
        )
        self.redactor = redactor or SecretRedactor()
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA recursive_triggers=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.executescript(
            "CREATE TABLE IF NOT EXISTS records (namespace TEXT, key TEXT, body TEXT NOT NULL,"
            " PRIMARY KEY(namespace,key));"
            "CREATE TABLE IF NOT EXISTS events "
            "(seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE, body TEXT);"
        )
        with self.transaction():
            previous = self.get("meta", "identity")
            if previous is not None and previous != identity:
                raise SessionError(
                    "permission_denied", "session belongs to another principal or tenant"
                )
            self.put("meta", "identity", identity)
            if self.get("meta", "sequence") is None:
                self.put("meta", "sequence", 0)

        self.connection.executescript(OBJECT_DDL + OBSERVATION_DDL + CHAT_TURN_DDL + _EDGE_DDL)

    def link(
        self,
        relation: str,
        source_id: str,
        target_id: str,
        *,
        source_session_id: str,
        target_session_id: str,
    ) -> None:
        # 边随消费或授权所在事务提交。同一事实重放时保留首次观察时间。
        self.connection.execute(
            "INSERT INTO session_audit_edges "
            "(relation,source_session_id,source_id,target_session_id,target_id,observed_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (relation, source_session_id, source_id, target_session_id, target_id, time.time()),
        )

    def apply_notice(self, notice: dict[str, Any], turn_id: str) -> None:
        event_id = notice["event_id"]
        notice["applied_turn_id"] = turn_id
        self.put("inbox", event_id, notice)
        self.link(
            "consumes",
            turn_id,
            event_id,
            source_session_id=self.session_id,
            target_session_id=notice.get("child_session_id") or self.session_id,
        )

    def observe(self, call_id: str, kind: str, content: Any, **identity: Any) -> None:
        with self.redactor.deployment_scope():
            append_observation(
                self, call_id=call_id, observation_type=kind, content=content, **identity
            )

    def error(
        self, call_id: str, error: BaseException, *, stage: str, code: str, **identity: Any
    ) -> None:
        self.observe(call_id, "error", error_detail(error, stage=stage, code=code), **identity)

    def public(self, value: Any) -> Any:
        return self.redactor.value_with_rules(value, audit_text=True)[0]

    @contextmanager
    def transaction(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
        except BaseException:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def get(self, namespace: str, key: str) -> Any:
        row = self.connection.execute(
            "SELECT body FROM records WHERE namespace=? AND key=?", (namespace, key)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def put(self, namespace: str, key: str, value: Any) -> None:
        self.connection.execute(
            "INSERT INTO records VALUES(?,?,?) ON CONFLICT(namespace,key) "
            "DO UPDATE SET body=excluded.body",
            (namespace, key, encoded(value)),
        )

    def delete(self, namespace: str, key: str) -> None:
        self.connection.execute("DELETE FROM records WHERE namespace=? AND key=?", (namespace, key))

    def rows(self, namespace: str) -> list[Any]:
        return [
            json.loads(row[0])
            for row in self.connection.execute(
                "SELECT body FROM records WHERE namespace=? ORDER BY rowid", (namespace,)
            )
        ]

    def event(self, kind: str, *, key: str, durable: bool = True, **fields: Any) -> dict[str, Any]:
        event_id = f"session-event-{digest([self.session_id, key])}"
        found = self.connection.execute(
            "SELECT body FROM events WHERE event_id=?", (event_id,)
        ).fetchone()
        if found is not None:
            return json.loads(found[0])
        seq = int(self.get("meta", "sequence")) + 1
        self.put("meta", "sequence", seq)
        event = {
            "schema_version": 1,
            "event_id": event_id,
            "session_id": self.session_id,
            "seq": seq,
            "kind": kind,
            **self.public(fields),
        }
        if durable:
            self.connection.execute(
                "INSERT INTO events VALUES(?,?,?)", (seq, event_id, encoded(event))
            )
        return event

    def has_event(self, key: str) -> bool:
        event_id = f"session-event-{digest([self.session_id, key])}"
        return (
            self.connection.execute("SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone()
            is not None
        )

    def events(self, after: int) -> list[dict[str, Any]]:
        return [
            json.loads(row[0])
            for row in self.connection.execute(
                "SELECT body FROM events WHERE seq>? ORDER BY seq", (after,)
            )
        ]


__all__ = ("ERROR_CODES", "SessionError", "SessionLedger")
