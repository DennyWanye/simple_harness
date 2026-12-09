# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""在 SSE delta 出口区分执行原值、公开预览和分段证据。"""

from __future__ import annotations

import io
import json
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from os.path import commonprefix
from typing import Any

from simple_harness.contracts import ContentBlock, Message, RequestId

from .base import (
    MAX_REASONING_BYTES,
    ProviderContinuationCapability,
    ProviderContinuationMode,
    ProviderResponse,
    ProviderTarget,
    ReasoningBlock,
)
from .errors import ProviderProtocolError
from .reasoning import is_reasoning_type, reasoning_fragments, replay_target_id
from .redaction import SecretRedactor, StreamRedactor

logger = logging.getLogger(__name__)

Part = tuple[str, str, int, str, tuple[str, ...]]


def protocol_limit(reason: str) -> ProviderProtocolError:
    error = ProviderProtocolError(public_message=f"invalid chat stream: {reason}")
    error.stream_reason = "local_protocol_limit"  # type: ignore[attr-defined]
    return error


@dataclass
class _Block:
    info: ReasoningBlock
    index: int
    text: io.StringIO = field(default_factory=io.StringIO)
    rules: set[str] = field(default_factory=set)


class StreamProjection:
    def __init__(
        self,
        redactor: SecretRedactor,
        preview: Callable[[str], None] | None,
        capture: bool,
        reasoning_preview: Callable[[str], None] | None = None,
    ) -> None:
        self.redactor = redactor
        self.preview = preview
        self.reasoning_preview = reasoning_preview
        self.capture = capture
        self.parts: list[Part] = []
        self.body = io.StringIO()
        self.body_rules: set[str] = set()
        self.visible: dict[str, tuple[str, io.StringIO]] = {}
        self.held: dict[str, deque[tuple[str, int, int]]] = {}
        self.blocks: list[_Block] = []
        self.filters: dict[tuple[str, int], StreamRedactor] = {}
        self.sources: dict[tuple[str, int], tuple[str, int]] = {}
        self.raw_strings: dict[str, io.StringIO] = {}
        self.raw_blocks: dict[str, dict[int, Any]] = {}
        self.scalar_blocks: set[str] = set()
        self.next_index: dict[str, int] = {}

    def emit(
        self, channel: str, source: str, index: int, text: str, rules: tuple[str, ...] = ()
    ) -> None:
        if text and self.capture:
            self.parts.append((channel, source, index, text, rules))
        if channel == "body":
            self.body.write(text)
            if self.visible:
                if source not in self.visible:
                    self.visible[source] = "text", io.StringIO()
                self.visible[source][1].write(text)
            self.body_rules.update(rules)
            if text and self.preview is not None:
                self.preview(text)
        elif channel in ("reasoning", "opaque", "opaque_ref", "unrecognized"):
            block = self.blocks[index]
            block.text.write(text)
            block.rules.update(rules)
            if channel == "reasoning" and text and self.reasoning_preview is not None:
                try:
                    self.reasoning_preview(text)
                except Exception:  # 预览接收方失败不能打断模型调用与审计。
                    logger.warning("reasoning preview failed", exc_info=True)

    def text(self, channel: str, source: str, index: int, text: str) -> None:
        if not text:
            return
        # 所有可读思考共用文本通道。凭据可从一个来源字段开始，到另一个字段才结束。
        key = channel, 0 if channel == "reasoning" else index
        if key not in self.filters:
            self.filters[key] = StreamRedactor(
                self.redactor, structured=channel == "tool_arguments"
            )
        self.sources[key] = source, index
        scanner = self.filters[key]
        before = scanner.pending_text
        clean, rules = scanner.feed(text)
        self._publish(channel, source, index, text, clean, rules, before, len(scanner.pending_text))

    def _publish(
        self,
        channel: str,
        source: str,
        index: int,
        raw: str,
        clean: str,
        rules: tuple[str, ...],
        before: str,
        after: int,
    ) -> None:
        # 仅暂存脱敏器仍未判定的块级来源。原样放行的前缀归还原块，
        # 横跨来源的替换标记归判定块，不保存已发布正文的映射。
        if before or after:
            held = self.held.setdefault(channel, deque())
            consumed = len(before) + len(raw) - after
            start = 0
            literal = True
            while held and consumed:
                old_source, old_index, count = held.popleft()
                size = min(consumed, count)
                old = before[start : start + size]
                start += size
                if literal:
                    match = old if clean.startswith(old) else commonprefix((old, clean))
                    if match:
                        self.emit(channel, old_source, old_index, match)
                        clean = clean[len(match) :]
                    literal = match == old
                if size < count:
                    held.appendleft((old_source, old_index, count - size))
                consumed -= size
            retained = min(after, len(raw))
            if retained:
                if held and held[-1][:2] == (source, index):
                    retained += held.pop()[2]
                held.append((source, index, retained))
        self.emit(channel, source, index, clean, rules)

    def flush(self, *, interrupted: bool = False) -> None:
        for key, redactor in self.filters.items():
            before = redactor.pending_text
            clean, rules = redactor.finish(interrupted=interrupted)
            source, index = self.sources[key]
            self._publish(key[0], source, index, "", clean, rules, before, 0)
        self.filters.clear()

    def remember_string(self, name: str, value: str) -> None:
        if name not in self.raw_strings:
            self.raw_strings[name] = io.StringIO()
        self.raw_strings[name].write(value)

    def reasoning(
        self, field_name: str, value: Any, *, alias: str | None = None, private_only: bool = False
    ) -> None:
        source = f"delta.{field_name}"
        if isinstance(value, str):
            if not value:
                return
            self.remember_string(field_name, value)
            if not private_only:
                self._block(ReasoningBlock("text", "complete", source, None, 0), value, alias)
            return
        scalar = not isinstance(value, list)
        if scalar:
            self.scalar_blocks.add(field_name)
        blocks = self.raw_blocks.setdefault(field_name, {})
        for part in [value] if scalar else value:
            # 有显式 index 的续片沿用原块；无编号的数组项按到达顺序追加。
            index = part.get("index") if isinstance(part, dict) else None
            if index is None:
                index = 0 if scalar else self.next_index.get(field_name, 0)
            if type(index) is not int or index < 0:
                raise ProviderProtocolError(
                    public_message="invalid chat stream: malformed block index"
                )
            self.next_index[field_name] = max(index + 1, self.next_index.get(field_name, 0))
            previous = blocks.get(index)
            if isinstance(previous, dict) and isinstance(part, dict):
                if "type" not in part and "type" in previous:
                    part = {**part, "type": previous["type"]}
            path = source if scalar else f"{source}[{index}]"
            if field_name == "content" and not (
                isinstance(part, dict) and is_reasoning_type(part.get("type"))
            ):
                if (
                    not isinstance(part, dict)
                    or part.get("type") not in ("text", "output_text")
                    or not isinstance(part.get("text"), str)
                ):
                    raise ProviderProtocolError(
                        public_message="invalid chat stream: malformed content block"
                    )
                if not self.visible and self.body.tell():
                    prior_text = io.StringIO()
                    prior_text.write(self.body.getvalue())
                    self.visible["delta.content"] = "text", prior_text
                body_source = path + ".text"
                if body_source not in self.visible:
                    self.visible[body_source] = part["type"], io.StringIO()
                self.text("body", body_source, 0, part["text"])
                continue
            if isinstance(previous, dict) and isinstance(part, dict):
                for name, item in part.items():
                    if (
                        name not in ("type", "id", "format")
                        and isinstance(item, str)
                        and isinstance(previous.get(name), str)
                    ):
                        previous[name] += item
                    elif isinstance(previous.get(name), list) and isinstance(item, list):
                        previous[name].extend(item)
                    else:
                        previous[name] = item
            else:
                blocks[index] = dict(part) if isinstance(part, dict) else part
            if not private_only:
                for info in reasoning_fragments(part, path, self.redactor):
                    if info.content is not None:
                        self._block(info, info.content, alias)

    def _block(self, info: ReasoningBlock, raw: str, alias: str | None) -> None:
        assert info.source_field is not None
        source = info.source_field
        # 交错索引按到达顺序另开公开片，避免组装回复时改序后重新拼出凭据。
        if not self.blocks or self.blocks[-1].info.source_field != source:
            self.blocks.append(_Block(replace(info, content=None), len(self.blocks)))
        block = self.blocks[-1]
        if alias is not None and alias not in block.info.aliases:
            block.info = replace(block.info, aliases=(*block.info.aliases, alias))
        if info.format == "text":
            self.text("reasoning", source, block.index, raw)
        else:
            self.emit(info.format, source, block.index, raw, info.redaction_rules)

    def response(
        self,
        request_id: RequestId,
        finish: str | None,
        capability: ProviderContinuationCapability,
        target: ProviderTarget,
    ) -> ProviderResponse:
        blocks = []
        for block in self.blocks:
            content = block.text.getvalue()
            blocks.append(
                replace(
                    block.info,
                    content=content,
                    confirmed_offset=len(content.encode()),
                    redaction_rules=tuple(sorted(block.rules)),
                    completeness="truncated" if finish == "length" else block.info.completeness,
                    reason="provider_length" if finish == "length" else block.info.reason,
                )
            )
        if not blocks:
            blocks.append(
                ReasoningBlock(
                    "unrecognized",
                    "unavailable" if finish == "length" else "not_returned",
                    None,
                    None,
                    0,
                    reason="provider_length" if finish == "length" else None,
                )
            )
        readable = (
            "".join(block.content or "" for block in blocks if block.format == "text") or None
        )
        raw = self.raw_strings.get("reasoning_content")
        replay_text = raw.getvalue() if raw is not None and raw.tell() else None
        if any(
            text and len(text.encode()) > MAX_REASONING_BYTES for text in (readable, replay_text)
        ):
            raise protocol_limit("reasoning_content must be bounded text")
        fields = owner = None
        if capability.mode is ProviderContinuationMode.REASONING_REPLAY:
            private: dict[str, Any] = {
                k: v.getvalue() for k, v in self.raw_strings.items() if k != "reasoning_content"
            }
            for name, values in self.raw_blocks.items():
                if name == "content":
                    private["content_blocks"] = list(values.items())
                else:
                    private[name] = (
                        next(iter(values.values()), None)
                        if name in self.scalar_blocks
                        else list(values.values())
                    )
            fields = (
                json.dumps(private, ensure_ascii=False, separators=(",", ":")) if private else None
            )
            if replay_text is not None or fields is not None:
                owner = replay_target_id(target)
        else:
            replay_text = None
        return ProviderResponse(
            request_id,
            Message(
                "assistant",
                tuple(
                    ContentBlock(kind, {"text": buf.getvalue()})
                    for kind, buf in self.visible.values()
                )
                if self.visible
                else self.body.getvalue(),
            ),
            finish_reason=finish,
            reasoning_content=readable,
            reasoning_blocks=tuple(blocks),
            body_redaction_rules=tuple(sorted(self.body_rules)),
            private_reasoning_content=replay_text,
            private_replay_fields=fields,
            private_replay_target=owner,
        )._mark_projected()
