# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""回复账与物理尝试共享公开内容。同目标回放使用独立的完整续接对象。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from simple_harness.contracts import JsonValue
from simple_harness.contracts.json import fingerprint_json
from simple_harness.providers.redaction import SecretRedactor

from .content_store import RequestIntegrityError, put_object, read_object

if TYPE_CHECKING:
    from .sqlite.database import Database


def store_public_response_objects(
    database: Database, content: JsonValue, reasoning: JsonValue
) -> tuple[str | None, str | None]:
    return (
        None if content is None else put_object(database, "attempt_content", content),
        None if reasoning is None else put_object(database, "attempt_reasoning", reasoning),
    )


def _read(database: Database, kind: str, ref: object) -> Any:
    if not isinstance(ref, str):
        raise RequestIntegrityError()
    return read_object(database, kind, ref)


def _public_continuation(value: dict[str, Any]) -> dict[str, Any]:
    if value["schema_version"] != 2:
        return value
    # 公开契约只报告续接能力。提供方的原始材料及目标身份仅从私有对象读取。
    return {
        "schema_version": 2,
        "mode": value["mode"],
        "public_content_types": value["public_content_types"],
        "capability_fingerprint": value["capability_fingerprint"],
        "opaque_ref": value["opaque_ref"],
        "reasoning_content": None,
        "replay_fields": None,
        "replay_target": None,
    }


def public_response_projection(expanded: dict[str, Any]) -> dict[str, Any]:
    public = {**expanded, "continuation": _public_continuation(expanded["continuation"])}
    if public.get("tool_calls"):
        calls, rules = SecretRedactor.from_inputs(public["tool_calls"]).value_with_rules(
            public["tool_calls"], audit_text=True
        )
        public["tool_calls"] = calls
        if rules:
            public["tool_call_redaction_rules"] = rules
    return public


def store_response_objects(database: Database, payload: dict[str, Any]) -> dict[str, Any]:
    if {"content_ref", "reasoning_ref", "private_continuation_ref"}.intersection(payload):
        raise RequestIntegrityError()
    # 执行快照完整性涵盖工具原参。公开读取在验证快照后单独投影。
    stored = {**payload, "continuation": _public_continuation(payload["continuation"])}
    stored["public_response_hash"] = fingerprint_json(stored)
    message = dict(stored["message"])
    content = {
        "body": message.pop("content"),
        "redaction_rules": stored.pop("body_redaction_rules"),
    }
    stored["message"] = message
    stored["content_ref"], stored["reasoning_ref"] = store_public_response_objects(
        database, content, stored.pop("reasoning_blocks")
    )
    continuation = payload["continuation"]
    if continuation["schema_version"] == 2:
        stored["private_continuation_ref"] = put_object(
            database, "private_continuation", continuation
        )
    return stored


def read_replay_continuation(database: Database, stored: dict[str, Any]) -> dict[str, Any]:
    public = stored["continuation"]
    if public["schema_version"] != 2:
        return public
    continuation = _read(database, "private_continuation", stored.get("private_continuation_ref"))
    if not isinstance(continuation, dict) or _public_continuation(continuation) != public:
        raise RequestIntegrityError()
    return continuation


def read_response_objects(
    database: Database, stored: dict[str, Any], *, private: bool
) -> dict[str, Any]:
    expanded = dict(stored)
    expected_hash = expanded.pop("public_response_hash", None)
    content = _read(database, "attempt_content", expanded.pop("content_ref", None))
    blocks = _read(database, "attempt_reasoning", expanded.pop("reasoning_ref", None))
    if not isinstance(content, dict) or set(content) != {"body", "redaction_rules"}:
        raise RequestIntegrityError()
    if not isinstance(blocks, list) or not blocks or not all(isinstance(b, dict) for b in blocks):
        raise RequestIntegrityError()
    expanded.pop("private_continuation_ref", None)
    expanded.update(
        message={**stored["message"], "content": content["body"]},
        reasoning_blocks=blocks,
        body_redaction_rules=content["redaction_rules"],
        continuation=_public_continuation(stored["continuation"]),
    )
    if fingerprint_json(expanded) != expected_hash:
        raise RequestIntegrityError()
    if private:
        expanded["continuation"] = read_replay_continuation(database, stored)
        return expanded
    return public_response_projection(expanded)
