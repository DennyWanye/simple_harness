# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""在模型出口分开可读内容和协议私有材料，保留各思考块的原始次序与来源。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from simple_harness.contracts import ContentBlock, FrozenJsonValue, JsonValue, Message, thaw_json
from simple_harness.contracts.json import fingerprint_json
from simple_harness.contracts.messages import MessageContent

from .base import (
    MAX_REASONING_BYTES,
    PROVIDER_REASONING_KEY,
    ProviderContinuationCapability,
    ProviderContinuationMode,
    ProviderRequest,
    ProviderResponse,
    ProviderTarget,
    ReasoningBlock,
)
from .errors import ProviderProtocolError
from .redaction import OPAQUE_TYPES, SecretRedactor, is_opaque_field

REASONING_FIELDS = (
    "reasoning_content",
    "reasoning",
    "reasoning_details",
    "thinking",
    "thinking_blocks",
)
REPLAY_FIELDS_KEY = "provider_replay_fields"
REPLAY_TARGET_KEY = "provider_replay_target"

_TEXT_TYPES = {
    "thinking",
    "reasoning",
    "chain_of_thought",
    "reasoning.text",
    "reasoning.summary",
    "signed_thinking",
    "signed_reasoning",
}


_PUBLIC_TEXT_BLOCK_FIELDS = {
    "text": frozenset({"text"}),
    "output_text": frozenset({"text"}),
    "refusal": frozenset({"refusal"}),
}
_PUBLIC_MEDIA_BLOCK_FIELDS = {
    "image": frozenset({"url", "data", "body", "media_type", "detail"}),
    "audio": frozenset({"data", "format", "transcript"}),
    "file": frozenset({"file_id", "filename", "mime_type", "url"}),
}
_PUBLIC_IMAGE_URL_FIELDS = frozenset({"image_url"})
_PUBLIC_IMAGE_DETAIL_VALUES = frozenset({"auto", "low", "high"})


def public_text(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()) or "\x00" in value:
        raise ValueError(f"public provider {name} must be non-empty text")
    return value


def public_content_block(block: ContentBlock) -> dict[str, JsonValue]:
    """只允许相应块类型声明的公开字段进入下游与持久状态。"""
    data = thaw_json(cast(FrozenJsonValue, block.data))
    if not isinstance(data, dict):
        raise TypeError("public provider content block data must be an object")
    if block.type in _PUBLIC_TEXT_BLOCK_FIELDS:
        expected = _PUBLIC_TEXT_BLOCK_FIELDS[block.type]
        key = next(iter(expected))
        if key not in data:
            raise ValueError("public provider content block fields differ")
        return {"type": block.type, key: public_text(data[key], key)}
    if block.type == "image_url":
        if not _PUBLIC_IMAGE_URL_FIELDS.issubset(data):
            raise ValueError("public provider image_url block fields differ")
        image_url = data["image_url"]
        if not isinstance(image_url, dict):
            raise ValueError("public provider image_url value fields differ")
        if "url" not in image_url:
            raise ValueError("public provider image_url requires url")
        projected: dict[str, JsonValue] = {"url": public_text(image_url["url"], "url")}
        detail = image_url.get("detail")
        if detail is not None:
            if not isinstance(detail, str) or detail not in _PUBLIC_IMAGE_DETAIL_VALUES:
                raise ValueError("public provider image_url detail is invalid")
            projected["detail"] = detail
        return {"type": block.type, "image_url": projected}
    if block.type in _PUBLIC_MEDIA_BLOCK_FIELDS:
        allowed = _PUBLIC_MEDIA_BLOCK_FIELDS[block.type]
        public_data = {key: item for key, item in data.items() if key in allowed}
        required_any = {
            "image": {"url", "data", "body"},
            "audio": {"data", "transcript"},
            "file": {"file_id", "url"},
        }[block.type]
        if not required_any.intersection(public_data):
            raise ValueError("public provider media block lacks public content")
        projected_media: dict[str, JsonValue] = {}
        for key, item in public_data.items():
            if key == "detail":
                if not isinstance(item, str) or item not in _PUBLIC_IMAGE_DETAIL_VALUES:
                    raise ValueError("public provider image detail is invalid")
                projected_media[key] = item
            else:
                projected_media[key] = public_text(item, key)
        return {"type": block.type, **projected_media}
    raise ValueError("provider response contains an unsupported public content block")


