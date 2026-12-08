# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""Immutable provider invocation ledger contracts."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol, cast

from simple_harness.contracts import (
    CallId,
    FrozenJsonValue,
    JsonValue,
    RequestId,
    RunId,
    canonical_json,
    freeze_json,
    thaw_json,
)
from simple_harness.contracts.messages import ContentBlock, Message, MessageRole
from simple_harness.providers import (
    ProviderRequest,
    ProviderResponse,
    ProviderTarget,
    ProviderToolCall,
    ProviderToolSpec,
    ProviderUsage,
)
from simple_harness.providers.base import (
    ProviderContinuationCapability,
    ProviderContinuationMode,
    ReasoningBlock,
)
from simple_harness.providers.reasoning import project_response, public_content_block, public_text

from .budget import BudgetCharge
from .response_objects import public_response_projection


class ProviderInvocationState(StrEnum):
    CLAIMED = "claimed"
    HANDED_OFF = "handed_off"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


TERMINAL_PROVIDER_INVOCATION_STATES = frozenset(
    {
        ProviderInvocationState.SUCCEEDED,
        ProviderInvocationState.FAILED,
        ProviderInvocationState.UNKNOWN,
    }
)


def _digest(value: JsonValue) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _message_json(message: Message) -> dict[str, JsonValue]:
    return {
        "role": getattr(message.role, "value", str(message.role)),
        "content": (
            message.content
            if isinstance(message.content, str)
            else [block.to_dict() for block in message.content]
        ),
        "name": message.name,
        "call_id": None if message.call_id is None else message.call_id.value,
        "metadata": thaw_json(cast(FrozenJsonValue, message.metadata)),
    }


def provider_request_json(request: ProviderRequest) -> dict[str, JsonValue]:
    return {
        "messages": [_message_json(message) for message in request.messages],
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": thaw_json(cast(FrozenJsonValue, tool.parameters)),
            }
            for tool in request.tools
        ],
        "temperature": request.temperature,
        "max_output_tokens": request.max_output_tokens,
        "metadata": thaw_json(cast(FrozenJsonValue, request.metadata)),
    }


def provider_request_fingerprint(request: ProviderRequest) -> str:
    return _digest(provider_request_json(request))


def provider_request_from_json(request_id: RequestId, value: object) -> ProviderRequest:
    if not isinstance(value, dict):
        raise TypeError("stored Provider request must be an object")
    raw_messages = value.get("messages")
    raw_tools = value.get("tools", [])
    if not isinstance(raw_messages, list) or not isinstance(raw_tools, list):
        raise TypeError("stored Provider request messages/tools are malformed")
    messages = tuple(_message_from_json(item) for item in raw_messages)
    tools: list[ProviderToolSpec] = []
    for item in raw_tools:
        if not isinstance(item, dict):
            raise TypeError("stored Provider tool spec must be an object")
        parameters = item.get("parameters")
        if not isinstance(parameters, dict):
            raise TypeError("stored Provider tool parameters must be an object")
        tools.append(
            ProviderToolSpec(
                str(item["name"]),
                str(item["description"]),
                parameters,
            )
        )
    metadata = value.get("metadata", {})
    if not isinstance(metadata, dict):
        raise TypeError("stored Provider metadata must be an object")
    return ProviderRequest(
        request_id,
        messages,
        tools=tuple(tools),
        temperature=value.get("temperature"),
        max_output_tokens=value.get("max_output_tokens"),
        metadata=metadata,
    )


def provider_invocation_id(run_id: RunId, request_id: RequestId) -> str:
    return _digest(
        {
            "protocol": "simple-harness-provider-invocation-v1",
            "run_id": run_id.value,
            "request_id": request_id.value,
        }
    )


def provider_target_json(target: ProviderTarget) -> dict[str, JsonValue]:
    return {
        "provider_id": target.provider_id,
        "model": target.model,
        "pricing_key": target.pricing_key,
        "endpoint_identity": target.endpoint_identity,
        "adapter_key": target.adapter_key,
    }


