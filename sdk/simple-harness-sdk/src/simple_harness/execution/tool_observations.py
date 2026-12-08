# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""执行库与 Session 账本共用的只增工具观察和内容引用。"""

from __future__ import annotations

import time
from contextlib import AbstractContextManager, nullcontext
from typing import Protocol, cast

from simple_harness.contracts import JsonValue, canonical_json
from simple_harness.providers.redaction import SecretRedactor
from simple_harness.tools.contracts import ToolResult
from simple_harness.tools.errors import ToolRegistryError

from .content_store import ContentDatabase, put_object

OBSERVATION_DDL = """
CREATE TABLE IF NOT EXISTS tool_observations (
    observation_id INTEGER PRIMARY KEY,
    run_id TEXT,
    invocation_id TEXT,
    physical_attempt_id INTEGER,
    call_id TEXT NOT NULL,
    raw_call_id TEXT,
    effect_id TEXT,
    handoff_attempt INTEGER NOT NULL CHECK(handoff_attempt >= 0),
    observed_at REAL NOT NULL,
    observation_type TEXT NOT NULL,
    content_ref TEXT NOT NULL REFERENCES request_objects(object_ref),
    projection_meta_ref TEXT REFERENCES request_objects(object_ref),
    completeness TEXT NOT NULL,
    redaction_rules_json TEXT NOT NULL CHECK(json_valid(redaction_rules_json)),
    CHECK(physical_attempt_id IS NULL OR invocation_id IS NOT NULL)
) STRICT;
CREATE INDEX IF NOT EXISTS tool_observations_call_idx
    ON tool_observations(run_id,call_id,observation_type);
CREATE INDEX IF NOT EXISTS tool_observations_effect_idx
    ON tool_observations(effect_id,handoff_attempt) WHERE effect_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS tool_observation_no_update BEFORE UPDATE ON tool_observations
BEGIN SELECT RAISE(ABORT,'tool observations are append-only'); END;
CREATE TRIGGER IF NOT EXISTS tool_observation_no_delete BEFORE DELETE ON tool_observations
BEGIN SELECT RAISE(ABORT,'tool observations are append-only'); END;
"""


class ObservationDatabase(ContentDatabase, Protocol):
    def transaction(self) -> AbstractContextManager[object]: ...


def error_detail(error: BaseException, *, stage: str, code: str) -> dict[str, JsonValue]:
    def describe(exc: BaseException) -> dict[str, JsonValue]:
        detail: dict[str, JsonValue] = {"exception_type": type(exc).__name__, "message": str(exc)}
        if isinstance(exc, ToolRegistryError):
            detail["detail"] = exc._detail
        # 只取异常已有的诊断字段，避免读认证头、栈帧或尚未消费的网络流。
        for name in ("status_code", "request_id", "provider_request_id", "response_body"):
            value = getattr(exc, name, None)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                detail[name] = value
        return detail

    detail = describe(error)
    seen = {id(error)}
    current = detail
    while True:
        cause = (
            error.__cause__
            or getattr(error, "_private_cause", None)
            or (None if error.__suppress_context__ else error.__context__)
        )
        if not isinstance(cause, BaseException) or id(cause) in seen:
            break
        seen.add(id(cause))
        child = describe(cause)
        current["cause"] = child
        current, error = child, cause
    return {**detail, "stage": stage, "code": code}


def append_observation(
    database: ObservationDatabase,
    *,
    call_id: str,
    observation_type: str,
    content: object,
    run_id: str | None = None,
    raw_call_id: str | None = None,
    invocation_id: str | None = None,
    physical_attempt_id: int | None = None,
    effect_id: str | None = None,
    handoff_attempt: int = 0,
    completeness: str = "complete",
    split_result_value: bool = False,
) -> str:
    raw_result = isinstance(content, ToolResult)
    if isinstance(content, ToolResult):
        content = {
            **content.model_projection(),
            "call_id": content.call_id.value,
            "retryable": content.retryable,
        }
    clean, rules = SecretRedactor.from_inputs(content).value_with_rules(content, audit_text=True)
    if any("ambiguous_sensitive_tail" in names for names in rules.values()):
        completeness = "truncated"
    connection = database.connection
    # 结算或清空人工命令时与业务写入同进退，独立的片段则立即提交。
    with nullcontext() if connection.in_transaction else database.transaction():
        meta = None
        if (
            (
                raw_result
                or split_result_value
                and observation_type in ("model_projection", "unknown")
            )
            and isinstance(clean, dict)
            and "value" in clean
            and "outcome" in clean
        ):
            # 模型信封单存其余字段，value 与校验前的全文共用引用。
            value = clean.pop("value")
            meta = put_object(database, "tool_observation", clean)
            clean = value
        elif (
            split_result_value
            and observation_type == "reconciliation"
            and isinstance(clean, dict)
            and isinstance(clean.get("result"), dict)
            and "value" in clean["result"]
        ):
            value = clean["result"].pop("value")
            meta = put_object(database, "tool_observation", clean)
            clean = value
        ref = put_object(database, "tool_observation", clean)
        connection.execute(
            "INSERT INTO tool_observations(run_id,invocation_id,physical_attempt_id,call_id,"
            "raw_call_id,effect_id,handoff_attempt,observed_at,observation_type,content_ref,"
            "projection_meta_ref,completeness,redaction_rules_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                invocation_id,
                physical_attempt_id,
                call_id,
                raw_call_id,
                effect_id,
                handoff_attempt,
                time.time(),
                observation_type,
                ref,
                meta,
                completeness,
                canonical_json(cast(JsonValue, rules)),
            ),
        )
    return ref
