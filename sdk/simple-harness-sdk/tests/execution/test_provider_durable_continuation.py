# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy

import pytest

from simple_harness.contracts import (
    CallId,
    ContentBlock,
    Message,
    MessageRole,
    RequestId,
    canonical_json,
)
from simple_harness.execution.budget import BudgetPolicy
from simple_harness.execution.dispatch import provider_binding_fingerprint
from simple_harness.execution.provider_invocations import (
    provider_response_from_json,
    provider_response_json,
)
from simple_harness.providers import ProviderResponse, ProviderToolCall
from simple_harness.providers.base import (
    ProviderContinuationCapability,
    ProviderContinuationMode,
)


def _response(*blocks: ContentBlock, metadata=None, opaque_ref=None) -> ProviderResponse:
    return ProviderResponse(
        RequestId("request-1"),
        Message(MessageRole.ASSISTANT, blocks, metadata=metadata or {}),
        opaque_continuation_ref=opaque_ref,
    )


def test_reasoning_disabled_keeps_thought_separate_from_public_message() -> None:
    response = _response(
        ContentBlock("output_text", {"text": "visible"}),
        ContentBlock("reasoning", {"text": "HIDDEN_COT_CANARY"}),
    )
    payload = provider_response_json(response)
    restored = provider_response_from_json(payload)
    assert restored.reasoning_content == "HIDDEN_COT_CANARY"
    assert "HIDDEN_COT_CANARY" not in canonical_json(payload["message"])
    assert restored.private_reasoning_content is None


def test_opaque_continuation_separates_thought_from_public_message() -> None:
    capability = ProviderContinuationCapability(ProviderContinuationMode.OPAQUE_REFERENCE)
    payload = provider_response_json(
        _response(
            ContentBlock("output_text", {"text": "visible"}),
            ContentBlock("reasoning", {"text": "HIDDEN_COT_CANARY"}),
            metadata={"provider_private": "CREDENTIAL_CANARY"},
            opaque_ref="provider-item-123",
        ),
        capability=capability,
    )
    encoded = canonical_json(payload)
    assert "visible" in encoded
    assert "provider-item-123" in encoded
    assert "HIDDEN_COT_CANARY" not in canonical_json(payload["message"])
    assert [block.format for block in provider_response_from_json(payload).reasoning_blocks] == [
        "text",
        "opaque_ref",
    ]
    assert "CREDENTIAL_CANARY" not in encoded
    restored = provider_response_from_json(payload, expected_capability=capability)
    assert restored.opaque_continuation_ref == "provider-item-123"


def test_public_block_projection_strips_nested_private_provider_fields() -> None:
    payload = provider_response_json(
        _response(
            ContentBlock(
                "output_text",
                {
                    "text": "visible",
                    "provider_private": "PRIVATE_BLOCK_CANARY",
                    "credential": {"token": "CREDENTIAL_BLOCK_CANARY"},
                },
            )
        )
    )
    encoded = canonical_json(payload)
    assert "visible" in encoded
    assert "PRIVATE_BLOCK_CANARY" not in encoded
    assert "CREDENTIAL_BLOCK_CANARY" not in encoded


@pytest.mark.parametrize(
    "credential",
    (
        "Bearer provider-secret-token",
        "sk-providersecret123",
        "AKIA1234567890ABCDEF",
        "-----BEGIN PRIVATE KEY-----",
    ),
)
def test_public_text_masks_credential_canary_before_durable_encoding(
    credential: str,
) -> None:
    for content in (
        f"visible {credential}",
        (ContentBlock("output_text", {"text": f"visible {credential}"}),),
    ):
        response = ProviderResponse(RequestId("request-1"), Message(MessageRole.ASSISTANT, content))
        payload = provider_response_json(response)
        assert credential not in canonical_json(payload)
        assert payload["body_redaction_rules"]
        assert "visible" in canonical_json(payload["message"])


def test_empty_assistant_content_is_only_public_with_tool_calls() -> None:
    tool_response = ProviderResponse(
        RequestId("request-1"),
        Message(MessageRole.ASSISTANT, ""),
        (ProviderToolCall(CallId("call-1"), "lookup", {}),),
    )
    payload = provider_response_json(tool_response)
    assert provider_response_from_json(payload).message.content == ""

    no_tool_response = ProviderResponse(
        RequestId("request-2"),
        Message(MessageRole.ASSISTANT, ""),
    )
    with pytest.raises(ValueError, match="non-empty text"):
        provider_response_json(no_tool_response)


def test_replay_rejects_changed_continuation_capability() -> None:
    payload = provider_response_json(_response(ContentBlock("output_text", {"text": "ok"})))
    with pytest.raises(ValueError, match="another continuation capability"):
        provider_response_from_json(
            payload,
            expected_capability=ProviderContinuationCapability(
                ProviderContinuationMode.PUBLIC_STATELESS
            ),
        )


