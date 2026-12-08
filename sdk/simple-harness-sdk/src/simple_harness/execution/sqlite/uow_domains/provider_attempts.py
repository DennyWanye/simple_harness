# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""非流式出站凭据：交接后开始，响应模型规范化前封口。"""

from __future__ import annotations

import json
import time
from typing import Literal

from simple_harness.contracts import JsonValue, canonical_json
from simple_harness.execution.content_store import put_object
from simple_harness.execution.request_envelope import store_request_envelope
from simple_harness.execution.response_objects import store_public_response_objects
from simple_harness.execution.uow import UnitOfWorkConflict
from simple_harness.providers.base import ProviderTarget

from .core import ExecutionUnitOfWorkCore
from .support import _time


class ProviderAttemptMixin(ExecutionUnitOfWorkCore):
    __slots__ = ()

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
                    "AND a.status='failed'",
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
        finished_at: float | None = None,
    ) -> None:
        succeeded = error is None if provider_succeeded is None else provider_succeeded
        # 只接受适配器已生成的审计投影。CAS 引用和终态同事务提交，读者不会看到半条回复。
        with self.database.transaction() as connection:
            content_ref, reasoning_ref = store_public_response_objects(
                self.database, content, reasoning
            )
            changed = connection.execute(
                """UPDATE provider_attempts SET reported_model=?, provider_request_id=?,
                      usage_json=?, finish_reason=?, content_ref=?, reasoning_ref=?, error_ref=?,
                      finished_at=?, status=?
                   WHERE attempt_id=? AND status='started'""",
                (
                    reported_model,
                    provider_request_id,
                    None if usage is None else canonical_json(usage),
                    finish_reason,
                    content_ref,
                    reasoning_ref,
                    None if error is None else put_object(self.database, "attempt_error", error),
                    _time(time.time() if finished_at is None else finished_at),
                    "succeeded" if succeeded else "failed",
                    attempt_id,
                ),
            ).rowcount
            if changed != 1:
                raise UnitOfWorkConflict("physical attempt is missing or already finished")
