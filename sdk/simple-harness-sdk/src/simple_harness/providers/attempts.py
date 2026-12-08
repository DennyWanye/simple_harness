# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""把逻辑交接绑定到当前调用上下文，只在叶子真正出站时写物理尝试。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from .base import CancelToken, ProviderRequest, ProviderResponse, ProviderTarget, ReasoningBlock
from .errors import ProviderError, ProviderProtocolError
from .reasoning import project_response, request_for_replay_target
from .redaction import SecretRedactor
from .stream_parts import StreamPart, StreamPartsWriter

if TYPE_CHECKING:
    from simple_harness.runtime.ports import ProviderPort


class ResponseProjectionError(ProviderProtocolError):
    """携带计费所需的原回复，由协调器沿用结构校验失败的结算。"""

    def __init__(self, response: ProviderResponse, cause: Exception) -> None:
        super().__init__(private_cause=cause)
        self.response = response


@dataclass(frozen=True)
class _Invocation:
    writer: Any
    target: ProviderTarget
    run_id: str
    invocation_id: str
    handoff_attempt: int
    clock: Callable[[], float]
    redactor: SecretRedactor


@dataclass
class _Leaf:
    fallback_from: int | None
    requested_model: str | None
    attempt_id: int | None = None


_invocation: ContextVar[_Invocation | None] = ContextVar("provider_invocation", default=None)
_leaf: ContextVar[_Leaf | None] = ContextVar("provider_leaf", default=None)
_last: ContextVar[int | None] = ContextVar("last_provider_attempt_id", default=None)


@contextmanager
def bind_attempt_writer(
    writer: Any,
    target: ProviderTarget,
    run_id: str,
    invocation_id: str,
    handoff_attempt: int,
    clock: Callable[[], float],
    redactor: SecretRedactor | None,
    *,
    request: ProviderRequest | None = None,
) -> Iterator[None]:
    redactor = redactor or SecretRedactor()
    token = _invocation.set(
        _Invocation(writer, target, run_id, invocation_id, handoff_attempt, clock, redactor)
    )
    previous = _last.set(None)
    try:
        # 历史工具消息只有原始 call_id；从同 Run 的效果绑定恢复输入凭据，执行请求仍原样发送。
        source = getattr(writer, "tool_inputs_for_messages", None)
        ids = (
            {
                m.call_id.value
                for m in request.messages
                if m.role == "tool" and m.call_id is not None
            }
            if request is not None
            else set()
        )
        inputs = source(run_id, ids) if ids and source is not None else ()
        with redactor.deployment_scope(), SecretRedactor.from_inputs(inputs).deployment_scope():
            yield
    finally:
        _last.reset(previous)
        _invocation.reset(token)


def attempt_run_key(default_run_id: str) -> tuple[object, str]:
    scope = _invocation.get()
    if scope is None:
        return None, default_run_id
    database = getattr(scope.writer, "database", None)
    return getattr(database, "path", id(scope.writer)), scope.run_id


def current_handoff_record():
    # 无外部 guard 的 Agent 在 SDK 交接之后才等线路槽；从调用作用域取得确切交接编号。
    scope = _invocation.get()
    if scope is None:
        return None
    return scope.writer.read_provider_invocation(scope.invocation_id)


def last_attempt_id() -> int | None:
    return _last.get()


