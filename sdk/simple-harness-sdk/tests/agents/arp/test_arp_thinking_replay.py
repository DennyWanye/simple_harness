# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""Thinking mode end to end (user decision 2026-09-24: support both modes).

Enabled (REASONING_REPLAY): each turn's private reasoning is kept in the durable response's
private continuation, never in the Journal, and is replayed on *every* earlier assistant
message of later requests (DeepSeek rejects a tool loop with any reasoning missing); the
replayed reasoning is counted.  关闭回放时，已脱敏思考留在账本，普通上下文只含答复。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from typing import cast

import httpx
import pytest
from arp_fixture import (
    MODEL,
    ExactWordTokenizer,
    RecordingAuthorization,
    activation_receipt,
    build,
    standalone_profile,
    trusted_caller,
)
from provider_fixture import ScriptedProvider
from tool_fixture import ECHO_SCHEMA, EchoToolExecutor

from agent_orchestrator.assurance.codec import fingerprint
from agent_orchestrator.runtime.assurance_turn_sources import _exposure
from simple_harness import Message, MessageRole
from simple_harness.agents import AgentConfig
from simple_harness.agents.arp import store
from simple_harness.agents.arp.meter import MeterBinding, model_limits
from simple_harness.agents.arp.pins import Pin, digest
from simple_harness.agents.arp.ports import ArpPorts, bootstrap_root
from simple_harness.agents.arp.runtime import build_arp_runtime
from simple_harness.agents.contracts import AgentTurnState
from simple_harness.agents.ports import AgentRuntimePorts
from simple_harness.agents.wire import restore_reasoning, restore_wire_messages
from simple_harness.contracts import CallId, FrozenJsonValue, RequestId, thaw_json
from simple_harness.execution.content_store import OBJECT_DDL, read_object
from simple_harness.execution.provider_invocations import (
    provider_response_from_json,
    provider_response_json,
)
from simple_harness.execution.response_objects import (
    read_replay_continuation,
    read_response_objects,
    store_response_objects,
)
from simple_harness.execution.sqlite.audit import read_snapshot
from simple_harness.execution.sqlite.database import Database
from simple_harness.providers import OpenAICompatibleProvider, ProviderResponse, Secret
from simple_harness.providers.base import (
    PROVIDER_REASONING_KEY,
    ProviderContinuationCapability,
    ProviderContinuationMode,
    ProviderUsage,
)

CONFIG = AgentConfig(name="w", instructions="你是助手。", model_profile_ref="p")
REPLAY = ProviderContinuationCapability(ProviderContinuationMode.REASONING_REPLAY)


def _reasoning(n: int) -> str:
    return f"私有 推理 第{n}轮 先 想 一 想 再 sk-testReplayOnly{n}"  # nine words


class ThinkingProvider(ScriptedProvider):
    """A thinking-mode provider: returns private reasoning alongside each answer."""

    def __init__(self, script, *, replay: bool) -> None:  # type: ignore[no-untyped-def]
        super().__init__(script)
        self.replay = replay

    @property
    def continuation_capability(self) -> ProviderContinuationCapability:
        return REPLAY if self.replay else ProviderContinuationCapability()

    async def invoke(self, request, *, cancel):  # type: ignore[no-untyped-def]
        response = await super().invoke(request, cancel=cancel)
        n = len(self.requests)
        return replace(
            response, reasoning_content=_reasoning(n), usage=ProviderUsage(10 * n, 7 * n, 17 * n)
        )


def _build(tmp_path, provider):  # type: ignore[no-untyped-def]
    root = bootstrap_root(tmp_path / "root", root_id="root-test")
    tokenizer = ExactWordTokenizer()
    limits = model_limits(
        model=MODEL,
        tokenizer=tokenizer,
        input_limit_tokens=8192,
        max_output_tokens=1024,
        provider_id="scripted-test",
    )
    meter = MeterBinding(
        tokenizer=tokenizer,
        model_limits=limits,
        certification_ref=Pin(
            "receipt",
            "meter-certification:test-exact-words",
            0,
            digest({"rule": "one token per word"}),
        ),
    )
    ports = AgentRuntimePorts(
        provider=provider,
        authorization=RecordingAuthorization(),
        database_path=str(tmp_path / "runtime.db"),
        model=MODEL,
        owner_id="arp-test-owner",
        tokenizer=tokenizer,
        default_max_output_tokens=256,
        max_output_tokens_ceiling=1024,
    )
    arp = ArpPorts(
        root_dir=root.directory,
        profile=standalone_profile(),
        activation_receipt=activation_receipt(),
        meter=meter,
    )
    return build_arp_runtime(ports, arp)