def provider_target_digest(target: ProviderTarget) -> str:
    return _digest(provider_target_json(target))


def _durable_public_message_json(
    message: Message,
    capability: ProviderContinuationCapability,
    *,
    allow_empty_text: bool = False,
) -> dict[str, JsonValue]:
    if isinstance(message.content, str):
        content: JsonValue = public_text(message.content, "content", allow_empty=allow_empty_text)
    else:
        public: list[JsonValue] = []
        for block in message.content:
            if block.type not in capability.public_content_types:
                raise ValueError("provider response contains a non-public content block")
            public.append(public_content_block(block))
        content = public
    return {
        "role": getattr(message.role, "value", str(message.role)),
        "content": content,
        "name": message.name,
        "call_id": None if message.call_id is None else message.call_id.value,
        "metadata": {},
    }


def provider_response_json(
    response: ProviderResponse,
    *,
    capability: ProviderContinuationCapability | None = None,
) -> dict[str, JsonValue]:
    """内存中的执行投影。执行库在结算事务内把正文与续接材料编码为引用。"""
    capability = capability or ProviderContinuationCapability()
    if capability.mode is ProviderContinuationMode.REJECT:
        raise ValueError("provider continuation capability is rejected")
    response = project_response(response, capability=capability)
    if (
        capability.mode is ProviderContinuationMode.OPAQUE_REFERENCE
        and response.opaque_continuation_ref is None
        and any(b.completeness in ("complete", "truncated") for b in response.reasoning_blocks)
    ):
        raise ValueError("opaque reasoning continuation requires a public reference")
    return {
        "request_id": response.request_id.value,
        "message": _durable_public_message_json(
            response.message,
            capability,
            allow_empty_text=bool(response.tool_calls),
        ),
        "tool_calls": [
            {
                "call_id": call.call_id.value,
                "name": call.name,
                "arguments": thaw_json(cast(FrozenJsonValue, call.arguments)),
            }
            for call in response.tool_calls
        ],
        "usage": (
            None
            if response.usage is None
            else {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.total_tokens,
                "cache_tokens": response.usage.cache_tokens,
                "reasoning_tokens": response.usage.reasoning_tokens,
            }
        ),
        "model": response.model,
        "finish_reason": response.finish_reason,
        "provider_request_id": response.provider_request_id,
        "continuation": _continuation_json(response, capability),
        "reasoning_blocks": [block.to_json() for block in response.reasoning_blocks],
        "body_redaction_rules": list(response.body_redaction_rules),
    }


def _continuation_json(
    response: ProviderResponse, capability: ProviderContinuationCapability
) -> dict[str, JsonValue]:
    """原始协议材料只进入需要原样续接的私有记录。"""
    value: dict[str, JsonValue] = {
        "schema_version": 1,
        "mode": capability.mode.value,
        "public_content_types": list(capability.public_content_types),
        "capability_fingerprint": capability.fingerprint,
        "opaque_ref": response.opaque_continuation_ref,
    }
    if capability.mode is ProviderContinuationMode.REASONING_REPLAY:
        value["schema_version"] = 2
        value["reasoning_content"] = response.private_reasoning_content
        value["replay_fields"] = response.private_replay_fields
        value["replay_target"] = response.private_replay_target
    return value


def _message_from_json(value: object) -> Message:
    if not isinstance(value, dict):
        raise TypeError("stored provider message must be an object")
    role = value.get("role")
    content = value.get("content")
    name = value.get("name")
    raw_call_id = value.get("call_id")
    metadata = value.get("metadata", {})
    if not isinstance(role, str) or not isinstance(content, (str, list)):
        raise TypeError("stored provider message is malformed")
    normalized_content = (
        content
        if isinstance(content, str)
        else tuple(ContentBlock.from_dict(item) for item in content if isinstance(item, dict))
    )
    if isinstance(content, list) and len(normalized_content) != len(content):
        raise TypeError("stored provider content block is malformed")
    if name is not None and not isinstance(name, str):
        raise ValueError("stored provider message name is malformed")
    if raw_call_id is not None and not isinstance(raw_call_id, str):
        raise ValueError("stored provider message call_id is malformed")
    if not isinstance(metadata, dict):
        raise TypeError("stored provider message metadata is malformed")
    return Message(
        role=MessageRole(role),
        content=normalized_content,
        name=name,
        call_id=None if raw_call_id is None else CallId(raw_call_id),
        metadata=metadata,
    )


