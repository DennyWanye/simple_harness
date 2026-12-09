# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""按 SSE 事件识别回复通道，在协议封口前交出已解码的公开片段。"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from typing import Any

from simple_harness.contracts import RequestId

from .base import ProviderContinuationCapability, ProviderResponse, ProviderTarget
from .errors import ProviderProtocolError
from .reasoning import REASONING_FIELDS
from .redaction import SecretRedactor, StreamRedactor
from .stream_projection import Part, StreamProjection, protocol_limit

#: Memory bound on what one response may make this process hold: the data lines of one
#: event while it is being assembled, and the text kept from the whole stream (content,
#: reasoning, tool arguments).  Transport bytes that are not retained are not counted:
#: 2026-10-10 parse 局，思考每个 token 一个 SSE 事件、每个约 230 字节，原来按原始字节累计到
#: 16 MiB 就拒绝，约 3.5 万个思考 token 的调用一律在 4 分钟左右"回复无法解析"，而留在内存里的
#: 文字只有几百 KB。上限不变，改成只数留下来的。
RETAINED_LIMIT = 16 * 1024 * 1024


def _reject(reason: str) -> ProviderProtocolError:
    """Name the rule the stream broke (no response content), so the record says why."""

    return ProviderProtocolError(public_message=f"invalid chat stream: {reason}")


def _billed(usage: Any) -> bool:
    """A usage object that states a charge: any positive token count."""

    return isinstance(usage, dict) and any(type(v) is int and v > 0 for v in usage.values())


def _placeholder(value: dict[str, Any]) -> bool:
    """A chunk with no content, no tool-call delta, no finish and no billing."""

    if _billed(value.get("usage")):
        return False
    choices = value.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish not in (None, ""):
        return False
    delta = choice.get("delta")
    if delta is None:
        return True
    if not isinstance(delta, dict):
        return False
    return (
        not delta.get("content")
        and not delta.get("tool_calls")
        and not any(delta.get(name) for name in REASONING_FIELDS)
    )


