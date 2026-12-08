# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""非流式叶子出站与逻辑调用分别留存。"""

import asyncio
import json
import socket
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler

import anyio
import httpx
import pytest
from anyio.abc import UNIXSocketStream

from agent_orchestrator.runtime.model_fallback import FallbackProvider
from simple_harness.contracts import ContentBlock, Message, RequestId, RunId
from simple_harness.execution.budget import BudgetPolicy
from simple_harness.execution.content_store import RequestIntegrityError, read_object
from simple_harness.execution.dispatch import (
    ProviderInvocationCoordinator,
    ProviderInvocationUnknownError,
)
from simple_harness.execution.request_envelope import read_request_envelope
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
from simple_harness.providers import (
    CancelToken,
    OpenAICompatibleProvider,
    ProviderProtocolError,
    ProviderReconciliationObservation,
    ProviderReconciliationState,
    ProviderRequest,
    ProviderResponse,
    ProviderTarget,
    ProviderUsage,
    Secret,
)
from simple_harness.providers.reasoning import replay_target_id


def test_physical_attempt_has_an_independent_identity(tmp_path):
    with Database.open(tmp_path / "execution.db") as db:
        assert "provider_attempts" in db.table_names()
        assert {"invocation_id", "handoff_attempt", "physical_ordinal", "wire_request_ref"} <= (
            db.column_names("provider_attempts")
        )


@pytest.fixture
def execution(tmp_path):
    with Database.open(tmp_path / "execution.db") as db:
        uow = SqliteExecutionUnitOfWork(db)
        uow.create_with_start_snapshot(
            execution_session_id="s",
            run_id="r",
            request_id="root",
            profile_key="agent.general",
            driver_kind="react",
            snapshot={"schema_version": 1},
            event_id="created",
            now=1,
        )
        _, lease = uow.claim_runtime_activation(
            run_id="r",
            owner_id="o",
            namespace="runtime.kernel",
            now=2,
            lease_ttl_seconds=100,
        )

        def caller(provider, admission=None):
            coordinator = ProviderInvocationCoordinator(
                uow=uow,
                provider=provider,
                budget_policy=BudgetPolicy(refuse_on_unknown=False),
                provider_admission=admission,
                clock=lambda: 3.0,
            )

            async def invoke(number):
                request = ProviderRequest(
                    RequestId(f"opaque-request-{number}"), (Message("user", "hello"),)
                )
                return await coordinator.invoke(
                    RunId("r"), request, cancel=CancelToken(), execution_lease=lease
                )

            return invoke

        yield db, caller


def object_for(db, row, name):
    return read_object(db, f"attempt_{name}", row[f"{name}_ref"])


def http_endpoint(monkeypatch, db, replies):
    # 用一对已连接套接字替代监听端口。HTTP 序列化、服务端解析与响应均走正常协议栈。
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with closing(sqlite3.connect(db.path)) as reader:
                current = reader.execute(
                    "SELECT status, requested_model, wire_request_ref FROM provider_attempts "
                    "ORDER BY attempt_id DESC LIMIT 1"
                ).fetchone()
            received.append((self.path, body, current))
            status, payload = replies[len(received) - 1]
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", f"upstream-{len(received)}")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    def serve(sock):
        with sock:
            Handler(sock, ("local", 0), None)

    async def connect(**kwargs):
        client, server = socket.socketpair()
        threading.Thread(target=serve, args=(server,), daemon=True).start()
        return await UNIXSocketStream.from_socket(client)

    monkeypatch.setattr(anyio, "connect_tcp", connect)
    return received