def is_reasoning_type(kind: object) -> bool:
    return isinstance(kind, str) and (
        kind in OPAQUE_TYPES | _TEXT_TYPES or kind.startswith(("reasoning.", "thinking."))
    )


def _copy_message(
    message: Message, content: MessageContent, metadata: dict[str, JsonValue]
) -> Message:
    return Message(
        message.role, content, name=message.name, call_id=message.call_id, metadata=metadata
    )


def replay_target_id(target: ProviderTarget) -> str:
    return fingerprint_json(
        [target.provider_id, target.endpoint_identity, target.model, target.adapter_key]
    )


def request_for_replay_target(
    request: ProviderRequest, target: ProviderTarget | None
) -> ProviderRequest:
    """回退会更换物理模型，只有产出原始材料的目标能收到这些字节。"""
    messages = []
    for message in request.messages:
        owner = message.metadata.get(REPLAY_TARGET_KEY)
        if owner is not None and (
            not isinstance(target, ProviderTarget) or owner != replay_target_id(target)
        ):
            metadata = {
                k: v
                for k, v in message.metadata.items()
                if k not in (REPLAY_TARGET_KEY, REPLAY_FIELDS_KEY, PROVIDER_REASONING_KEY)
            }
            message = _copy_message(message, message.content, metadata)
        messages.append(message)
    return (
        request
        if tuple(messages) == request.messages
        else replace(request, messages=tuple(messages))
    )


def apply_replay_fields(payload: dict[str, Any], fields_json: str) -> None:
    fields = json.loads(fields_json)
    for name in REASONING_FIELDS:
        if name in fields:
            payload[name] = fields[name]
    if "content_blocks" in fields:
        visible = payload.get("content")
        blocks = (
            list(visible)
            if isinstance(visible, list)
            else ([{"type": "text", "text": visible}] if visible else [])
        )
        for index, block in fields["content_blocks"]:
            blocks.insert(index, block)
        payload["content"] = blocks