class PhysicalAttempt:
    """本次叶子出站的上下文，在公开错误缩减前接收可用的协议信息。"""

    def __init__(self, redactor: SecretRedactor) -> None:
        self.streamed = False
        self.commit_stream_parts: Callable[[list[StreamPart]], None] | None = None
        self.redactor = redactor
        self.status: int | None = None
        self.request_id: str | None = None
        self.reported_model: str | None = None
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None
        self.stage = "provider"
        self.raw_error: dict[str, Any] = {}
        self.response: ProviderResponse | None = None
        self.reasoning_on_error: list[dict[str, Any]] | None = None

    def open_stream(self) -> StreamPartsWriter:
        return StreamPartsWriter(self.commit_stream_parts)

    def observe_payload(self, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        if isinstance(model := payload.get("model"), str):
            self.reported_model = self.redactor.text(model)
        if self.request_id is None and isinstance(request_id := payload.get("id"), str):
            self.request_id = self.redactor.text(request_id)
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            if isinstance(reason := choices[0].get("finish_reason"), str):
                self.finish_reason = self.redactor.text(reason)

    def observe_body(self, body: str, *, stage: str) -> None:
        self.stage = stage
        text, rules = self.redactor.error_body(body)
        self.raw_error.update(response_body=text, body_redaction_rules=rules)

    def observe_protocol_error(self, error: BaseException) -> None:
        # 仅本 SDK 的解析器可提供已处理的错误前缀。
        self.response = getattr(error, "audit_response", None)
        self.reasoning_on_error = getattr(error, "audit_reasoning_blocks", None)

    def observe_error(self, error: BaseException, *, stage: str) -> None:
        self.stage = stage
        message, rules = self.redactor.error_body(str(error))
        self.raw_error.update(
            exception_type=type(error).__name__, message=message, redaction_rules=rules
        )
        cause = error.__cause__ or getattr(error, "_private_cause", None)
        if cause is None and not error.__suppress_context__:
            cause = error.__context__
        if cause is not None:
            cause_message, cause_rules = self.redactor.error_body(str(cause))
            self.raw_error["cause"] = {
                "exception_type": type(cause).__name__,
                "message": cause_message,
                "redaction_rules": cause_rules,
            }

    def finish(self, scope: _Invocation, attempt_id: int, error: BaseException | None) -> None:
        response = self.response
        content = None
        failure = None
        if error is not None:
            if "exception_type" not in self.raw_error:
                self.observe_error(error, stage=self.stage)
            status = self.status or getattr(error, "status_code", None)
            provider_request_id = getattr(error, "provider_request_id", None)
            if self.request_id is None and isinstance(provider_request_id, str):
                self.request_id = self.redactor.text(provider_request_id)
            failure = {
                **self.raw_error,
                "stage": self.stage,
                "code": self.redactor.text(error.code)
                if isinstance(error, ProviderError)
                else None,
                "status_code": status if type(status) is int else None,
                "provider_request_id": self.request_id,
            }
            detail = getattr(error, "detail", None)
            if isinstance(detail, Mapping) and isinstance(detail.get("usage"), dict):
                observed = detail["usage"]
                self.usage = {
                    key: value if type(value := observed.get(key)) is int and value >= 0 else None
                    for key in (
                        "input_tokens",
                        "output_tokens",
                        "total_tokens",
                        "cache_tokens",
                        "reasoning_tokens",
                    )
                }
            reasoning = self.reasoning_on_error or [
                ReasoningBlock(
                    "unrecognized", "unavailable", None, None, 0, reason=self.stage
                ).to_json()
            ]
        else:
            if response is None:
                raise RuntimeError("provider attempt ended without a response")
            self.usage = None if response.usage is None else asdict(response.usage)
        if response is not None:
            response = project_response(response, redactor=self.redactor)
            reasoning = [block.to_json() for block in response.reasoning_blocks]
            content = {
                "body": response.message.to_dict()["content"],
                "redaction_rules": list(response.body_redaction_rules),
            }
        metadata = dict(
            reported_model=self.reported_model,
            provider_request_id=self.request_id,
            finish_reason=self.finish_reason,
            usage=self.usage,
            finished_at=scope.clock(),
            partial_reason=self.stage
            if self.streamed and error is not None and self.stage != "http_status"
            else None,
        )
        try:
            scope.writer.finish_provider_attempt(
                attempt_id,
                **metadata,
                content=content,
                reasoning=reasoning,
                error=failure,
            )
        except (OSError, sqlite3.OperationalError) as write_error:
            # 大对象卷可能单独写满。数据库仍可写时，保住用量与缺失原因，避免重复出站。
            storage_error = {
                "stage": "persist_attempt",
                "code": "audit_storage_error",
                "exception_type": type(write_error).__name__,
                "provider_stage": self.stage if error else None,
                "provider_code": failure["code"] if failure else None,
                "status_code": self.status,
                "provider_request_id": self.request_id,
            }
            missing = ReasoningBlock(
                "unrecognized", "unavailable", None, None, 0, reason="disk_failure"
            )
            if self.streamed and error is None:
                metadata["partial_reason"] = "disk_failure"
            scope.writer.finish_provider_attempt(
                attempt_id,
                **metadata,
                content=None,
                reasoning=[missing.to_json()],
                error=storage_error,
                provider_succeeded=error is None,
            )


@contextmanager
def physical_attempt(
    target: ProviderTarget | None,
    *,
    wire_body: dict[str, Any] | None = None,
    sdk_request: ProviderRequest | None = None,
    redactor: SecretRedactor,
    requested_model: str | None = None,
) -> Iterator[PhysicalAttempt]:
    observation = PhysicalAttempt(redactor)
    observation.streamed = wire_body is not None and wire_body.get("stream") is True
    scope = _invocation.get()
    if scope is None:
        yield observation
        return
    target = target or scope.target
    sdk_body = None
    if sdk_request is not None:
        from simple_harness.execution.provider_invocations import provider_request_json

        sdk_body = provider_request_json(sdk_request)
    request_body = wire_body if wire_body is not None else sdk_body
    # 消息里可能带认证原参；tools 里的 JSON Schema 只描述参数类型。
    messages = request_body.get("messages", []) if isinstance(request_body, dict) else []
    with SecretRedactor.from_inputs(messages).deployment_scope():
        safe_body, rules = redactor.value_with_rules(
            request_body, audit_text=True, preserve_opaque=True, tool_schemas=True
        )
    leaf = _leaf.get()
    attempt_id = scope.writer.start_provider_attempt(
        scope.invocation_id,
        scope.handoff_attempt,
        target=redactor.value(asdict(target)),
        requested_model=redactor.text(requested_model or target.model),
        visibility="wire" if wire_body is not None else "sdk_boundary",
        wire_body=safe_body if wire_body is not None else None,
        sdk_body=safe_body if sdk_request is not None else None,
        redaction_rules=rules,
        fallback_from=leaf.fallback_from if leaf is not None else None,
        started_at=scope.clock(),
    )
    if observation.streamed:
        observation.commit_stream_parts = lambda parts: scope.writer.append_stream_parts(
            attempt_id, parts
        )
    if leaf is not None:
        leaf.attempt_id = attempt_id
    try:
        yield observation
    except BaseException as error:
        observation.finish(scope, attempt_id, error)
        raise
    else:
        observation.finish(scope, attempt_id, None)


async def invoke_provider(
    provider: ProviderPort,
    request: ProviderRequest,
    *,
    cancel: CancelToken,
    fallback_from: int | None = None,
    requested_model: str | None = None,
) -> ProviderResponse:
    # 组合提供方只选择路线。叶子自己在序列化完成后绑定 wire；扩展提供方默认记录 SDK 边界。
    parent = _leaf.get()
    leaf = _Leaf(
        fallback_from if fallback_from is not None or parent is None else parent.fallback_from,
        requested_model or (parent.requested_model if parent is not None else None),
    )
    token = _leaf.set(leaf)
    try:
        if getattr(provider, "manages_provider_attempts", False):
            return await provider.invoke(request, cancel=cancel)
        scope = _invocation.get()
        redactor = scope.redactor if scope is not None else SecretRedactor()
        target = getattr(provider, "target", None)
        if not isinstance(target, ProviderTarget):
            target = scope.target if scope is not None else None
            if target is not None and leaf.requested_model is not None:
                target = replace(target, model=leaf.requested_model)
        request = request_for_replay_target(request, target)
        with physical_attempt(
            target, sdk_request=request, redactor=redactor, requested_model=requested_model
        ) as attempt:
            response = await provider.invoke(request, cancel=cancel)
            if response.model is not None:
                attempt.reported_model = redactor.text(response.model)
            if response.provider_request_id is not None:
                attempt.request_id = redactor.text(response.provider_request_id)
            if response.finish_reason is not None:
                attempt.finish_reason = redactor.text(response.finish_reason)
            if response.usage is not None:
                attempt.usage = asdict(response.usage)
            try:
                response = project_response(
                    response,
                    capability=getattr(provider, "continuation_capability", None),
                    redactor=redactor,
                    target=target,
                )
            except (ValueError, ProviderProtocolError) as exc:
                attempt.observe_protocol_error(exc)
                attempt.observe_error(exc, stage="project_response")
                raise ResponseProjectionError(response, exc) from exc
            attempt.response = response
            return response
    finally:
        if parent is not None:
            parent.attempt_id = leaf.attempt_id
        _leaf.reset(token)
        _last.set(leaf.attempt_id)