def provider_tool_calls_from_json(raw_calls: object) -> tuple[ProviderToolCall, ...]:
    """执行回放和元数据审计共用工具提议校验，审计无需展开回复或私有续接。"""
    if not isinstance(raw_calls, list):
        raise TypeError("stored provider tool calls must be a list")
    calls: list[ProviderToolCall] = []
    for raw_call in raw_calls:
        if not isinstance(raw_call, dict):
            raise TypeError("stored provider tool call must be an object")
        if set(raw_call) != {"call_id", "name", "arguments"}:
            raise ValueError("stored provider tool call fields differ")
        call_id = raw_call.get("call_id")
        name = raw_call.get("name")
        arguments = raw_call.get("arguments")
        if (
            not isinstance(call_id, str)
            or not isinstance(name, str)
            or not isinstance(arguments, dict)
        ):
            raise TypeError("stored provider tool call is malformed")
        calls.append(ProviderToolCall(CallId(call_id), name, arguments))
    return tuple(calls)


def provider_response_from_json(
    value: object,
    *,
    expected_capability: ProviderContinuationCapability | None = None,
    read_objects: Callable[[dict[str, JsonValue]], dict[str, JsonValue]] | None = None,
    allow_legacy_public_response: bool = False,
) -> ProviderResponse:
    if not isinstance(value, dict):
        raise TypeError("stored provider response must be an object")
    public_fields = {
        "request_id",
        "message",
        "tool_calls",
        "usage",
        "model",
        "finish_reason",
        "provider_request_id",
    }
    audited_fields = public_fields | {"reasoning_blocks", "body_redaction_rules"}
    # v1–v3 检查点允许只有公开字段的内联回复；引用损坏不能回退到内联解码。
    inline_public = allow_legacy_public_response and set(value) in (public_fields, audited_fields)
    if read_objects is not None and not inline_public:
        value = cast(dict[str, Any], read_objects(value))
    if not inline_public and set(value) != audited_fields | {"continuation"}:
        raise ValueError("stored provider response fields differ")
    raw_request_id = value.get("request_id")
    raw_calls = value.get("tool_calls", [])
    raw_usage = value.get("usage")
    if not isinstance(raw_request_id, str):
        raise TypeError("stored provider response is malformed")
    calls = provider_tool_calls_from_json(raw_calls)
    usage = None
    if raw_usage is not None:
        if not isinstance(raw_usage, dict):
            raise ValueError("stored provider usage must be an object")
        if set(raw_usage) != {
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cache_tokens",
            "reasoning_tokens",
        }:
            raise ValueError("stored provider usage fields differ")
        usage = ProviderUsage(
            raw_usage.get("input_tokens"),  # type: ignore[arg-type]
            raw_usage.get("output_tokens"),  # type: ignore[arg-type]
            raw_usage.get("total_tokens"),  # type: ignore[arg-type]
            cache_tokens=raw_usage.get("cache_tokens"),
            reasoning_tokens=raw_usage.get("reasoning_tokens"),
        )
    optional_text: list[str | None] = []
    for name in ("model", "finish_reason", "provider_request_id"):
        item = value.get(name)
        if item is not None and not isinstance(item, str):
            raise ValueError(f"stored provider {name} is malformed")
        optional_text.append(item)
    continuation = value.get("continuation")
    if inline_public:
        continuation = {
            "schema_version": 1,
            "mode": ProviderContinuationMode.REASONING_DISABLED.value,
            "public_content_types": list(ProviderContinuationCapability().public_content_types),
            "capability_fingerprint": ProviderContinuationCapability().fingerprint,
            "opaque_ref": None,
        }
    if not isinstance(continuation, dict):
        raise ValueError("stored provider continuation must be an object")
    continuation_schema = continuation.get("schema_version")
    if (
        isinstance(continuation_schema, bool)
        or not isinstance(continuation_schema, int)
        or continuation_schema not in (1, 2)
    ):
        raise ValueError("unsupported provider continuation schema")
    base_fields = {
        "schema_version",
        "mode",
        "public_content_types",
        "capability_fingerprint",
        "opaque_ref",
    }
    if set(continuation) != (
        base_fields
        if continuation_schema == 1
        else base_fields | {"reasoning_content", "replay_fields", "replay_target"}
    ):
        raise ValueError("stored provider continuation fields differ")
    if continuation_schema == 2 and (
        continuation.get("mode") != ProviderContinuationMode.REASONING_REPLAY.value
    ):
        raise ValueError("stored private reasoning is forbidden for continuation mode")
    reasoning_content = continuation.get("reasoning_content")
    if reasoning_content is not None and not isinstance(reasoning_content, str):
        raise ValueError("stored private reasoning is malformed")
    replay_fields = continuation.get("replay_fields")
    replay_target = continuation.get("replay_target")
    if any(v is not None and not isinstance(v, str) for v in (replay_fields, replay_target)):
        raise ValueError("stored private replay material is malformed")
    raw_types = continuation.get("public_content_types")
    if not isinstance(raw_types, list) or not all(isinstance(item, str) for item in raw_types):
        raise TypeError("stored provider public content types are malformed")
    capability = ProviderContinuationCapability(
        ProviderContinuationMode(str(continuation.get("mode"))),
        tuple(raw_types),
    )
    if continuation.get("capability_fingerprint") != capability.fingerprint:
        raise ValueError("stored provider continuation capability hash differs")
    if (
        expected_capability is not None
        and capability.fingerprint != expected_capability.fingerprint
    ):
        raise ValueError("stored Provider response uses another continuation capability")
    opaque_ref = continuation.get("opaque_ref")
    if opaque_ref is not None and not isinstance(opaque_ref, str):
        raise ValueError("stored opaque continuation ref is malformed")
    if capability.mode is not ProviderContinuationMode.OPAQUE_REFERENCE and opaque_ref is not None:
        raise ValueError("stored opaque ref is forbidden for continuation mode")
    message_value = value.get("message")
    if not isinstance(message_value, dict) or set(message_value) != {
        "role",
        "content",
        "name",
        "call_id",
        "metadata",
    }:
        raise ValueError("stored public provider message fields differ")
    metadata = message_value.get("metadata")
    if metadata != {}:
        raise ValueError("stored public provider message metadata must be empty")
    message = _message_from_json(message_value)
    if message.role is not MessageRole.ASSISTANT:
        raise ValueError("stored provider response message must be assistant public content")
    if isinstance(message.content, str):
        public_text(message.content, "content", allow_empty=bool(calls))
    else:
        for block in message.content:
            if block.type not in capability.public_content_types:
                raise ValueError("stored provider response contains a non-public content block")
            if public_content_block(block) != block.to_dict():
                raise ValueError("stored provider public content projection differs")
    lacks_audit_fields = inline_public and "reasoning_blocks" not in value
    raw_blocks = value.get("reasoning_blocks", [])
    rules = value.get("body_redaction_rules", [])
    if not isinstance(raw_blocks, list) or (not raw_blocks and not lacks_audit_fields):
        raise ValueError("stored reasoning blocks are malformed")
    if not isinstance(rules, list) or not all(isinstance(v, str) for v in rules):
        raise ValueError("stored redaction rules are malformed")
    blocks = tuple(ReasoningBlock.from_json(block) for block in raw_blocks)
    texts = [b.content for b in blocks if b.format == "text" and b.content is not None]
    response = ProviderResponse(
        request_id=RequestId(raw_request_id),
        message=message,
        tool_calls=calls,
        usage=usage,
        model=optional_text[0],
        finish_reason=optional_text[1],
        provider_request_id=optional_text[2],
        opaque_continuation_ref=opaque_ref,
        reasoning_content="".join(texts) if texts else None,
        reasoning_blocks=blocks,
        body_redaction_rules=tuple(rules),
        private_reasoning_content=reasoning_content,
        private_replay_fields=replay_fields,
        private_replay_target=replay_target,
    )
    if lacks_audit_fields:
        return project_response(response, capability=capability)
    return response._mark_projected()