class ChatStream:
    """Single-choice deltas, with an explicit finish and transport terminator.

    The adapter still returns exactly one ProviderResponse. Reasoning deltas and
    SSE keepalives are consumed without being presented as assistant content.
    """

    def __init__(
        self,
        *,
        on_content: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        redactor: SecretRedactor | None = None,
        capture_parts: bool = False,
    ) -> None:
        self._projection = StreamProjection(
            redactor or SecretRedactor(), on_content, capture_parts, on_reasoning
        )
        self.content = self._projection.body
        self.reasoning = io.StringIO()
        self._projection.raw_strings["reasoning_content"] = self.reasoning
        self.tools: dict[int, dict[str, Any]] = {}
        self.identity: dict[str, str] = {}
        self.usage: Any = None
        self.finish: str | None = None
        self.done = False
        self._data: list[str] = []
        self._event_error = False
        self._pending = 0  # bytes buffered for the event being assembled
        self._retained = 0  # bytes of text kept from the whole stream

    def line(self, line: str) -> None:
        if not line:
            if self._data or self._event_error:
                data, self._data, self._pending = "\n".join(self._data), [], 0
                frame_error, self._event_error = self._event_error, False
                try:
                    self._event(data, frame_error)
                except ProviderProtocolError as error:
                    if getattr(error, "stream_reason", None) != "local_protocol_limit":
                        self._error(data, interrupted=True)
                    raise
        elif line.startswith("event:"):
            self._event_error = line[6:].strip() == "error"
        elif line.startswith("data:"):
            self._pending += len(line.encode("utf-8"))
            if self._pending > RETAINED_LIMIT:
                raise protocol_limit("one event larger than the memory bound")
            self._data.append(line[5:].removeprefix(" "))

    def _keep(self, text: str) -> None:
        try:
            self._retained += len(text.encode("utf-8"))
        except UnicodeEncodeError:
            raise _reject("delta contains invalid Unicode") from None
        if self._retained > RETAINED_LIMIT:
            raise protocol_limit("retained text larger than the memory bound")

    def _usage(self, usage: Any) -> None:
        if usage is not None and not _billed(usage):
            usage = None  # an all-zero usage is a placeholder, never a billing statement
        if usage is not None:
            if self.usage is not None and self.usage != usage:
                self.usage = None  # contradictory billing must remain unknown
                raise _reject("contradictory usage statements")
            self.usage = usage
            if not self._projection.capture:
                return
            safe, hits = self._projection.redactor.value_with_rules(usage)
            rules = tuple(sorted({name for names in hits.values() for name in names}))
            self._projection.emit(
                "usage", "usage", 0, json.dumps(safe, separators=(",", ":")), rules
            )

    def _event(self, data: str, frame_error: bool) -> None:
        if self.done:
            raise _reject("event after [DONE]")
        if data == "[DONE]" and not frame_error:
            if self.finish is None:
                raise _reject("[DONE] without a finish_reason")
            self._projection.flush()
            self._projection.emit("done", "data", 0, data)
            self.done = True
            return
        try:
            value = json.loads(data)
        except (ValueError, RecursionError):
            raise _reject("event is not JSON") from None
        if not isinstance(value, dict):
            raise _reject("event is not an object")
        if frame_error or "error" in value:
            self._usage(value.get("usage"))
            raise _reject("event carries an error object")
        self._usage(value.get("usage"))
        if _placeholder(value):
            # Some compatible relays open the stream with an empty delta under a
            # provisional id and repeat a 0/0/0 usage on every delta.  Such a chunk
            # carries nothing, so it pins neither the response identity nor billing.
            return
        # 一次 HTTP 响应就是一次回复：id 只是标签，按第一次出现的记账（有的中转把正文片段改挂
        # 临时 id、与真 id 交替出现）；模型名换了才说明串了别的回复。
        for name in ("id", "model"):
            part = value.get(name)
            if part is None:
                continue
            if not isinstance(part, str):
                raise _reject(f"{name} is not a string")
            if name == "model" and self.identity.get(name, part) != part:
                raise _reject("model changed")
            self.identity.setdefault(name, part)
        choices = value.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise _reject("choices is not a list of at most one")
        if not choices:  # OpenAI's trailing usage-only chunk
            return
        choice = choices[0]
        if (
            not isinstance(choice, dict)
            or type(choice.get("index")) is not int
            or choice["index"] != 0
        ):
            raise _reject("choice is not index 0")
        delta = choice.get("delta")
        if not isinstance(delta, dict) or delta.get("role") not in (None, "assistant"):
            raise _reject("delta is not an assistant delta")
        content, calls = delta.get("content"), delta.get("tool_calls")
        if self.finish is not None and (
            content or calls or any(delta.get(k) for k in REASONING_FIELDS)
        ):
            raise _reject("content after finish_reason")
        for name, value_part in delta.items():
            if name not in (*REASONING_FIELDS, "content") or value_part is None:
                continue
            if name == "content" and isinstance(value_part, str):
                self._keep(value_part)
                self._projection.text("body", "delta.content", 0, value_part)
                continue
            if name == "content" and not isinstance(value_part, list):
                raise _reject("content is not a string or block list")
            self._keep(
                value_part
                if isinstance(value_part, str)
                else json.dumps(value_part, ensure_ascii=False)
            )
            duplicated = delta.get("reasoning") == delta.get("reasoning_content")
            if name == "reasoning" and duplicated:
                # 别名原值仍供同一提供方回放，公开思考只经过一个出口。
                self._projection.reasoning(name, value_part, private_only=True)
                continue
            alias = "delta.reasoning" if name == "reasoning_content" and duplicated else None
            self._projection.reasoning(name, value_part, alias=alias)
        if calls is not None:
            if not isinstance(calls, list):
                raise _reject("tool_calls is not a list")
            for call in calls:
                self._tool(call)
        finish = choice.get("finish_reason")
        # Some compatible relays emit an empty string on intermediate deltas.
        # It carries no terminal meaning; [DONE] still requires a real finish.
        if finish == "":
            finish = None
        if finish is not None:
            if not isinstance(finish, str) or not finish or self.finish is not None:
                raise _reject("finish_reason repeated or not a string")
            self._projection.flush()
            self.finish = finish
            clean, rules = self._projection.redactor.text_with_rules(finish)
            self._projection.emit("finish", "choices[0].finish_reason", 0, clean, rules)

    def _tool(self, delta: Any) -> None:
        if not isinstance(delta, dict):
            raise _reject("tool call delta is not an object")
        index = delta.get("index")
        if type(index) is not int or not 0 <= index < 128:
            raise _reject("tool call index missing or out of range")
        call = self.tools.setdefault(index, {"function": {"name": "", "arguments": ""}})
        for name in ("id", "type"):
            value = delta.get(name)
            if value is not None:
                if not isinstance(value, str) or (name in call and call[name] != value):
                    raise _reject(f"tool call {name} changed or is not a string")
                if name not in call:
                    self._keep(value)  # ids are kept text too
                call[name] = value
        function = delta.get("function")
        if function is not None:
            if not isinstance(function, dict):
                raise _reject("tool call function is not an object")
            for name in ("name", "arguments"):
                value = function.get(name)
                if value is not None:
                    if not isinstance(value, str):
                        raise _reject(f"tool call function {name} is not a string")
                    self._keep(value)
                    call["function"][name] += value
                    if name == "arguments":
                        self._projection.text(
                            "tool_arguments",
                            f"delta.tool_calls[{index}].function.arguments",
                            index,
                            value,
                        )

    def _error(self, data: str, *, interrupted: bool = False) -> None:
        text, hits = self._projection.redactor.error_body(data)
        rules = {name for names in hits.values() for name in names}
        if interrupted:
            scanner = StreamRedactor(self._projection.redactor)
            prefix, names = scanner.feed(text)
            tail, tail_rules = scanner.finish(interrupted=True)
            text = prefix + tail
            rules.update((*names, *tail_rules))
        self._projection.emit("error", "data", 0, text, tuple(sorted(rules)))

    def take_parts(self) -> list[Part]:
        parts, self._projection.parts = self._projection.parts, []
        return parts

    def end_parts(self, tail: str = "") -> None:
        self._projection.flush(interrupted=not self.done)
        if tail or self._data:
            self._error("\n".join([*self._data, tail]).rstrip("\n"), interrupted=True)
            self._data.clear()

    def projected_response(
        self,
        request_id: RequestId,
        capability: ProviderContinuationCapability,
        target: ProviderTarget,
    ) -> ProviderResponse:
        return self._projection.response(request_id, self.finish, capability, target)

    def payload(self) -> dict[str, Any]:
        if not self.done:
            raise _reject("stream ended without [DONE]")
        if self._data:
            raise _reject("stream ended inside an event")
        if set(self.tools) != set(range(len(self.tools))):
            raise _reject("tool call indexes are not contiguous")
        return {
            **self.identity,
            "usage": self.usage,
            "choices": [
                {
                    "finish_reason": self.finish,
                    "message": {
                        "role": "assistant",
                        "content": self.content.getvalue(),
                        "tool_calls": [self.tools[i] for i in sorted(self.tools)],
                        **(
                            {"reasoning_content": self.reasoning.getvalue()}
                            if self.reasoning.tell()
                            else {}
                        ),
                    },
                }
            ],
        }