class _Projection:
    def __init__(self, redactor: SecretRedactor, finish_reason: str | None) -> None:
        self.redactor = redactor
        self.truncated = finish_reason == "length"
        self.blocks: list[ReasoningBlock] = []
        self.body_rules: set[str] = set()

    def append(self, fmt: str, source: str, value: str) -> None:
        self.blocks.append(
            ReasoningBlock(
                fmt,
                "truncated" if self.truncated else "complete",
                source,
                value,
                len(value.encode()),
                reason="provider_length" if self.truncated else None,
            )
        )

    def reasoning(self, raw: Any, source: str) -> None:
        if isinstance(raw, str):
            if raw:
                self.append("text", source, raw)
        elif isinstance(raw, list):
            for index, part in enumerate(raw):
                self.reasoning(part, f"{source}[{index}]")
        elif isinstance(raw, Mapping):
            kind = raw.get("type")
            before = len(self.blocks)
            for key, value in raw.items():
                if isinstance(value, (dict, list)) and key in (
                    "content",
                    "summary",
                    "blocks",
                    "parts",
                ):
                    self.reasoning(value, f"{source}.{key}")
                    continue
                if not isinstance(value, str):
                    continue
                if (
                    key in ("opaque_ref", "ref")
                    or kind == "opaque_ref"
                    and key in ("id", "data", "text", "value", "content")
                ):
                    self.append("opaque_ref", f"{source}.{key}", value)
                elif is_opaque_field(kind, key):
                    self.append("opaque", f"{source}.{key}", value)
                elif key in ("text", "thinking", "reasoning", "summary", "content"):
                    self.append("text", f"{source}.{key}", value)
            if len(self.blocks) != before:
                return
            self.unrecognized(source, raw)
        elif raw is not None:
            self.unrecognized(source, raw)

    def unrecognized(self, source: str, value: Any) -> None:
        # 未知结构没有展示或回放语义；保留脱敏后的内容供审计判读。
        safe, hits = self.redactor.value_with_rules(value)
        content = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        rules = tuple(sorted({rule for names in hits.values() for rule in names}))
        self.blocks.append(
            ReasoningBlock(
                "unrecognized",
                "complete",
                source,
                content,
                len(content.encode()),
                redaction_rules=rules,
                reason="unsupported_shape",
            )
        )

    def redact_readable_blocks(self) -> None:
        positions = [
            i for i, b in enumerate(self.blocks) if b.format == "text" and b.content is not None
        ]
        texts = [self.blocks[i].content or "" for i in positions]
        for i, (clean, rules) in zip(
            positions, self.redactor.text_parts_with_rules(texts), strict=True
        ):
            self.blocks[i] = replace(
                self.blocks[i],
                content=clean,
                redaction_rules=rules,
                confirmed_offset=len(clean.encode()),
            )

    def public_body_blocks(self, blocks: list[dict[str, JsonValue]]) -> tuple[ContentBlock, ...]:
        positions: list[tuple[int, str]] = []
        texts: list[str] = []
        for i, block in enumerate(blocks):
            kind = block["type"]
            if isinstance(kind, str) and kind in _PUBLIC_TEXT_BLOCK_FIELDS:
                key = next(iter(_PUBLIC_TEXT_BLOCK_FIELDS[kind]))
                positions.append((i, key))
                texts.append(cast(str, block[key]))
            else:
                # 二进制媒体数据及结构枚举保持原样。
                for key, value in block.items():
                    if key not in ("type", "detail", "data", "body"):
                        block[key] = self.body(value)
        for (i, key), (clean, rules) in zip(
            positions, self.redactor.text_parts_with_rules(texts), strict=True
        ):
            blocks[i][key] = clean
            self.body_rules.update(rules)
        return tuple(ContentBlock.from_dict(block) for block in blocks)

    def content(self, raw: Any, private: dict[str, Any], *, physical: bool) -> MessageContent:
        if isinstance(raw, str):
            return self.body(raw)
        if not isinstance(raw, list):
            raise ProviderProtocolError(
                public_message="invalid chat response: content is not a string"
            )
        visible = []
        for index, part in enumerate(raw):
            if not isinstance(part, dict) or not isinstance(part.get("type"), str):
                raise ProviderProtocolError(
                    public_message="invalid chat response: malformed content block"
                )
            if is_reasoning_type(part["type"]):
                private.setdefault("content_blocks", []).append([index, part])
                self.reasoning(part, f"message.content[{index}]")
            else:
                try:
                    visible.append(public_content_block(ContentBlock.from_dict(part)))
                except (ValueError, TypeError) as exc:
                    if not physical:
                        raise
                    raise ProviderProtocolError(
                        public_message="invalid chat response: content is not a string",
                        private_cause=exc,
                    ) from None
        return self.public_body_blocks(visible) if visible else ""

    def body(self, raw: Any) -> Any:
        if isinstance(raw, str):
            clean, rules = self.redactor.text_with_rules(raw)
            self.body_rules.update(rules)
            return clean
        if isinstance(raw, dict):
            return {k: self.body(v) for k, v in raw.items()}
        if isinstance(raw, list):
            return [self.body(v) for v in raw]
        return raw


def reasoning_fragments(value: Any, source: str, redactor: SecretRedactor) -> list[ReasoningBlock]:
    """增量与非流式回复共用块类型、签名及未知结构的识别。"""
    projection = _Projection(redactor, None)
    projection.reasoning(value, source)
    return projection.blocks


