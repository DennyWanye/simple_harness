# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""物理出站凭据、已确认流片段及终态。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from typing import Literal

from simple_harness.contracts import JsonValue, canonical_json
from simple_harness.execution.budget import BudgetCharge, physical_cost
from simple_harness.execution.content_store import put_object
from simple_harness.execution.request_envelope import store_request_envelope
from simple_harness.execution.response_objects import store_public_response_objects
from simple_harness.execution.uow import UnitOfWorkConflict
from simple_harness.providers.base import ProviderTarget, ReasoningBlock
from simple_harness.providers.stream_parts import StreamPart

from ..database import Database
from .core import ExecutionUnitOfWorkCore
from .support import _time


def _partial_reasoning(
    database: Database,
    attempt_id: int,
    reason: str,
) -> list[JsonValue]:
    # 已确认字节只保留在只增行；错误对象记录取证所需的来源和每块水位。
    blocks: dict[tuple[str, str, int], tuple[int, set[str]]] = {}
    for channel, source, index, end, raw_rules in database.connection.execute(
        "SELECT channel,source_field,block_index,confirmed_offset,redaction_rules_json "
        "FROM audit_stream_parts WHERE attempt_id=? AND "
        "channel IN ('reasoning','opaque','opaque_ref','unrecognized') ORDER BY seq",
        (attempt_id,),
    ):
        key = channel, source, index
        _, rules = blocks.get(key, (0, set()))
        rules.update(json.loads(raw_rules))
        blocks[key] = end, rules
    if not blocks:
        return [
            ReasoningBlock("unrecognized", "unavailable", None, None, 0, reason=reason).to_json()
        ]
    return [
        ReasoningBlock(
            "text" if channel == "reasoning" else channel,
            "truncated" if reason == "protocol_limit" else "partial",
            source,
            None,
            offset,
            tuple(sorted(rules)),
            reason="local_protocol_limit" if reason == "protocol_limit" else reason,
        ).to_json()
        for (channel, source, _), (offset, rules) in blocks.items()
    ]


def interrupt_open_attempts(
    database: Database,
    invocation_id: str,
    handoff_attempt: int,
    finished_at: float,
) -> None:
    # 调用方已在同一事务内验证旧运行租约并封口逻辑交接。
    rows = database.connection.execute(
        "SELECT attempt_id FROM provider_attempts WHERE invocation_id=? AND handoff_attempt=? "
        "AND status='started'",
        (invocation_id, handoff_attempt),
    ).fetchall()
    for (attempt_id,) in rows:
        reason = "recovered_after_handoff"
        reasoning = _partial_reasoning(database, attempt_id, reason)
        database.connection.execute(
            "UPDATE provider_attempts SET status='partial', finished_at=?, "
            "reasoning_ref=?, error_ref=? WHERE attempt_id=?",
            (
                finished_at,
                put_object(database, "attempt_reasoning", reasoning),
                put_object(database, "attempt_error", {"stage": "recovery", "code": reason}),
                attempt_id,
            ),
        )