def test_wire_start_is_committed_and_fallback_counts_leaf_calls(monkeypatch, execution):
    db, caller = execution
    opaque = "sk-opaque-bytes-should-survive"
    success = {
        "model": "relay/backup",
        "choices": [
            {
                "message": {
                    "content": "visible deployment-canary",
                    "reasoning": "first Bearer abcdefgh",
                    "reasoning_content": "first Bearer abcdefgh",
                    "reasoning_details": [
                        {"type": "thinking", "thinking": "second", "signature": opaque},
                        {"type": "reasoning.encrypted", "data": opaque},
                    ],
                    "tool_calls": [
                        {
                            "id": "c",
                            "type": "function",
                            "function": {
                                "name": "lookup",
                                "arguments": '{"password":"deployment-canary"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
    }
    replies = [
        (503, {"error": {"message": "gateway deployment-canary", "token": "unmapped-private"}}),
        (200, success),
        (200, {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}),
    ]
    received = http_endpoint(monkeypatch, db, replies)

    async def exercise():
        async with httpx.AsyncClient(trust_env=False) as client:

            def make(model):
                return OpenAICompatibleProvider(
                    client,
                    "http://localhost/v1",
                    model,
                    Secret("deployment-canary"),
                    extra_body={"vendor": {"temperature_bias": 3, "password": "another-canary"}},
                    thinking="disabled",
                    response_model_aliases=("relay/backup",),
                )

            invoke = caller(
                FallbackProvider(
                    make("primary"),
                    make("backup"),
                    primary_model="primary",
                    fallback_model="backup",
                )
            )
            first = await invoke(1)
            assert first.model == "primary"
            assert "deployment-canary" not in first.message.content
            assert first.tool_calls[0].arguments["password"] == "deployment-canary"
            await invoke(2)
            assert await invoke(1) == first

    asyncio.run(exercise())
    rows = list(db.connection.execute("SELECT * FROM provider_attempts ORDER BY attempt_id"))
    assert len(rows) == len(received) == 3
    assert db.connection.execute("SELECT COUNT(*) FROM provider_invocations").fetchone()[0] == 2
    assert [r["physical_ordinal"] for r in rows] == [1, 2, 1]
    assert [r["status"] for r in rows] == ["failed", "succeeded", "succeeded"]
    assert [r["fallback_from"] for r in rows] == [
        None,
        rows[0]["attempt_id"],
        rows[0]["attempt_id"],
    ]
    assert [r["reported_model"] for r in rows] == [None, "relay/backup", None]
    assert [r["provider_request_id"] for r in rows] == ["upstream-1", "upstream-2", "upstream-3"]
    assert rows[2]["usage_json"] is None and rows[0]["usage_json"] is None
    assert json.loads(rows[1]["usage_json"])["total_tokens"] == 11
    assert rows[1]["finish_reason"] == "tool_calls"
    assert [r["requested_model"] for r in rows] == ["primary", "backup", "backup"]
    for row, (path, body, at_receive) in zip(rows, received, strict=True):
        assert path == "/v1/chat/completions"
        assert at_receive == ("started", body["model"], row["wire_request_ref"])
        assert row["finished_at"] >= row["started_at"]
        assert row["visibility"] == "wire"
        (fingerprint,) = db.connection.execute(
            "SELECT fingerprint FROM request_envelopes WHERE request_ref=?",
            (row["wire_request_ref"],),
        ).fetchone()
        wire = read_request_envelope(
            db, row["wire_request_ref"], fingerprint, protocol="wire", projection="audit"
        )
        assert body["vendor"].pop("password") == "another-canary"
        assert wire["vendor"].pop("password") == "[REDACTED]"
        assert wire == body and wire["thinking"] == {"type": "disabled"}
        assert "authentication_field" in json.loads(row["redaction_rules_json"])["/vendor/password"]

    error = object_for(db, rows[0], "error")
    assert error["stage"] == "http_status" and error["status_code"] == 503
    assert "gateway" in error["response_body"]
    assert "unmapped-private" not in str(error) and "deployment-canary" not in str(error)
    blocks = object_for(db, rows[1], "reasoning")
    assert [b["format"] for b in blocks] == ["text", "text", "opaque", "opaque"]
    assert blocks[0]["aliases"] and "abcdefgh" not in blocks[0]["content"]
    assert blocks[2]["content"] == blocks[3]["content"] == opaque
    assert "deployment-canary" not in str(object_for(db, rows[1], "content"))
    assert object_for(db, rows[2], "reasoning")[0]["completeness"] == "not_returned"


def test_bad_json_preserves_diagnostics_and_public_error(monkeypatch, execution):
    db, caller = execution
    http_endpoint(monkeypatch, db, [(200, 'broken {"password":"unique-sensitive", "tail":')])

    async def exercise():
        async with httpx.AsyncClient(trust_env=False) as client:
            invoke = caller(
                OpenAICompatibleProvider(client, "http://localhost", "p", Secret("fake"))
            )
            with pytest.raises(ProviderProtocolError) as failure:
                await invoke(1)
            assert failure.value.code == "provider_protocol_error"
            assert "broken" not in str(failure.value)

    asyncio.run(exercise())
    (row,) = db.connection.execute("SELECT * FROM provider_attempts")
    error = object_for(db, row, "error")
    assert error["status_code"] == 200 and error["stage"] == "decode_json"
    assert error["provider_request_id"] == "upstream-1"
    assert error["exception_type"] == "JSONDecodeError" and error["message"]
    assert "broken" in error["response_body"] and "unique-sensitive" not in str(error)
    assert object_for(db, row, "reasoning")[0]["completeness"] == "unavailable"


def test_denied_admission_creates_no_physical_attempt(execution):
    db, caller = execution

    class Denied:
        async def acquire(self, **kwargs):
            raise PermissionError("denied before handoff")

    async def exercise():
        async with httpx.AsyncClient(trust_env=False) as client:
            invoke = caller(
                OpenAICompatibleProvider(client, "http://localhost", "p", Secret("fake")), Denied()
            )
            with pytest.raises(PermissionError, match="before handoff"):
                await invoke(1)

    asyncio.run(exercise())
    assert db.connection.execute("SELECT count(*) FROM provider_invocations").fetchone()[0] == 1
    assert db.connection.execute("SELECT count(*) FROM provider_attempts").fetchone()[0] == 0


def test_tool_parse_failure_keeps_independently_returned_content_and_usage(monkeypatch, execution):
    db, caller = execution
    payload = {
        "id": "parsed-id",
        "model": "model-a",
        "choices": [
            {
                "message": {
                    "content": "visible sk-123456789",
                    "reasoning_content": "thought sk-123456789",
                    "tool_calls": [
                        {
                            "id": "a",
                            "type": "function",
                            "function": {
                                "name": "tool",
                                "arguments": '{"unfinished":',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    http_endpoint(monkeypatch, db, [(200, payload)])

    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            invoke = caller(
                OpenAICompatibleProvider(client, "http://localhost", "model-a", Secret("fake"))
            )
            with pytest.raises(ProviderProtocolError) as caught:
                await invoke(1)
            assert caught.value.code == "provider_protocol_error"

    asyncio.run(run())
    (row,) = db.connection.execute("SELECT * FROM provider_attempts")
    assert row["status"] == "failed" and json.loads(row["usage_json"])["total_tokens"] == 7
    assert object_for(db, row, "content")["body"] == "visible <redacted:api_key_sk>"
    blocks = object_for(db, row, "reasoning")
    assert blocks[0]["content"] == "thought <redacted:api_key_sk>"
    failure = object_for(db, row, "error")
    assert failure["stage"] == "parse_response" and failure["status_code"] == 200
    assert "sk-123456789" not in str(failure)


def test_custom_provider_invalid_public_block_keeps_logical_failure_contract(execution):
    db, caller = execution

    class Malformed:
        target = ProviderTarget("custom", "m", "m", "local", "custom")

        async def invoke(self, request, *, cancel):
            return ProviderResponse(
                request.request_id,
                Message("assistant", (ContentBlock("output_text", {"other": "bad"}),)),
                usage=ProviderUsage(3, 4, 7),
                model="m",
            )

    async def run():
        with pytest.raises(ProviderProtocolError):
            await caller(Malformed())(1)

    asyncio.run(run())
    (row,) = db.connection.execute("SELECT * FROM provider_invocations")
    assert row["error_code"] == "provider_response_not_durable"
    (attempt,) = db.connection.execute("SELECT * FROM provider_attempts")
    assert attempt["visibility"] == "sdk_boundary" and attempt["wire_request_ref"] is None
    assert attempt["sdk_request_ref"] and json.loads(attempt["usage_json"])["total_tokens"] == 7
    assert object_for(db, attempt, "error")["stage"] == "project_response"


def test_large_response_disk_failure_keeps_billing_and_records_missing_content(
    monkeypatch, execution
):
    db, caller = execution
    reply = {
        "model": "model-a",
        "choices": [
            {"message": {"content": "ok", "reasoning": "x" * 70000}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }
    received = http_endpoint(monkeypatch, db, [(200, reply)])

    def full(*args):
        raise OSError("simulated content volume full")

    monkeypatch.setattr("simple_harness.execution.content_store._publish_blob", full)

    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            invoke = caller(
                OpenAICompatibleProvider(client, "http://localhost", "model-a", Secret("fake"))
            )
            with pytest.raises(ProviderInvocationUnknownError):
                await invoke(1)
            with pytest.raises(ProviderInvocationUnknownError):
                await invoke(1)

    asyncio.run(run())
    logical = db.connection.execute(
        "SELECT state, response_json FROM provider_invocations"
    ).fetchone()
    assert tuple(logical) == ("unknown", None)
    (row,) = db.connection.execute("SELECT * FROM provider_attempts")
    assert len(received) == 1 and row["content_ref"] is None and row["status"] == "succeeded"
    assert object_for(db, row, "reasoning")[0]["reason"] == "disk_failure"
    assert object_for(db, row, "error")["code"] == "audit_storage_error"
    assert json.loads(row["usage_json"])["total_tokens"] == 3


def test_reconciled_reply_binds_private_replay_to_actual_fallback(execution):
    db, caller = execution

    class Recover:
        async def observe(self, record):
            return ProviderReconciliationObservation(
                ProviderReconciliationState.COMPLETED,
                "confirmation",
                ProviderResponse(
                    record.request_id,
                    Message("assistant", "confirmed"),
                    reasoning_content="memo sk-123456789",
                ),
            )

    async def run():
        def transport(request):
            if json.loads(request.content)["model"] == "primary":
                return httpx.Response(503)
            raise httpx.ReadError("read interrupted", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:

            def make(model):
                return OpenAICompatibleProvider(
                    client, "http://localhost", model, Secret("fake"), thinking="enabled"
                )

            primary, backup = make("primary"), make("backup")
            provider = FallbackProvider(
                primary, backup, primary_model="primary", fallback_model="backup"
            )
            with pytest.raises(ProviderInvocationUnknownError):
                await caller(provider)(1)
            coordinator = ProviderInvocationCoordinator(
                uow=SqliteExecutionUnitOfWork(db),
                provider=provider,
                budget_policy=BudgetPolicy(refuse_on_unknown=False),
                clock=lambda: 4.0,
            )
            await coordinator.reconcile_incomplete(provider_reconciliation=Recover())
            restored = await caller(provider)(1)
            assert "sk-123456789" not in restored.reasoning_content
            assert restored.private_reasoning_content == "memo sk-123456789"
            assert restored.private_replay_target == replay_target_id(backup.target)
            assert (
                db.connection.execute("SELECT count(*) FROM provider_attempts").fetchone()[0] == 2
            )

    asyncio.run(run())


def test_partial_reported_usage_survives_protocol_failure(monkeypatch, execution):
    db, caller = execution
    payload = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 7},
    }
    http_endpoint(monkeypatch, db, [(200, payload)])

    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(ProviderProtocolError):
                await caller(
                    OpenAICompatibleProvider(client, "http://localhost", "m", Secret("key"))
                )(1)

    asyncio.run(run())
    usage = json.loads(
        db.connection.execute("SELECT usage_json FROM provider_attempts").fetchone()[0]
    )
    assert usage == dict(
        input_tokens=0, output_tokens=7, total_tokens=None, cache_tokens=None, reasoning_tokens=None
    )


@pytest.mark.parametrize("raw", ["thinking-unchanged-标记", "thinking-raw-sk-123456789"])
def test_success_response_reuses_attempt_objects_and_replays_exact_bytes(raw, execution):
    db, caller = execution
    body = "body-object-独有"
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": body, "reasoning_content": raw}}]}
        )

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            invoke = caller(
                OpenAICompatibleProvider(
                    client, "http://localhost", "m", Secret("test-only"), thinking="enabled"
                )
            )
            first = await invoke(1)
            second = await invoke(1)
            assert first == second
            assert second.private_reasoning_content.encode() == raw.encode()
            return second.reasoning_content

    public = asyncio.run(exercise())
    assert len(calls) == 1
    (attempt,) = db.connection.execute("SELECT * FROM provider_attempts")
    (stored,) = db.connection.execute("SELECT response_json FROM provider_invocations").fetchone()
    assert body not in stored and raw not in stored and public not in stored
    logical = json.loads(stored)
    assert logical["content_ref"] == attempt["content_ref"]
    assert logical["reasoning_ref"] == attempt["reasoning_ref"]
    objects = list(
        db.connection.execute(
            "SELECT kind FROM request_objects "
            "WHERE kind IN ('attempt_content', 'attempt_reasoning') OR kind LIKE 'private_%'"
        )
    )
    assert sorted(row["kind"] for row in objects) == [
        "attempt_content",
        "attempt_reasoning",
        "private_continuation",
    ]
    assert object_for(db, attempt, "content")["body"] == body
    assert object_for(db, attempt, "reasoning")[0]["content"] == public
    private = read_object(db, "private_continuation", logical["private_continuation_ref"])
    assert private["reasoning_content"].encode() == raw.encode()


@pytest.mark.parametrize("missing", ["content_ref", "reasoning_ref"])
def test_replay_fails_closed_if_referenced_response_blob_is_missing(missing, execution):
    db, caller = execution
    text = "body-" * 16000
    thought = "thinking-" * 10000
    reply = {"choices": [{"message": {"content": text, "reasoning": thought}}]}
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(200, json=reply)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            invoke = caller(
                OpenAICompatibleProvider(client, "http://localhost", "m", Secret("test-only"))
            )
            await invoke(1)
            stored = json.loads(
                db.connection.execute("SELECT response_json FROM provider_invocations").fetchone()[
                    0
                ]
            )
            (blob,) = db.content_root.rglob(stored[missing])
            blob.unlink()
            with pytest.raises(RequestIntegrityError):
                await invoke(1)

    asyncio.run(exercise())
    assert len(sent) == 1