class _RequestReader(Protocol):
    def read_provider_request(self, ref: str, fingerprint: str, /) -> dict[str, JsonValue]: ...

    def read_request_max_output_tokens(self, ref: str, fingerprint: str, /) -> int | None: ...

    def read_public_provider_response(
        self, stored: dict[str, JsonValue], /
    ) -> dict[str, JsonValue]: ...


@dataclass(frozen=True, slots=True)
class ProviderInvocationRecord:
    invocation_id: str
    run_id: RunId
    request_id: RequestId
    state: ProviderInvocationState
    request_fingerprint: str
    target: ProviderTarget
    target_digest: str
    estimator_snapshot: object | None
    estimator_digest: str | None
    budget_charge: BudgetCharge
    response_snapshot: object | None
    usage_json: object | None
    error_code: str | None
    claimed_at: float
    handed_off_at: float | None
    settled_at: float | None
    version: int
    request_ref: str
    handoff_attempt: int = 0
    rehandoff_count: int = 0
    _request_reader: _RequestReader | None = field(default=None, repr=False, compare=False)
    engine_turn_id: str | None = None
    _public_response: FrozenJsonValue = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", ProviderInvocationState(self.state))
        for name in ("invocation_id", "request_ref", "request_fingerprint", "target_digest"):
            value = getattr(self, name)
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ValueError(f"{name} must be lowercase SHA-256")
        if not isinstance(self.run_id, RunId) or not isinstance(self.request_id, RequestId):
            raise TypeError("run_id and request_id must use typed identities")
        if not isinstance(self.target, ProviderTarget):
            raise TypeError("target must use ProviderTarget")
        if self.target_digest != provider_target_digest(self.target):
            raise ValueError("target_digest does not match target")
        if (self.estimator_snapshot is None) != (self.estimator_digest is None):
            raise ValueError("estimator snapshot and digest must be paired")
        if self.estimator_snapshot is not None:
            estimator_snapshot = thaw_json(cast(FrozenJsonValue, self.estimator_snapshot))
            if self.estimator_digest != _digest(estimator_snapshot):
                raise ValueError("estimator_digest does not match snapshot")
            object.__setattr__(self, "estimator_snapshot", freeze_json(estimator_snapshot))
        if self.version < 1 or isinstance(self.version, bool):
            raise ValueError("version must be a positive integer")
        for name in ("handoff_attempt", "rehandoff_count"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.rehandoff_count > 1 or self.rehandoff_count > self.handoff_attempt:
            raise ValueError("invalid Provider re-handoff counters")
        if self.claimed_at < 0:
            raise ValueError("claimed_at must be non-negative")
        if self.response_snapshot is not None:
            object.__setattr__(
                self,
                "response_snapshot",
                freeze_json(thaw_json(cast(FrozenJsonValue, self.response_snapshot))),
            )
        if self.usage_json is not None:
            object.__setattr__(
                self,
                "usage_json",
                freeze_json(thaw_json(cast(FrozenJsonValue, self.usage_json))),
            )

    @property
    def response_json(self) -> FrozenJsonValue:
        """宿主按需取得冻结的公开回复；状态、计费及元数据审计无需装载正文。"""
        if self.response_snapshot is None or self._public_response is not None:
            return self._public_response
        snapshot = thaw_json(cast(FrozenJsonValue, self.response_snapshot))
        if not isinstance(snapshot, dict):
            raise TypeError("provider response snapshot must be an object")
        if "content_ref" in snapshot:
            if self._request_reader is None:
                raise ValueError("provider invocation is not bound to a response store")
            public = self._request_reader.read_public_provider_response(snapshot)
        else:
            public = public_response_projection(snapshot)
        result = freeze_json(public)
        object.__setattr__(self, "_public_response", result)
        return result

    @property
    def request_json(self) -> FrozenJsonValue:
        """宿主按需读取冻结投影，普通状态查询无需载入消息正文。"""
        if self._request_reader is None:
            raise ValueError("provider invocation is not bound to a request store")
        return freeze_json(
            self._request_reader.read_provider_request(self.request_ref, self.request_fingerprint)
        )

    @property
    def request_max_output_tokens(self) -> int | None:
        if self._request_reader is None:
            raise ValueError("provider invocation is not bound to a request store")
        return self._request_reader.read_request_max_output_tokens(
            self.request_ref, self.request_fingerprint
        )

    @classmethod
    def claimed(
        cls,
        *,
        invocation_id: str,
        run_id: RunId,
        request_id: RequestId,
        request_fingerprint: str,
        target: ProviderTarget,
        estimator_snapshot: JsonValue | None,
        estimator_digest: str | None,
        reservation: BudgetCharge,
        claimed_at: float,
        request_ref: str,
        engine_turn_id: str | None = None,
    ) -> ProviderInvocationRecord:
        return cls(
            invocation_id,
            run_id,
            request_id,
            ProviderInvocationState.CLAIMED,
            request_fingerprint,
            target,
            provider_target_digest(target),
            estimator_snapshot,
            estimator_digest,
            reservation,
            None,
            {"budget": reservation.to_json()},
            None,
            claimed_at,
            None,
            None,
            1,
            request_ref,
            engine_turn_id=engine_turn_id,
        )

    def _expect(self, state: ProviderInvocationState, expected_version: int) -> None:
        if self.version != expected_version:
            raise ValueError("stale provider invocation version")
        if self.state is not state:
            raise ValueError(f"provider invocation is {self.state.value}, expected {state.value}")

    def hand_off(self, *, at: float, expected_version: int) -> ProviderInvocationRecord:
        self._expect(ProviderInvocationState.CLAIMED, expected_version)
        return replace(
            self,
            state=ProviderInvocationState.HANDED_OFF,
            handed_off_at=at,
            handoff_attempt=self.handoff_attempt + 1,
            version=self.version + 1,
        )

    def settle_succeeded(
        self,
        *,
        response_json: object,
        usage_json: object,
        at: float,
        expected_version: int,
        budget_charge: BudgetCharge | None = None,
    ) -> ProviderInvocationRecord:
        self._expect(ProviderInvocationState.HANDED_OFF, expected_version)
        return replace(
            self,
            state=ProviderInvocationState.SUCCEEDED,
            response_snapshot=response_json,
            usage_json=usage_json,
            budget_charge=self.budget_charge if budget_charge is None else budget_charge,
            settled_at=at,
            version=self.version + 1,
        )

    def settle_failed(
        self, *, error_code: str, at: float, expected_version: int
    ) -> ProviderInvocationRecord:
        self._expect(ProviderInvocationState.HANDED_OFF, expected_version)
        return replace(
            self,
            state=ProviderInvocationState.FAILED,
            error_code=error_code,
            usage_json={"budget": self.budget_charge.to_json()},
            settled_at=at,
            version=self.version + 1,
        )

    def settle_unknown(
        self, *, error_code: str, at: float, expected_version: int
    ) -> ProviderInvocationRecord:
        self._expect(ProviderInvocationState.HANDED_OFF, expected_version)
        charge = BudgetCharge.unknown()
        return replace(
            self,
            state=ProviderInvocationState.UNKNOWN,
            error_code=error_code,
            budget_charge=charge,
            usage_json={"budget": charge.to_json()},
            settled_at=at,
            version=self.version + 1,
        )


__all__ = (
    "TERMINAL_PROVIDER_INVOCATION_STATES",
    "ProviderInvocationRecord",
    "ProviderInvocationState",
    "provider_invocation_id",
    "provider_request_fingerprint",
    "provider_request_from_json",
    "provider_request_json",
    "provider_response_from_json",
    "provider_response_json",
    "provider_target_digest",
    "provider_target_json",
)
