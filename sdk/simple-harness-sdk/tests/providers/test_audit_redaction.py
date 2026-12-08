# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""模型出口与宿主共用的凭据规则、结构化字段和证据路径。"""

import json

from agent_orchestrator.observability.secrets import find_secrets, redact_text
from simple_harness.providers import Secret, SecretRedactor


def test_exit_and_host_share_patterns_and_named_findings(monkeypatch):
    monkeypatch.setenv("SH_APIKEY", "configured-credential")
    text = (
        "before sk-12345678 BEARER a1b2c3d4 AKIA1234567890ABCDEF configured-credential "
        "-----BEGIN RSA PRIVATE KEY-----\nsample key line\n-----END RSA PRIVATE KEY----- after"
    )
    names = {"api_key_sk", "bearer_token", "aws_access_key", "private_key_block", "env_value"}
    body, rules = SecretRedactor().text_with_rules(text)
    assert set(rules) == names
    assert redact_text(text) == (body, list(rules))
    assert set(find_secrets(text)) == names - {"env_value"}
    assert body.startswith("before ") and body.endswith(" after")
    assert all(part not in body for part in ("12345678", "a1b2c3d4", "credential", "sample key"))
    assert SecretRedactor().text_with_rules(body) == (body, ())


def test_exact_secrets_and_shorter_overlapping_patterns_mask_the_whole_value():
    redactor = SecretRedactor.from_secrets(Secret("Bearer abcdefgh!tail"), extra=("custom",))
    text, names = redactor.text_with_rules("Bearer abcdefgh!tail / custom")
    assert "tail" not in text and "custom" not in text
    assert set(names) == {"injected_secret", "bearer_token"}


def test_structured_wire_preserves_signature_and_ciphertext_and_decodes_arguments():
    redactor = SecretRedactor.from_secrets(extra=("embedded",))
    raw = {
        "choices": [
            {"type": "thinking", "thinking": "embedded", "signature": "signed-embedded"},
            {"type": "redacted_thinking", "data": "Bearer abcdefgh"},
        ],
        "extra": {"a/b": {"X-API-Key": "short"}},
        "arguments": '{ "access_token": "tiny", "answer": "ok" }',
    }
    projected, rules = redactor.value_with_rules(raw)
    assert projected["choices"][0]["signature"] == "signed-embedded"
    assert projected["choices"][1] == raw["choices"][1]
    assert json.loads(projected["arguments"]) == {"access_token": "[REDACTED]", "answer": "ok"}
    assert raw["extra"]["a/b"]["X-API-Key"] == "short"
    assert projected["extra"]["a/b"]["X-API-Key"] == "[REDACTED]"
    assert rules == {
        "/choices/0/thinking": ["injected_secret"],
        "/extra/a~1b/X-API-Key": ["authentication_field"],
        "/arguments/access_token": ["authentication_field"],
    }


def test_error_body_preserves_public_bytes_and_handles_broken_input():
    redactor = SecretRedactor()
    good = '{  "status": "provider unavailable", "status_code": 503 }\n'
    assert redactor.error_body(good) == (good, {})
    malformed = '{"code":1, "token":"s3cret", "password":"unterminated'
    clean, rules = redactor.error_body(malformed)
    assert clean == '{"code":1, "token":"[REDACTED]", "password":"[REDACTED]"'
    assert rules == {"/token": ["authentication_field"], "/password": ["authentication_field"]}


def test_error_projection_retains_json_spelling_whitespace_and_duplicate_fields():
    text = '{  "msg":"sk-12345678", "msg":"safe", "n":1.00e2, "token":  "tiny" }\n'
    cleaned, rules = SecretRedactor().error_body(text)
    assert cleaned == text.replace("sk-12345678", "<redacted:api_key_sk>").replace(
        "tiny", "[REDACTED]"
    )
    assert rules == {"/msg": ["api_key_sk"], "/token": ["authentication_field"]}


def test_malformed_error_key_does_not_hide_following_authentication_field():
    text = r'{"bad\x": 1, "token": "short",'
    cleaned, rules = SecretRedactor().error_body(text)
    assert cleaned == text.replace("short", "[REDACTED]")
    assert rules == {"/token": ["authentication_field"]}


def test_sdk_replay_metadata_is_projected_with_opaque_bytes_intact():
    fields = '{"reasoning":[{"type":"reasoning.encrypted","text":"sk-signedbytes"}],"secret":"abc"}'
    value = {"metadata": {"provider_replay_fields": fields}}
    safe, rules = SecretRedactor().value_with_rules(value)
    assert safe["metadata"]["provider_replay_fields"] == fields.replace('"abc"', '"[REDACTED]"')
    assert rules == {"/metadata/provider_replay_fields/secret": ["authentication_field"]}


def test_a_shared_adapter_redacts_only_the_calling_hosts_deployment_secret():
    import asyncio

    async def exercise():
        adapter = SecretRedactor.from_secrets(Secret("adapter-credential"))
        text = "adapter-credential, first-credential, second-credential"

        async def call(secret: str):
            with SecretRedactor.from_secrets(extra=(secret,)).deployment_scope():
                await asyncio.sleep(0)
                return adapter.text(text)

        first, second = await asyncio.gather(call("first-credential"), call("second-credential"))
        assert first == "[REDACTED], [REDACTED], second-credential"
        assert second == "[REDACTED], first-credential, [REDACTED]"
        assert adapter.text(text) == "[REDACTED], first-credential, second-credential"

    asyncio.run(exercise())