def test_current_durable_response_rejects_missing_continuation_capability() -> None:
    payload = provider_response_json(_response(ContentBlock("output_text", {"text": "ok"})))
    payload.pop("continuation")
    with pytest.raises(ValueError, match="response fields differ"):
        provider_response_from_json(payload)
    restored = provider_response_from_json(payload, allow_legacy_public_response=True)
    assert isinstance(restored.message.content, tuple)
    assert restored.message.content[0].data["text"] == "ok"


def test_v1_public_checkpoint_recovers_without_bypassing_reference_integrity(tmp_path) -> None:
    from simple_harness.execution.content_store import RequestIntegrityError
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

    response = ProviderResponse(RequestId("r"), Message("assistant", "visible"))
    expanded = provider_response_json(response)
    inline = {
        key: value
        for key, value in expanded.items()
        if key not in {"continuation", "reasoning_blocks", "body_redaction_rules"}
    }
    with Database.open(tmp_path / "execution.db") as db:
        uow = SqliteExecutionUnitOfWork(db)

        def restore(snapshot):
            return provider_response_from_json(
                snapshot,
                read_objects=uow.read_provider_response_snapshot,
                allow_legacy_public_response=True,
            )

        recovered = restore(inline)
        assert recovered.message == response.message
        assert [block.completeness for block in recovered.reasoning_blocks] == ["unavailable"]
        compact = uow.store_provider_response_snapshot(provider_response_json(recovered))
        assert restore(compact) == recovered
        with pytest.raises(RequestIntegrityError):
            restore({**inline, "reasoning_ref": compact["reasoning_ref"]})
        with pytest.raises(RequestIntegrityError):
            restore({**compact, "content_ref": "0" * 64})


def test_opaque_reference_is_bounded_public_identifier() -> None:
    with pytest.raises(ValueError, match="bounded public identifier"):
        _response(ContentBlock("output_text", {"text": "ok"}), opaque_ref="x" * 1025)


def test_frozen_provider_binding_changes_with_continuation_capability() -> None:
    policy = BudgetPolicy()
    disabled = provider_binding_fingerprint(policy, None, ProviderContinuationCapability())
    opaque = provider_binding_fingerprint(
        policy,
        None,
        ProviderContinuationCapability(ProviderContinuationMode.OPAQUE_REFERENCE),
    )
    assert disabled != opaque


@pytest.mark.parametrize(
    ("mutate", "error"),
    (
        (lambda value: value.__setitem__("private", "SECRET"), "response fields differ"),
        (
            lambda value: value["continuation"].__setitem__("schema_version", True),
            "continuation schema",
        ),
        (
            lambda value: value["message"].__setitem__("metadata", {"private": "SECRET"}),
            "metadata must be empty",
        ),
        (
            lambda value: value["message"].__setitem__(
                "content", [{"type": "provider_private", "secret": "SECRET"}]
            ),
            "non-public content block",
        ),
        (
            lambda value: value["message"].__setitem__("private", "SECRET"),
            "message fields differ",
        ),
        (
            lambda value: value["message"]["content"][0].__setitem__("provider_private", "SECRET"),
            "public content projection differs",
        ),
    ),
)
def test_durable_response_decoder_rejects_non_public_or_non_exact_payloads(
    mutate,
    error,  # type: ignore[no-untyped-def]
) -> None:
    payload = provider_response_json(_response(ContentBlock("output_text", {"text": "ok"})))
    mutated = copy.deepcopy(payload)
    mutate(mutated)
    with pytest.raises(ValueError, match=error):
        provider_response_from_json(mutated)