def _run(tmp_path, *, replay: bool):  # type: ignore[no-untyped-def]
    provider = ThinkingProvider(["one", "two", "three"], replay=replay)
    runtime = _build(tmp_path, provider)
    facts: dict = {}

    async def scenario():  # type: ignore[no-untyped-def]
        async with runtime:
            agent = await runtime.create(CONFIG, creation_key="a0", caller=trusted_caller())
            turns = []
            for key, text in (("t1", "hello"), ("t2", "again"), ("t3", "third")):
                submitted = await agent.submit(text, input_id=key)
                turns.append(submitted.turn_id)
                result = await agent.wait_turn(submitted.turn_id, timeout=10)
                assert result.state is AgentTurnState.COMMITTED, result.error
            conn = runtime.uow.database.connection
            rows = conn.execute(
                "SELECT i.engine_turn_id,a.visibility FROM provider_invocations i "
                "LEFT JOIN provider_attempts a USING(invocation_id) ORDER BY a.attempt_id"
            ).fetchall()
            assert len(rows) == len(provider.requests) == 3
            assert [tuple(row) for row in rows] == [(turn, "sdk_boundary") for turn in turns]
            facts["journal"] = " ".join(
                str(row[0])
                for row in conn.execute("SELECT message_json FROM base_agent_session_journal_v1")
            )
            snapshots = [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT response_json FROM provider_invocations ORDER BY claimed_at"
                )
            ]
            db = runtime.uow.database
            assert all("sk-testReplayOnly" not in json.dumps(snapshot) for snapshot in snapshots)
            facts["responses"] = [
                read_response_objects(db, item, private=False) for item in snapshots
            ]
            facts["continuations"] = [read_replay_continuation(db, item) for item in snapshots]
            key = conn.execute(
                "SELECT original_request_key FROM arp_context_requests"
                " ORDER BY created_at_ms DESC LIMIT 1"
            ).fetchone()[0]
            facts["wire_tokens"] = (
                int(
                    store.read_context_by_request_key(conn, str(key)).manifest["token_receipt"][
                        "wire_input_tokens"
                    ]
                )
                if "token_receipt" in store.read_context_by_request_key(conn, str(key)).manifest
                else None
            )
            facts["manifest"] = dict(store.read_context_by_request_key(conn, str(key)).manifest)

    asyncio.run(scenario())
    return provider, facts


def _wire_tokens(manifest) -> int:  # type: ignore[no-untyped-def]
    found = []

    def walk(node):  # type: ignore[no-untyped-def]
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "wire_input_tokens" and type(v) is int:
                    found.append(v)
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)

    walk(
        json.loads(
            json.dumps(manifest, default=lambda o: dict(o) if hasattr(o, "items") else list(o))
        )
    )
    assert found
    return found[0]


def test_enabled_keeps_reasoning_private_and_replays_it_on_every_earlier_assistant_turn(
    tmp_path,
) -> None:
    provider, facts = _run(tmp_path / "on", replay=True)
    third = provider.requests[2]
    assistants = [m for m in third.messages if m.role is MessageRole.ASSISTANT]
    assert [m.content for m in assistants] == ["one", "two"]
    assert [m.metadata.get(PROVIDER_REASONING_KEY) for m in assistants] == [
        _reasoning(1),
        _reasoning(2),
    ]
    # Durable: the private continuation (schema 2) holds it; the public message never does.
    assert [r["continuation"]["schema_version"] for r in facts["responses"]] == [2, 2, 2]
    assert [continuation["reasoning_content"] for continuation in facts["continuations"]] == [
        _reasoning(1),
        _reasoning(2),
        _reasoning(3),
    ]
    assert all(r["message"]["metadata"] == {} for r in facts["responses"])
    assert "私有" not in facts["journal"]  # never Context, so never recalled or cited

    _, off = _run(tmp_path / "off", replay=False)
    # The replayed reasoning is metered: nine words for each of the two earlier turns.
    assert _wire_tokens(facts["manifest"]) - _wire_tokens(off["manifest"]) == 2 * 9


def test_disabled_keeps_readable_reasoning_without_replay(tmp_path) -> None:
    provider, facts = _run(tmp_path, replay=False)
    third = provider.requests[2]
    assert all(PROVIDER_REASONING_KEY not in m.metadata for m in third.messages)
    assert [r["continuation"]["schema_version"] for r in facts["responses"]] == [1, 1, 1]
    assert all("reasoning_content" not in r["continuation"] for r in facts["responses"])
    assert [r["reasoning_blocks"][0]["content"] for r in facts["responses"]] == [
        _reasoning(n).replace(f"sk-testReplayOnly{n}", "<redacted:api_key_sk>") for n in (1, 2, 3)
    ]