def project_response(
    response: ProviderResponse,
    *,
    capability: ProviderContinuationCapability | None = None,
    redactor: SecretRedactor | None = None,
    target: ProviderTarget | None = None,
    wire_message: Mapping[str, Any] | None = None,
) -> ProviderResponse:
    if response._is_projected():
        return response
    projection = _Projection(redactor or SecretRedactor.from_secrets(), response.finish_reason)
    physical = wire_message is not None
    if wire_message is None:
        wire_message = {
            "content": response.message.to_dict()["content"],
            "reasoning_content": None if response.reasoning_blocks else response.reasoning_content,
        }
    private: dict[str, Any] = {}
    replay_text = response.private_reasoning_content
    if response.reasoning_blocks:
        if replay_text is None:
            replay_text = response.reasoning_content
        for block in response.reasoning_blocks:
            # 扩展提供方也可报告分块；调用方传入的块尚未通过本 SDK 的出口。
            block = ReasoningBlock.from_json(block.to_json())
            if block.content is not None and block.format == "unrecognized":
                content, hits = projection.redactor.error_body(block.content)
                rules = tuple(sorted({r for names in hits.values() for r in names}))
                block = replace(
                    block,
                    content=content,
                    confirmed_offset=len(content.encode()),
                    redaction_rules=rules,
                )
            projection.blocks.append(block)

    public_content: str | tuple[ContentBlock, ...] = ""
    # 别名按原值判重，两个不同凭据可能得到相同掩码，数组内重复块保留。
    prior_alias: tuple[Any, str, range] | None = None
    for field_name, raw in wire_message.items():
        source = f"message.{field_name}"
        if field_name in REASONING_FIELDS and raw is not None:
            if field_name == "reasoning_content" and isinstance(raw, str):
                replay_text = raw
            else:
                private[field_name] = raw
            is_alias = field_name in ("reasoning", "reasoning_content")
            if is_alias and prior_alias is not None and raw == prior_alias[0]:
                for index in prior_alias[2]:
                    block = projection.blocks[index]
                    alias = (block.source_field or "").replace(prior_alias[1], source, 1)
                    projection.blocks[index] = replace(block, aliases=(*block.aliases, alias))
                continue
            start = len(projection.blocks)
            projection.reasoning(raw, source)
            if is_alias:
                prior_alias = raw, source, range(start, len(projection.blocks))
        elif field_name == "content" and raw is not None:
            public_content = projection.content(raw, private, physical=physical)
    if response.opaque_continuation_ref is not None:
        projection.append("opaque_ref", "opaque_continuation_ref", response.opaque_continuation_ref)
    if not projection.blocks:
        projection.blocks.append(
            ReasoningBlock(
                "unrecognized",
                "not_returned" if physical and not projection.truncated else "unavailable",
                None,
                None,
                0,
                reason=("provider_length" if projection.truncated else None)
                if physical
                else "sdk_boundary",
            )
        )
    projection.redact_readable_blocks()
    readable = [
        b.content for b in projection.blocks if b.format == "text" and b.content is not None
    ]
    text = "".join(readable) if readable else None
    if (text is not None and len(text.encode()) > MAX_REASONING_BYTES) or (
        replay_text is not None and len(replay_text.encode()) > MAX_REASONING_BYTES
    ):
        error = ValueError("reasoning_content must be bounded text")
        # 错误仍用原协议异常；审计保存可确认的 UTF-8 前缀与独立的不透明块。
        remaining = MAX_REASONING_BYTES
        retained = []
        for block in projection.blocks:
            if block.format == "text" and block.content is not None:
                data = block.content.encode()
                content = data[:remaining].decode("utf-8", errors="ignore")
                remaining = max(0, remaining - len(data))
                block = replace(
                    block,
                    content=content,
                    confirmed_offset=len(content.encode()),
                    completeness="truncated",
                    reason="local_protocol_limit",
                )
            retained.append(block.to_json())
        error.audit_reasoning_blocks = retained  # type: ignore[attr-defined]
        raise error
    fields = owner = None
    if capability is not None and capability.mode is ProviderContinuationMode.REASONING_REPLAY:
        fields = (
            json.dumps(private, ensure_ascii=False, separators=(",", ":"))
            if private
            else response.private_replay_fields
        )
        if replay_text is not None or fields is not None:
            owner = (
                replay_target_id(target) if target is not None else response.private_replay_target
            )
    else:
        replay_text = None
    return replace(
        response,
        message=_copy_message(response.message, public_content, {}),
        reasoning_content=text,
        reasoning_blocks=tuple(projection.blocks),
        body_redaction_rules=tuple(sorted(projection.body_rules)),
        private_reasoning_content=replay_text,
        private_replay_fields=fields,
        private_replay_target=owner,
    )._mark_projected()