def test_signed_and_encrypted_reasoning_replays_only_on_the_originating_target() -> None:
    import httpx

    from simple_harness.providers import OpenAICompatibleProvider, ProviderRequest, Secret
    from simple_harness.providers.base import PROVIDER_REASONING_KEY
    from simple_harness.providers.reasoning import REPLAY_FIELDS_KEY, REPLAY_TARGET_KEY

    token = "sk-privatecredential123"
    raw = "想\n" + token + "  "
    signature = token + "-signature"
    encrypted = token + "-ciphertext"
    request = ProviderRequest(RequestId("req"), (Message("user", "hi"),))
    content = [
        {"type": "thinking", "thinking": raw, "signature": signature},
        {"type": "redacted_thinking", "data": encrypted},
        {"type": "text", "text": "正文 " + token, "provider_private": "DROP"},
    ]
    raw_message = {
        "reasoning_content": raw,
        "reasoning": raw,
        "content": content,
        "tool_calls": [
            {
                "id": "c",
                "type": "function",
                "function": {"name": "lookup", "arguments": {"value": raw}},
            }
        ],
    }
    payload = {"choices": [{"message": raw_message, "finish_reason": "length"}]}
    client = httpx.AsyncClient()
    origin = OpenAICompatibleProvider(
        client, "https://example.test", "model-a", Secret(token), thinking="enabled"
    )
    backup = OpenAICompatibleProvider(
        client, "https://example.test", "model-b", Secret(token), thinking="enabled"
    )
    response = origin._parse_response(request, payload, httpx.Response(200))
    restored = provider_response_from_json(
        provider_response_json(response, capability=origin.continuation_capability)
    )
    assert restored.tool_calls[0].arguments["value"] == raw
    assert token not in (restored.reasoning_content or "")
    assert token not in canonical_json(restored.message.to_dict())
    assert "DROP" not in canonical_json(restored.message.to_dict())
    assert restored.body_redaction_rules
    blocks = restored.reasoning_blocks
    assert [b.format for b in blocks] == ["text", "text", "opaque", "opaque"]
    assert blocks[0].aliases == ("message.reasoning",)
    assert [b.content for b in blocks[2:]] == [signature, encrypted]
    assert all(b.confirmed_offset == len((b.content or "").encode()) for b in blocks)
    assert all(b.completeness == "truncated" and b.reason == "provider_length" for b in blocks)
    assert blocks[0].redaction_rules and not blocks[2].redaction_rules
    replay = Message(
        "assistant",
        restored.message.content,
        metadata={
            PROVIDER_REASONING_KEY: restored.private_reasoning_content,
            REPLAY_FIELDS_KEY: restored.private_replay_fields,
            REPLAY_TARGET_KEY: restored.private_replay_target,
        },
    )
    next_request = ProviderRequest(RequestId("next"), (replay,))
    same = origin._request_payload(next_request)["messages"][0]
    assert same["reasoning_content"].encode() == raw.encode()
    assert same["reasoning"].encode() == raw.encode()
    assert same["content"][:2] == content[:2]
    other = backup._request_payload(next_request)["messages"][0]
    assert "reasoning" not in other and "reasoning_content" not in other
    assert isinstance(restored.message.content, tuple)
    assert other["content"] == [restored.message.content[0].to_dict()]


def test_custom_provider_blocks_do_not_bypass_redaction_or_lose_private_material() -> None:
    from dataclasses import replace

    from simple_harness.providers.base import ReasoningBlock
    from simple_harness.providers.reasoning import project_response

    secret = "Bearer provider-secret-token"
    raw = "想 " + secret
    response = ProviderResponse(
        RequestId("r"),
        Message("assistant", "答 " + secret),
        reasoning_blocks=(
            ReasoningBlock("text", "complete", "custom.thought", raw, len(raw.encode())),
        ),
        private_reasoning_content=raw,
    )
    replay = ProviderContinuationCapability(ProviderContinuationMode.REASONING_REPLAY)
    safe = project_response(response, capability=replay)
    assert safe.private_reasoning_content == raw
    assert safe.reasoning_content and secret not in safe.reasoning_content
    assert secret not in canonical_json(safe.message.to_dict())
    assert project_response(safe, capability=replay) is safe
    changed = replace(safe, message=Message("assistant", "another " + secret))
    assert secret not in canonical_json(
        project_response(changed, capability=replay).message.to_dict()
    )


def test_aliases_do_not_merge_distinct_values_with_identical_redactions() -> None:
    from simple_harness.providers.reasoning import project_response

    response = project_response(
        _response(),
        wire_message={
            "reasoning": "Bearer one-secret",
            "reasoning_content": "Bearer two-secret",
            "content": "ok",
        },
    )
    first, second = response.reasoning_blocks
    assert first.content == second.content
    assert first.aliases == second.aliases == ()
    assert first.source_field != second.source_field


def test_reasoning_absence_follows_observed_visibility_and_termination() -> None:
    from dataclasses import replace

    from simple_harness.providers.reasoning import project_response

    raw = ProviderResponse(RequestId("r"), Message("assistant", "ok"))
    assert project_response(raw).reasoning_blocks[0].completeness == "unavailable"
    empty = project_response(raw, wire_message={"content": "ok", "reasoning": ""})
    assert empty.reasoning_blocks[0].completeness == "not_returned"
    truncated = project_response(
        replace(raw, finish_reason="length"), wire_message={"content": "ok"}
    )
    assert truncated.reasoning_blocks[0].reason == "provider_length"