def test_every_assistant_message_gets_a_reasoning_even_when_none_is_on_record() -> None:
    stamped = Message(MessageRole.ASSISTANT, "", metadata={"provider_turn_ordinal": 2})
    unknown = Message(MessageRole.ASSISTANT, "old", metadata={"provider_turn_ordinal": 9})
    unstamped = Message(MessageRole.ASSISTANT, "legacy")
    user = Message(MessageRole.USER, "hi")
    restored = restore_reasoning((user, stamped, unknown, unstamped), {2: "我要查一下"})
    assert PROVIDER_REASONING_KEY not in restored[0].metadata
    assert [m.metadata[PROVIDER_REASONING_KEY] for m in restored[1:]] == ["我要查一下", "", ""]


def test_replayed_reasoning_survives_the_tool_call_restore(tmp_path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    db = Database(tmp_path / "runtime.db", conn)
    conn.executescript(OBJECT_DDL)
    response = ProviderResponse(
        RequestId("r:provider-turn:1"), Message("assistant", "好"), reasoning_content="先查资料"
    )
    stored = store_response_objects(db, provider_response_json(response, capability=REPLAY))
    conn.execute(
        "CREATE TABLE execution_effects (run_id TEXT, raw_call_id TEXT,"
        " turn_ordinal INTEGER, call_ordinal INTEGER, tool_name TEXT, arguments_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE provider_invocations (invocation_id TEXT, run_id TEXT,"
        " request_id TEXT, state TEXT, response_json TEXT, settled_at REAL)"
    )
    conn.execute(
        "INSERT INTO execution_effects VALUES ('r', 'c1', 1, 1, 'lookup', '{\"q\": \"x\"}')"
    )
    conn.execute(
        "INSERT INTO provider_invocations VALUES ('i1', 'r',"
        " 'r:provider-turn:1', 'succeeded', ?, 1.0)",
        (json.dumps(stored),),
    )
    messages = (
        Message(MessageRole.USER, "查一下"),
        Message(MessageRole.ASSISTANT, "", metadata={"provider_turn_ordinal": 1}),
        Message(MessageRole.TOOL, "结果", call_id=CallId("c1"), name="lookup"),
    )
    restored, fallbacks = restore_wire_messages(messages, db, "r", replay_reasoning=True)
    assistant = restored[1]
    assert fallbacks == 0
    assert assistant.metadata[PROVIDER_REASONING_KEY] == "先查资料"
    assert thaw_json(cast(FrozenJsonValue, assistant.metadata["provider_tool_calls"])) == [
        {"id": "c1", "name": "lookup", "arguments": {"q": "x"}}
    ]
    plain, _ = restore_wire_messages(messages, db, "r", replay_reasoning=False)
    assert PROVIDER_REASONING_KEY not in plain[1].metadata
    db.close()


def test_durable_private_reasoning_is_mode_bound() -> None:
    response = ProviderResponse(
        RequestId("q"),
        Message(MessageRole.ASSISTANT, "ok"),
        model=MODEL,
        finish_reason="stop",
        reasoning_content="想一想",
    )
    stored = provider_response_json(response, capability=REPLAY)
    assert isinstance(stored["continuation"], dict)
    assert (
        stored["continuation"]["schema_version"] == 2
        and stored["continuation"]["reasoning_content"] == "想一想"
    )
    assert (
        provider_response_from_json(stored, expected_capability=REPLAY).reasoning_content
        == "想一想"
    )
    plain = provider_response_json(response)
    assert isinstance(plain["continuation"], dict)
    assert (
        plain["continuation"]["schema_version"] == 1
        and "reasoning_content" not in plain["continuation"]
    )
    assert provider_response_from_json(plain).reasoning_content == "想一想"
    forged = json.loads(json.dumps(plain))
    forged["continuation"].update(schema_version=2, reasoning_content="偷偷塞进去")
    with pytest.raises(ValueError):
        provider_response_from_json(forged)


def test_base_agent_turns_bind_only_real_openai_attempts(tmp_path):
    received = []
    private_reasoning = "  原始推理\n\tBearer originalToken123 / 末尾  "

    def reply(request):
        received.append(json.loads(request.content))
        if len(received) == 2:
            return httpx.Response(
                400,
                headers={"X-Request-Id": "http-failed"},
                json={"error": {"message": "bad request upstream"}},
            )
        return httpx.Response(
            200,
            headers={"X-Request-Id": "http-ok"},
            json={
                "model": MODEL,
                "choices": [
                    {
                        "message": {"content": "ok", "reasoning_content": private_reasoning},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            provider = OpenAICompatibleProvider(
                client,
                "https://provider.invalid/v1",
                MODEL,
                Secret("test-secret"),
                provider_id="scripted-test",
                thinking="enabled",
            )
            async with _build(tmp_path, provider) as runtime:
                agent = await runtime.create(CONFIG, creation_key="agent", caller=trusted_caller())
                turns = []
                for n, state in enumerate((AgentTurnState.COMMITTED, AgentTurnState.FAILED)):
                    submitted = await agent.submit(f"message {n}", input_id=f"t{n}")
                    turns.append(submitted.turn_id)
                    result = await agent.wait_turn(submitted.turn_id, timeout=10)
                    assert result.state is state, result.error

                db = runtime.uow.database
                rows = db.connection.execute(
                    "SELECT i.engine_turn_id, a.* FROM provider_invocations i "
                    "LEFT JOIN provider_attempts a USING(invocation_id) ORDER BY a.attempt_id"
                ).fetchall()
                assert len(received) == len(rows) == 2
                logical = db.connection.execute(
                    "SELECT response_json FROM provider_invocations WHERE state='succeeded'"
                ).fetchone()[0]
                checkpoints = db.connection.execute(
                    "SELECT DISTINCT json_extract(checkpoint_json, '$.provider_response_snapshot') "
                    "FROM workflow_checkpoints WHERE namespace='react.termination.v1' AND "
                    "json_type(checkpoint_json, '$.provider_response_snapshot')='object'"
                ).fetchall()
                assert [json.loads(row[0]) for row in checkpoints] == [json.loads(logical)]
                assert "originalToken123" not in logical
                previous = [m for m in received[1]["messages"] if m["role"] == "assistant"]
                assert [m["reasoning_content"].encode() for m in previous] == [
                    private_reasoning.encode()
                ]
                blocks = read_object(db, "attempt_reasoning", rows[0]["reasoning_ref"])
                assert blocks[0]["content"] == private_reasoning.replace(
                    "Bearer originalToken123", "<redacted:bearer_token>"
                )
                assert [row["engine_turn_id"] for row in rows] == turns
                assert [row["visibility"] for row in rows] == ["wire", "wire"]
                assert [row["physical_ordinal"] for row in rows] == [1, 1]
                assert [row["provider_request_id"] for row in rows] == ["http-ok", "http-failed"]
                assert [row["status"] for row in rows] == ["succeeded", "failed"]
                assert read_object(db, "attempt_content", rows[0]["content_ref"])["body"] == "ok"
                error = read_object(db, "attempt_error", rows[1]["error_ref"])
                assert (
                    error["status_code"] == 400 and "bad request upstream" in error["response_body"]
                )

    asyncio.run(run())


def test_arp_tool_proof_and_run_audit_do_not_require_private_response_objects(tmp_path):
    async def exercise():
        provider = ThinkingProvider([("echo", {}), "ok"], replay=True)
        runtime = build(
            tmp_path,
            provider,
            tool_executor=EchoToolExecutor(),
            tool_names=("echo",),
            tool_schemas={"echo": ECHO_SCHEMA},
        )
        async with runtime:
            agent = await runtime.create(
                replace(CONFIG, tool_names=("echo",)),
                creation_key="review",
                caller=trusted_caller(),
            )
            receipt = await agent.submit("审阅", input_id="test")
            result = await agent.wait_turn(receipt.turn_id, timeout=10)
            assert result.state is AgentTurnState.COMMITTED, result.error
            uow = runtime.uow
            binding = uow.read_agent_binding(agent.agent_id)
            exposure = _exposure(
                uow,
                binding.run_id,
                uow.read_agent_turn(receipt.turn_id),
                result,
                native_context=runtime.arp.context,
            )
            assert exposure["response_model"] == MODEL
            assert (
                fingerprint(exposure["provider_request"])
                == exposure["provider_request_evidence_hash"]
            )
            assert "sk-testReplayOnly" not in json.dumps(exposure)
            with uow.database.audit_reader() as reader, reader.transaction(read_only=True) as conn:

                def metadata_only(action, table, column, database, trigger):
                    if action == sqlite3.SQLITE_READ and table == "request_objects":
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                conn.set_authorizer(metadata_only)
                audit = read_snapshot(conn, binding.run_id, 4096)
            assert any(op.record_type == "proposal" for op in audit.operations)
            assert "tool_preflight_interval_unverified" not in audit.coverage_gaps
            assert "proposal_disposition_unverified" not in audit.coverage_gaps

    asyncio.run(exercise())