class ProviderAttemptMixin(ExecutionUnitOfWorkCore):
    __slots__ = ()

    def tool_inputs_for_messages(self, run_id: str, call_ids: set[str]) -> list[JsonValue]:
        # 同一 Run 内上游有可能复用 raw_call_id；遮盖时保留所有匹配值，不参与调用身份判定。
        rows = self.database.connection.execute(
            "SELECT arguments_json FROM execution_effects WHERE run_id=? "
            "AND coalesce(raw_call_id,call_id) IN (SELECT value FROM json_each(?))",
            (run_id, json.dumps(sorted(call_ids))),
        )
        return [json.loads(row[0]) for row in rows]

    def start_provider_attempt(
        self,
        invocation_id: str,
        handoff_attempt: int,
        *,
        target: dict[str, JsonValue],
        requested_model: str | None,
        visibility: Literal["wire", "sdk_boundary"],
        wire_body: dict[str, JsonValue] | None = None,
        sdk_body: dict[str, JsonValue] | None = None,
        redaction_rules: JsonValue = None,
        fallback_from: int | None = None,
        started_at: float | None = None,
    ) -> int:
        # 信封先耐久化。中途退出最多留下可复用信封，不会把尚未交给传输层的请求算作出站。
        wire_ref = (
            None
            if wire_body is None
            else store_request_envelope(
                self.database, wire_body, protocol="wire", projection="audit"
            )
        )
        sdk_ref = (
            None
            if sdk_body is None
            else store_request_envelope(self.database, sdk_body, protocol="sdk", projection="audit")
        )
        with self.database.transaction() as connection:
            invocation = connection.execute(
                "SELECT run_id FROM provider_invocations WHERE invocation_id=? "
                "AND handoff_attempt=? AND state='handed_off'",
                (invocation_id, handoff_attempt),
            ).fetchone()
            if invocation is None:
                raise UnitOfWorkConflict("physical attempt requires current provider handoff")
            if fallback_from is not None:
                origin = connection.execute(
                    "SELECT 1 FROM provider_attempts a JOIN provider_invocations i "
                    "ON i.invocation_id=a.invocation_id WHERE a.attempt_id=? AND i.run_id=? "
                    "AND a.status IN ('failed','partial')",
                    (fallback_from, invocation["run_id"]),
                ).fetchone()
                if origin is None:
                    raise UnitOfWorkConflict("provider fallback source differs")
            ordinal = connection.execute(
                "SELECT COALESCE(MAX(physical_ordinal),0)+1 FROM provider_attempts "
                "WHERE invocation_id=? AND handoff_attempt=?",
                (invocation_id, handoff_attempt),
            ).fetchone()[0]
            # 新交接的首次出站关联前一次实际出站；之前未出站时没有物理前驱。
            previous = None
            if handoff_attempt > 1 and ordinal == 1:
                previous = connection.execute(
                    "SELECT attempt_id FROM provider_attempts WHERE invocation_id=? "
                    "AND handoff_attempt=? ORDER BY physical_ordinal DESC LIMIT 1",
                    (invocation_id, handoff_attempt - 1),
                ).fetchone()
            cursor = connection.execute(
                """INSERT INTO provider_attempts (
                     invocation_id, handoff_attempt, physical_ordinal, visibility, target_json,
                     requested_model, started_at, status, retry_of, fallback_from,
                     wire_request_ref, sdk_request_ref, redaction_rules_json
                   ) VALUES (?,?,?,?,?,?,?,'started',?,?,?,?,?)""",
                (
                    invocation_id,
                    handoff_attempt,
                    ordinal,
                    visibility,
                    canonical_json(target),
                    requested_model,
                    _time(time.time() if started_at is None else started_at),
                    None if previous is None else previous[0],
                    fallback_from,
                    wire_ref,
                    sdk_ref,
                    None if redaction_rules is None else canonical_json(redaction_rules),
                ),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def append_stream_parts(self, attempt_id: int, parts: list[StreamPart]) -> None:
        # 后台线程用独立连接；主连接的其他事务不能意外提交或回滚此批。
        with closing(sqlite3.connect(self.database.path.as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute(
                    "UPDATE provider_attempts SET confirmed_offset=confirmed_offset+? "
                    "WHERE attempt_id=? AND status='started'",
                    (sum(len(p.content) for p in parts), attempt_id),
                ).rowcount
                if changed != 1:
                    raise UnitOfWorkConflict("stream owner is missing or already finished")
                db.executemany(
                    "INSERT INTO audit_stream_parts (attempt_id,seq,channel,source_field,"
                    "block_index,segment_index,part_index,byte_offset,content,sha256,"
                    "redaction_rules_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        (
                            attempt_id,
                            p.seq,
                            p.channel,
                            p.source_field,
                            p.block_index,
                            p.segment_index,
                            p.part_index,
                            p.byte_offset,
                            p.content,
                            hashlib.sha256(p.content).hexdigest(),
                            json.dumps(p.rules),
                        )
                        for p in parts
                    ),
                )

    def latest_attempt_charge(self, invocation_id: str, handoff_attempt: int) -> BudgetCharge:
        row = self.database.connection.execute(
            "SELECT cost_json FROM provider_attempts WHERE invocation_id=? AND handoff_attempt=? "
            "ORDER BY physical_ordinal DESC LIMIT 1",
            (invocation_id, handoff_attempt),
        ).fetchone()
        return (
            BudgetCharge.from_physical_cost(json.loads(row[0])) if row else BudgetCharge.unknown()
        )

    def latest_attempt_target(
        self, invocation_id: str, handoff_attempt: int
    ) -> ProviderTarget | None:
        row = self.database.connection.execute(
            "SELECT target_json FROM provider_attempts WHERE invocation_id=? AND handoff_attempt=? "
            "ORDER BY physical_ordinal DESC LIMIT 1",
            (invocation_id, handoff_attempt),
        ).fetchone()
        return ProviderTarget(**json.loads(row[0])) if row is not None else None

    def finish_provider_attempt(
        self,
        attempt_id: int,
        *,
        reported_model: str | None = None,
        provider_request_id: str | None = None,
        usage: JsonValue = None,
        finish_reason: str | None = None,
        content: JsonValue = None,
        reasoning: JsonValue = None,
        error: JsonValue = None,
        provider_succeeded: bool | None = None,
        partial_reason: str | None = None,
        finished_at: float | None = None,
    ) -> None:
        succeeded = error is None if provider_succeeded is None else provider_succeeded
        status = (
            "partial" if partial_reason is not None else ("succeeded" if succeeded else "failed")
        )
        # 只接受适配器已生成的审计投影。CAS 引用和终态同事务提交，读者不会看到半条回复。
        with self.database.transaction() as connection:
            if partial_reason is not None:
                reasoning = _partial_reasoning(self.database, attempt_id, partial_reason)
                content = None
            content_ref, reasoning_ref = store_public_response_objects(
                self.database, content, reasoning
            )
            budget = connection.execute(
                "SELECT i.estimator_json,i.estimator_digest,i.target_json,a.target_json,"
                "a.requested_model FROM provider_attempts a JOIN provider_invocations i "
                "USING(invocation_id) WHERE a.attempt_id=? AND a.status='started'",
                (attempt_id,),
            ).fetchone()
            if budget is None:
                raise UnitOfWorkConflict("physical attempt is missing or already finished")
            cost = physical_cost(
                json.loads(budget[0]) if budget[0] is not None else None,
                budget[1],
                json.loads(budget[2]),
                json.loads(budget[3]),
                budget[4],
                reported_model,
                usage,
            )
            changed = connection.execute(
                """UPDATE provider_attempts SET reported_model=?, provider_request_id=?,
                      usage_json=?, cost_json=?, finish_reason=?, content_ref=?, reasoning_ref=?,
                      error_ref=?, finished_at=?, status=?
                   WHERE attempt_id=? AND status='started'""",
                (
                    reported_model,
                    provider_request_id,
                    None if usage is None else canonical_json(usage),
                    canonical_json(cost),
                    finish_reason,
                    content_ref,
                    reasoning_ref,
                    None if error is None else put_object(self.database, "attempt_error", error),
                    _time(time.time() if finished_at is None else finished_at),
                    status,
                    attempt_id,
                ),
            ).rowcount
            if changed != 1:
                raise UnitOfWorkConflict("physical attempt is missing or already finished")
            if status == "succeeded" and content_ref is not None and reasoning_ref is not None:
                # 成功对象与分段清理一起提交；回滚时保留之前已确认的全部片段。
                connection.execute(
                    "DELETE FROM audit_stream_parts WHERE attempt_id=? AND channel!='error'",
                    (attempt_id,),
                )