def test_text_split_across_complete_body_and_reasoning_blocks_is_redacted() -> None:
    from simple_harness.providers.reasoning import project_response

    raw = _response()
    result = project_response(
        raw,
        wire_message={
            "content": [
                {"type": "text", "text": "答 Bearer "},
                {"type": "thinking", "thinking": "想 Bearer "},
                {"type": "redacted_thinking", "data": "sk-stillopaque"},
                {"type": "thinking", "thinking": "a-secret-value"},
                {"type": "text", "text": "b-secret-value"},
            ]
        },
    )
    assert isinstance(result.message.content, tuple)
    assert "b-secret-value" not in canonical_json(result.message.to_dict())
    assert "a-secret-value" not in (result.reasoning_content or "")
    assert "bearer_token" in result.body_redaction_rules
    assert [block.redaction_rules for block in result.reasoning_blocks] == [
        ("bearer_token",),
        (),
        ("bearer_token",),
    ]
    assert result.reasoning_blocks[1].content == "sk-stillopaque"
    assert provider_response_from_json(provider_response_json(result)) == result


def test_local_reasoning_limit_keeps_decodable_redacted_prefix(monkeypatch) -> None:
    from simple_harness.providers import reasoning

    monkeypatch.setattr(reasoning, "MAX_REASONING_BYTES", 20)
    with pytest.raises(ValueError, match="bounded text") as caught:
        reasoning.project_response(
            _response(), wire_message={"content": "ok", "reasoning": "想" * 10}
        )
    (block,) = getattr(caught.value, "audit_reasoning_blocks")
    assert block["content"] == "想" * 6
    assert block["confirmed_offset"] == 18
    assert block["completeness"] == "truncated" and block["reason"] == "local_protocol_limit"


def test_private_continuation_roundtrip_and_public_read_isolation(tmp_path, monkeypatch) -> None:
    from simple_harness.execution import response_objects
    from simple_harness.execution.content_store import RequestIntegrityError, put_object
    from simple_harness.execution.sqlite import Database
    from simple_harness.providers.reasoning import project_response

    capability = ProviderContinuationCapability(ProviderContinuationMode.REASONING_REPLAY)
    raw_fields = r'{ "vendor_extension": [391792, "\u0041🐈\/好"], "signature": "sig" }'
    private_text = "原始思考 " * 8000 + "Bearer private-canary"
    response = project_response(
        _response(),
        capability=capability,
        wire_message={"content": "答复", "reasoning_content": private_text},
    )
    payload = provider_response_json(response, capability=capability)
    continuation = payload["continuation"]
    assert isinstance(continuation, dict)
    continuation.update(replay_fields=raw_fields, replay_target="private-target")

    with Database.open(tmp_path / "exec.db") as db, db.transaction():
        stored = response_objects.store_response_objects(db, payload)
        restored = response_objects.read_replay_continuation(db, stored)
        assert restored == continuation
        assert restored["replay_fields"].encode() == raw_fields.encode()
        assert restored["reasoning_content"].encode() == private_text.encode()
        assert response_objects.read_response_objects(db, stored, private=True) == payload
        (large_private,) = db.connection.execute(
            "SELECT inline_bytes IS NULL FROM request_objects WHERE kind='private_continuation'"
        ).fetchone()
        assert large_private

        read_object = response_objects.read_object

        def public_only(database, kind, ref):
            assert kind in {"attempt_content", "attempt_reasoning"}
            return read_object(database, kind, ref)

        with monkeypatch.context() as patch:
            patch.setattr(response_objects, "read_object", public_only)
            public = response_objects.read_response_objects(db, stored, private=False)
            assert public == response_objects.public_response_projection(payload)
            for private_value in ("private-canary", "private-target", "vendor_extension"):
                assert private_value not in canonical_json(public)
                assert private_value not in canonical_json(stored)
            assert "private_continuation_ref" not in public

        wrong_private = {**stored, "private_continuation_ref": stored["content_ref"]}
        assert response_objects.read_response_objects(db, wrong_private, private=False) == public
        with pytest.raises(RequestIntegrityError):
            response_objects.read_replay_continuation(db, wrong_private)
        wrong_body = put_object(db, "attempt_content", {"body": "different", "redaction_rules": []})
        for changed in (
            {"content_ref": wrong_body},
            {"reasoning_ref": stored["private_continuation_ref"]},
            {"public_response_hash": "0" * 64},
        ):
            with pytest.raises(RequestIntegrityError):
                response_objects.read_response_objects(db, {**stored, **changed}, private=False)


def test_response_without_replay_stores_only_the_two_public_objects(tmp_path) -> None:
    from simple_harness.execution.response_objects import (
        read_replay_continuation,
        store_response_objects,
    )
    from simple_harness.execution.sqlite import Database

    payload = provider_response_json(_response(ContentBlock("output_text", {"text": "visible"})))
    with Database.open(tmp_path / "exec.db") as db, db.transaction():
        stored = store_response_objects(db, payload)
        assert "private_continuation_ref" not in stored
        assert read_replay_continuation(db, stored) == payload["continuation"]
        assert [
            row[0]
            for row in db.connection.execute("SELECT kind FROM request_objects ORDER BY kind")
        ] == ["attempt_content", "attempt_reasoning"]
